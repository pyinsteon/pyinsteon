"""Test that ALDB records with a wrong checksum are not accepted."""

# pylint: disable=protected-access
import asyncio
import unittest
from unittest.mock import patch

from pyinsteon import pub
from pyinsteon.aldb.aldb import ALDB
from pyinsteon.constants import ALDBStatus, EngineVersion, ResponseStatus
from pyinsteon.data_types.user_data import UserData
from pyinsteon.managers import aldb_read_manager
from pyinsteon.managers.aldb_read_manager import RETRIES_ALL_MAX, RETRIES_ONE_MAX
from pyinsteon.managers.device_health import get_health
from pyinsteon.topics import ENGINE_VERSION, EXTENDED_READ_WRITE_ALDB
from pyinsteon.utils import publish_topic

from tests.utils import async_case, random_address

IN_USE = 0xE2
HWM = 0x00
FIRST = 0x0FFF


def _reply(mem_addr, flags=IN_USE, group=1, data3=0):
    """Return the user data of a record reply with the right checksum."""
    in_use = flags != HWM
    data = [0, 1, mem_addr >> 8, mem_addr & 0xFF, 0, flags, group if in_use else 0]
    data += [0x1A, 0x2B, 0x3C] if in_use else [0, 0, 0]
    user_data = UserData(bytes([*data, 0, 0, data3, 0]))
    user_data.set_checksum(0x2F, 0)
    return user_data


def _garble(user_data, **fields):
    """Return a copy of the user data with some bytes changed on the way."""
    return UserData({**user_data.to_dict(), **fields})


class FakeDevice:
    """Answer the read requests of an ALDB with scripted replies.

    `garbled` maps a memory address to the bad replies the device gives for it
    before it gives the right one, None if a reply never arrives. With
    `always_garbled` no reply is ever right.
    """

    def __init__(self, aldb, num_recs=4, garbled=None, always_garbled=False):
        """Init the FakeDevice class."""
        self._topic = f"{aldb.address.id}.{EXTENDED_READ_WRITE_ALDB}"
        self._always_garbled = always_garbled
        self._garbled = {addr: list(bad) for addr, bad in (garbled or {}).items()}
        self.end = FIRST - 8 * num_recs
        self.memory = {
            addr: _reply(addr, group=(FIRST - addr) // 8 + 1)
            for addr in range(FIRST, self.end, -8)
        }
        self.memory[self.end] = _reply(self.end, HWM)
        self.requests = []
        aldb._read_manager._read_handler.async_send = self.async_send

    async def async_send(self, mem_addr, num_recs):
        """Handle a read request."""
        self.requests.append((mem_addr, num_recs))
        first = mem_addr or FIRST
        last = first if num_recs == 1 else self.end
        for addr in range(first, last - 8, -8):
            user_data = self.memory[addr]
            if self._always_garbled:
                user_data = _garble(user_data, d14=user_data["d14"] ^ 0x55)
            elif self._garbled.get(addr):
                user_data = self._garbled[addr].pop(0)
                if user_data is None:
                    continue
            pub.sendMessage(
                self._topic,
                cmd1=0x2F,
                cmd2=0,
                target=random_address(),
                user_data=user_data,
                hops_left=3,
            )
        return ResponseStatus.SUCCESS


def _groups(aldb):
    return [rec.group for _, rec in aldb.items()]


class TestAldbChecksum(unittest.TestCase):
    """Test loading an ALDB from replies with wrong checksums."""

    def setUp(self):
        """Shorten the wait for a missing record."""
        patcher = patch.object(aldb_read_manager, "TIMER_RECORD", 0.4)
        patcher.start()
        self.addCleanup(patcher.stop)

    @async_case
    async def test_garbled_record_is_read_again(self):
        """A garbled link is not stored, the right one is."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = _garble(_reply(0x0FEF, group=3), d7=0x0F)
        FakeDevice(aldb, garbled={0x0FEF: [bad, bad]})
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]

    @async_case
    async def test_only_the_dropped_records_are_read_again(self):
        """Dropped records do not cause a second read of the whole ALDB."""
        for addrs in ([0x0FEF], [0x0FE7], [0x0FF7, 0x0FEF], [0x0FF7, 0x0FE7]):
            with self.subTest(addrs=[f"{addr:04X}" for addr in addrs]):
                aldb = ALDB(random_address(), version=EngineVersion.I2CS)
                bad = {addr: [_garble(_reply(addr), d7=0x0F)] for addr in addrs}
                device = FakeDevice(aldb, garbled=bad)
                assert await aldb.async_load() == ALDBStatus.LOADED
                assert _groups(aldb) == [1, 2, 3, 4, 0]
                assert device.requests == [(0, 1), (0, 0)] + [
                    (addr, 1) for addr in addrs
                ]
                assert get_health(aldb.address).consecutive_failures == 0

    @async_case
    async def test_dropped_record_and_high_water_mark(self):
        """Without a high water mark the read goes on from the last record."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = {
            0x0FEF: [_garble(_reply(0x0FEF), d7=0x0F)],
            0x0FDF: [_garble(_reply(0x0FDF, HWM), d6=IN_USE)],
        }
        device = FakeDevice(aldb, garbled=bad)
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]
        assert device.requests == [(0, 1), (0, 0), (0x0FE7, 0), (0x0FEF, 1)]

    @async_case
    async def test_record_that_stays_garbled_leaves_the_aldb_partial(self):
        """An ALDB with a missing link is never complete."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = _garble(_reply(0x0FEF, group=3), d7=0x0F)
        device = FakeDevice(aldb, garbled={0x0FEF: [bad] * 99})
        with self.assertLogs(aldb_read_manager.__name__, "WARNING") as logs:
            assert await aldb.async_load() == ALDBStatus.PARTIAL
        assert _groups(aldb) == [1, 2, 4, 0]
        assert device.requests == [(0, 1), (0, 0)] + [(0x0FEF, 1)] * RETRIES_ONE_MAX
        assert len(logs.output) == 1
        assert get_health(aldb.address).consecutive_failures == 1

    @async_case
    async def test_record_that_never_arrived_reads_the_list_again(self):
        """Without a wrong checksum a missing record is handled as before."""
        for version in (EngineVersion.I2, EngineVersion.I2CS):
            with self.subTest(version=version):
                aldb = ALDB(random_address(), version=version)
                device = FakeDevice(aldb, garbled={0x0FEF: [None]})
                assert await aldb.async_load() == ALDBStatus.LOADED
                assert _groups(aldb) == [1, 2, 3, 4, 0]
                assert device.requests == [(0, 1), (0, 0), (0, 0)]

    @async_case
    async def test_garbled_high_water_mark_does_not_end_the_aldb(self):
        """A link garbled into a high water mark must not hide later links."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = _garble(_reply(0x0FEF, group=3), d6=HWM)
        device = FakeDevice(aldb, garbled={0x0FEF: [bad]})
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]
        assert aldb.high_water_mark_mem_addr == device.end

    @async_case
    async def test_lost_high_water_mark_is_read_again(self):
        """The load still completes if the real high water mark is garbled."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = _garble(_reply(0x0FDF, HWM), d6=IN_USE)
        device = FakeDevice(aldb, garbled={0x0FDF: [bad]})
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]
        assert aldb.high_water_mark_mem_addr == device.end

    @async_case
    async def test_garbled_first_record_does_not_move_the_first_address(self):
        """A wrong address in the first reply is not used as the top."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        bad = _garble(_reply(FIRST), d3=0x0E)
        FakeDevice(aldb, garbled={FIRST: [bad]})
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert aldb.first_mem_addr == FIRST
        assert _groups(aldb) == [1, 2, 3, 4, 0]

    @async_case
    async def test_garbled_record_that_ends_in_zero_is_dropped(self):
        """A record that slipped by one byte has a data byte as its checksum."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        good = bytes(_reply(0x0FEF, group=3))
        slipped = UserData(good[:5] + b"\x00" + good[5:-1])
        FakeDevice(aldb, garbled={0x0FEF: [slipped]})
        assert slipped["d14"] == 0
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]

    @async_case
    async def test_right_checksum_of_zero_is_accepted(self):
        """Zero is a checksum like any other."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        device = FakeDevice(aldb)
        device.memory[0x0FEF] = next(
            reply
            for reply in (_reply(0x0FEF, group=3, data3=val) for val in range(256))
            if reply["d14"] == 0
        )
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]
        assert device.requests == [(0, 1), (0, 0)]

    @async_case
    async def test_garbled_record_that_looks_erased_is_read_again(self):
        """Such a reply must not mark a link as deleted."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        addr = FIRST - 16
        erased = _garble(_reply(addr), **{f"d{item}": 0xFF for item in range(6, 15)})
        device = FakeDevice(aldb, garbled={addr: [erased]})
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert _groups(aldb) == [1, 2, 3, 4, 0]
        assert device.requests == [(0, 1), (0, 0), (addr, 1)]

    @async_case
    async def test_other_engine_versions_are_not_checked(self):
        """Devices that are not known to send a checksum load as before."""
        for version in EngineVersion:
            if version == EngineVersion.I2CS:
                continue
            with self.subTest(version=version):
                aldb = ALDB(random_address(), version=version)
                device = FakeDevice(aldb)
                for addr, user_data in device.memory.items():
                    device.memory[addr] = _garble(user_data, d14=0)
                assert await aldb.async_load() == ALDBStatus.LOADED
                assert _groups(aldb) == [1, 2, 3, 4, 0]
                assert device.requests == [(0, 1), (0, 0)]

    @async_case
    async def test_check_follows_the_engine_version(self):
        """The version is often learned after the ALDB was created."""
        aldb = ALDB(random_address())
        assert not aldb._read_manager.verify_checksum
        topic = f"{aldb.address.id}.{ENGINE_VERSION}"
        publish_topic(topic, version=EngineVersion.I2CS)
        assert aldb._read_manager.verify_checksum
        publish_topic(topic, version=EngineVersion.I2)
        assert not aldb._read_manager.verify_checksum

    @async_case
    async def test_device_with_only_wrong_checksums_ends_with_a_warning(self):
        """The load gives up after the normal number of tries and says why."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        device = FakeDevice(aldb, always_garbled=True)
        with self.assertLogs(aldb_read_manager.__name__, "WARNING") as logs:
            assert await aldb.async_load() == ALDBStatus.EMPTY
        assert len(aldb) == 0
        assert (
            device.requests == [(0, 1)] * RETRIES_ONE_MAX + [(0, 0)] * RETRIES_ALL_MAX
        )
        assert not get_health(aldb.address).can_attempt_maintenance()
        assert len(logs.output) == 2
        for line in logs.output:
            assert str(aldb.address) in line
            assert "wrong checksum" in line

    @async_case
    async def test_read_back_after_a_write_ignores_a_garbled_record(self):
        """A write that ends in a pre-NAK is confirmed by a good record only."""
        aldb = ALDB(random_address(), version=EngineVersion.I2CS)
        device = FakeDevice(aldb)
        assert await aldb.async_load() == ALDBStatus.LOADED
        await asyncio.sleep(0.01)  # let the read manager see the new status

        async def _write(record, force=False):
            """Write the record but answer with a pre-NAK."""
            user_data = _reply(record.mem_addr, group=record.group)
            device.memory[record.mem_addr] = user_data
            device._garbled[record.mem_addr] = [_garble(user_data, d7=0x0F)]
            return ResponseStatus.DIRECT_NAK_PRE_NAK

        aldb._write_manager.async_write = _write
        aldb.add(group=9, target="1a2b3c", controller=True)
        assert await aldb.async_write() == (1, 0)
        assert device.requests[-2:] == [(device.end, 1)] * 2


class TestUserDataChecksum(unittest.TestCase):
    """Test the checksum of the user data."""

    def test_is_checksum_valid(self):
        """Test a right and a wrong checksum, both commands included."""
        data = bytes.fromhex("00010fff00e2011a2b3c0000005e")
        assert UserData(data).is_checksum_valid(0x2F, 0x00)
        assert not UserData(data).is_checksum_valid(0x2F, 0x01)
        assert not UserData(data[:-1] + b"\x5f").is_checksum_valid(0x2F, 0x00)


if __name__ == "__main__":
    unittest.main()
