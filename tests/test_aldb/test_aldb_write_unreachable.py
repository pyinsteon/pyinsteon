"""Test ALDB writes to a device that does not answer."""

# pylint: disable=protected-access
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from pyinsteon.aldb.aldb import ALDB
from pyinsteon.aldb.aldb_base import MAX_UNANSWERED_WRITES
from pyinsteon.aldb.aldb_battery import ALDBBattery
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.aldb.modem_aldb import ModemALDB
from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.device_types.hub import Hub
from pyinsteon.managers.device_health import FAILURE_BURST, get_health
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.link_manager import async_unlink_devices
from pyinsteon.managers.utils import create_device

from tests.utils import async_case, random_address, without_aldb_delta

setUpModule, tearDownModule = without_aldb_delta()

TRIES = 5
LINKS = 10
SUCCESS = ResponseStatus.SUCCESS
NO_ANSWER = ResponseStatus.DEVICE_UNRESPONSIVE


def _records(target, first_mem_addr=0x0FFF):
    """Return a loaded set of records, the first one for group 0."""
    records = {}
    for group in range(LINKS):
        mem_addr = first_mem_addr - 8 * group
        records[mem_addr] = ALDBRecord(mem_addr, group != 0, group, target, 0, 0, 0)
    mem_addr = first_mem_addr - 8 * LINKS
    records[mem_addr] = ALDBRecord(
        mem_addr, False, 0, "000000", 0, 0, 0, in_use=False, high_water_mark=True
    )
    return records


def _answer(aldb, respond):
    """Answer each write message with `respond(mem_addr)` and log the address."""
    sent = []

    async def async_send(mem_addr, **kwargs):
        sent.append(mem_addr)
        return respond(mem_addr)

    aldb._write_manager._write_handler.async_send = async_send
    return sent


def _setup_aldb(respond):
    """Return an ALDB with every record waiting to be deleted."""
    aldb = ALDB(random_address())
    aldb.load_saved_records(ALDBStatus.LOADED, _records(random_address()))
    sent = _answer(aldb, respond)
    _remove_all(aldb)
    return aldb, sent


def _create_device():
    """Return a dimmer with a random address."""
    return create_device(DeviceId(random_address(), 0x01, 0x20, 0x41))


def _remove_all(aldb):
    """Mark every record for deletion."""
    for rec in list(aldb.find(in_use=True)):
        aldb.remove(rec.mem_addr)


@patch("pyinsteon.aldb.modem_aldb.ImReadManager", Mock())
class TestWriteUnreachable(TestCase):
    """Test ALDB writes to a device that does not answer."""

    @async_case
    async def test_silent_device_stops_the_writes(self):
        """The rest is not sent, is reported and stays pending."""
        aldb, sent = _setup_aldb(lambda _: NO_ANSWER)
        pending = dict(aldb.pending_changes)

        with self.assertLogs("pyinsteon.aldb.aldb_base", "WARNING") as logs:
            assert await aldb.async_write() == (0, LINKS)

        assert len(sent) == MAX_UNANSWERED_WRITES * TRIES
        assert aldb.pending_changes == pending
        assert len(list(aldb.find(in_use=True))) == LINKS
        assert str(aldb.address) in logs.output[0]

    @async_case
    async def test_new_records_stay_pending(self):
        """New records that were not sent are all kept."""
        aldb, sent = _setup_aldb(lambda _: NO_ANSWER)
        aldb.clear_pending()
        targets = {random_address() for _ in range(LINKS)}
        for target in targets:
            aldb.add(group=1, target=target)

        assert await aldb.async_write() == (0, len(targets))
        assert len(sent) == MAX_UNANSWERED_WRITES * TRIES
        assert {rec.target for rec in aldb.pending_changes.values()} == targets

        sent = _answer(aldb, lambda _: SUCCESS)
        assert await aldb.async_write() == (len(targets), 0)
        assert len(set(sent)) == len(targets)

    @async_case
    async def test_writes_leave_the_health_tracker_alone(self):
        """Unanswered writes are not counted as failures of the device."""
        aldb, _ = _setup_aldb(lambda _: NO_ANSWER)
        await aldb.async_write()
        assert get_health(aldb.address).consecutive_failures == 0

    @async_case
    async def test_old_failures_do_not_end_a_write(self):
        """One missed record does not stop a device that failed before."""
        aldb, _ = _setup_aldb(lambda addr: NO_ANSWER if addr == 0x0FFF else SUCCESS)
        for _ in range(FAILURE_BURST - 1):
            get_health(aldb.address).record_failure()

        assert await aldb.async_write() == (LINKS - 1, 1)
        assert list(aldb.pending_changes) == [0x0FFF]

    @async_case
    async def test_an_answer_resets_the_count(self):
        """Only records missed in a row stop the write."""
        late = [NO_ANSWER] * (TRIES - 1) + [SUCCESS]
        refused = [ResponseStatus.DIRECT_NAK_ALDB] + [NO_ANSWER] * (TRIES - 1)
        missed = [NO_ANSWER] * TRIES * (MAX_UNANSWERED_WRITES - 1)
        for mode in (ReadWriteMode.STANDARD, ReadWriteMode.PEEK_POKE):
            for answer in (late, refused):
                with self.subTest(mode=mode, answer=answer):
                    aldb, _ = _setup_aldb(None)
                    aldb.read_write_mode = mode
                    # A record takes one write message, or eight pokes
                    if mode == ReadWriteMode.PEEK_POKE and answer is late:
                        answer = late * 8
                    pattern = missed + answer
                    send = AsyncMock(side_effect=pattern * LINKS)
                    aldb._write_manager._write_handler.async_send = send
                    aldb._write_manager._poke_manager = AsyncMock(async_poke=send)

                    await aldb.async_write()
                    rounds = LINKS // MAX_UNANSWERED_WRITES
                    assert send.await_count == rounds * len(pattern)

    @async_case
    async def test_refused_writes_do_not_stop(self):
        """A device that refuses writes, or a modem that does, is not silent."""
        for response in (ResponseStatus.DIRECT_NAK_ALDB, ResponseStatus.FAILURE):
            aldb, sent = _setup_aldb(lambda _, response=response: response)
            assert await aldb.async_write() == (0, LINKS)
            assert len(sent) == LINKS * TRIES

    @async_case
    async def test_peek_poke_device(self):
        """Writes with poke commands stop in the same way."""
        aldb, _ = _setup_aldb(None)
        aldb.read_write_mode = ReadWriteMode.PEEK_POKE
        poke = AsyncMock(return_value=NO_ANSWER)
        aldb._write_manager._poke_manager = AsyncMock(async_poke=poke)

        assert await aldb.async_write() == (0, LINKS)
        assert poke.await_count == MAX_UNANSWERED_WRITES * TRIES

    @async_case
    async def test_modem_writes_never_stop(self):
        """The modem's own failed writes do not stop the rest."""
        aldb = ModemALDB(random_address())
        aldb.read_write_mode = ReadWriteMode.EEPROM
        aldb.load_saved_records(ALDBStatus.LOADED, _records(random_address(), 0x1FFF))
        aldb._write_manager.async_write = AsyncMock(return_value=ResponseStatus.FAILURE)
        _remove_all(aldb)

        assert await aldb.async_write() == (0, LINKS)
        assert aldb._write_manager.async_write.await_count == LINKS


@patch("pyinsteon.aldb.modem_aldb.ImReadManager", Mock())
class TestRemoveUnreachableDevice(TestCase):
    """Test removing a device that does not answer."""

    def _setup(self, respond):
        """Return a manager, a device linked with its modem and the sent writes."""
        manager = DeviceManager()
        manager.modem = Hub(random_address(), 0x03, 0x33, 0xA5)
        device = _create_device()
        manager[device.address] = device
        device.aldb.load_saved_records(
            ALDBStatus.LOADED, _records(manager.modem.address)
        )
        modem_aldb = manager.modem.aldb
        modem_aldb.read_write_mode = ReadWriteMode.EEPROM
        modem_aldb.load_saved_records(
            ALDBStatus.LOADED, _records(device.address, 0x1FFF)
        )
        modem_aldb._write_manager.async_write = AsyncMock(return_value=SUCCESS)
        return manager, device, _answer(device.aldb, respond)

    @async_case
    async def test_modem_links_are_removed(self):
        """The modem's links are removed after a bounded number of writes."""
        manager, device, sent = self._setup(lambda _: NO_ANSWER)

        assert await manager.async_remove_device(device.address) == LINKS
        # Once for the other links and once more for group 0
        assert len(sent) == 2 * MAX_UNANSWERED_WRITES * TRIES
        assert not list(manager.modem.aldb.find(target=device.address, in_use=True))

    @async_case
    async def test_group_0_goes_last(self):
        """A device that answers also loses its group 0 link, after the others."""
        manager, device, sent = self._setup(lambda _: SUCCESS)

        assert await manager.async_remove_device(device.address) == LINKS
        assert len(sent) == LINKS
        assert sent[-1] == 0x0FFF

    @async_case
    async def test_battery_device_loses_its_group_0_link(self):
        """A write that stopped earlier does not keep the group 0 link."""
        manager, device, _ = self._setup(None)
        queue = []
        aldb = ALDBBattery(
            device.address,
            run_command=lambda cmd, **kwargs: queue.append((cmd, kwargs)),
        )
        aldb.load_saved_records(ALDBStatus.LOADED, _records(manager.modem.address))
        device._aldb = aldb

        # The device fell asleep during an earlier write
        _answer(aldb, lambda _: NO_ANSWER)
        _remove_all(aldb)
        assert await aldb.async_write_on_wake() == (0, LINKS)
        aldb.clear_pending()

        await manager.async_remove_device(device.address)
        _answer(aldb, lambda _: SUCCESS)
        for command, kwargs in queue:
            await command(**kwargs)
        assert not list(aldb.find(target=manager.modem.address, in_use=True))

    @async_case
    async def test_pair_again_after_removal(self):
        """A device that is paired again loads its links and gets the default ones."""
        manager, device, _ = self._setup(lambda _: NO_ANSWER)
        await manager.async_remove_device(device.address)

        device = create_device(DeviceId(device.address, 0x01, 0x20, 0x41))
        manager[device.address] = device
        sent = _answer(device.aldb, lambda _: SUCCESS)
        hwm = ALDBRecord(
            0x0FFF, False, 0, "000000", 0, 0, 0, in_use=False, high_water_mark=True
        )

        async def async_read(*args, **kwargs):
            yield hwm

        device.aldb._read_manager.async_read = async_read

        with patch("pyinsteon.devices", manager):
            assert await device.async_add_default_links() == SUCCESS
        assert device.aldb.is_loaded
        assert len(sent) == len(device.default_links)


@patch("pyinsteon.aldb.modem_aldb.ImReadManager", Mock())
class TestUnlinkDevices(TestCase):
    """Test removing the links to another device."""

    def _setup(self, respond):
        """Return a device, the address it is linked to and the sent writes."""
        device, target = _create_device(), random_address()
        device.aldb.load_saved_records(ALDBStatus.LOADED, _records(target))
        return device, target, _answer(device.aldb, respond)

    @async_case
    async def test_silent_device(self):
        """All links are tried in one write, which stops early."""
        device, target, sent = self._setup(lambda _: NO_ANSWER)
        result = await async_unlink_devices(device, target)
        assert result == ResponseStatus.FAILURE
        assert len(sent) == MAX_UNANSWERED_WRITES * TRIES
        assert len(device.aldb.pending_changes) == LINKS

    @async_case
    async def test_answering_device(self):
        """Every link is removed with one message each."""
        device, target, sent = self._setup(lambda _: SUCCESS)
        assert await async_unlink_devices(device, target) == SUCCESS
        assert len(sent) == LINKS
        assert not list(device.aldb.find(target=target, in_use=True))

    @async_case
    async def test_one_missed_link_is_reported(self):
        """A link that is not removed makes the result a failure."""
        device, target, _ = self._setup(
            lambda addr: NO_ANSWER if addr == 0x0FFF else SUCCESS
        )
        result = await async_unlink_devices(device, target)
        assert result == ResponseStatus.FAILURE
        assert list(device.aldb.pending_changes) == [0x0FFF]

    @async_case
    async def test_no_matching_links(self):
        """Without a matching link nothing is written, also no older change."""
        device, _, sent = self._setup(lambda _: SUCCESS)
        device.aldb.remove(0x0FFF)
        assert await async_unlink_devices(device, random_address()) == SUCCESS
        assert not sent
        assert list(device.aldb.pending_changes) == [0x0FFF]

    @async_case
    async def test_unlink_from_the_modem(self):
        """Both sides are written, also with several links in the modem."""
        device, _, sent = self._setup(lambda _: SUCCESS)
        modem = Hub(random_address(), 0x03, 0x33, 0xA5)
        device.aldb.load_saved_records(ALDBStatus.LOADED, _records(modem.address))
        modem.aldb.read_write_mode = ReadWriteMode.EEPROM
        modem.aldb.load_saved_records(
            ALDBStatus.LOADED, _records(device.address, 0x1FFF)
        )
        write = AsyncMock(return_value=SUCCESS)
        modem.aldb._write_manager.async_write = write

        assert await async_unlink_devices(device, modem) == SUCCESS
        assert len(sent) == LINKS
        assert write.await_count == LINKS
