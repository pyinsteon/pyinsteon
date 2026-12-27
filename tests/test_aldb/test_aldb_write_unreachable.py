"""Test ALDB writes to a device that does not answer."""

# pylint: disable=protected-access
from unittest import TestCase
from unittest.mock import AsyncMock

from pyinsteon.aldb.aldb import ALDB
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.aldb.modem_aldb import ModemALDB
from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.device_types.hub import Hub
from pyinsteon.managers.device_health import FAILURE_BURST, get_health
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.utils import create_device

from tests.utils import async_case, random_address

TRIES = 5
LINKS = 8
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


def _remove_all(aldb):
    """Mark every record for deletion."""
    for rec in list(aldb.find(in_use=True)):
        aldb.remove(rec.mem_addr)


class TestWriteUnreachable(TestCase):
    """Test ALDB writes to a device that does not answer."""

    @async_case
    async def test_silent_device_stops_the_writes(self):
        """The rest is not sent, is reported and stays pending."""
        aldb, sent = _setup_aldb(lambda _: NO_ANSWER)
        pending = dict(aldb.pending_changes)

        with self.assertLogs("pyinsteon.aldb.aldb_base", "WARNING") as logs:
            assert await aldb.async_write() == (0, LINKS)

        assert len(sent) == FAILURE_BURST * TRIES
        assert aldb.pending_changes == pending
        assert len(list(aldb.find(in_use=True))) == LINKS
        assert not get_health(aldb.address).can_attempt_maintenance()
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
        assert len(sent) == FAILURE_BURST * TRIES
        assert {rec.target for rec in aldb.pending_changes.values()} == targets

        sent = _answer(aldb, lambda _: SUCCESS)
        assert await aldb.async_write() == (len(targets), 0)
        assert len(set(sent)) == len(targets)

    @async_case
    async def test_write_during_backoff_gets_a_full_try(self):
        """A write in backoff is tried in full, but only the first one."""
        for force in (False, True):
            aldb, sent = _setup_aldb(lambda _: NO_ANSWER)
            for _ in range(FAILURE_BURST):
                get_health(aldb.address).record_failure()

            assert await aldb.async_write(force=force) == (0, LINKS)
            assert sent == [0x0FFF] * TRIES

    @async_case
    async def test_device_back_during_backoff(self):
        """A device in backoff that answers gets every write.

        An acknowledged write does not end the backoff.
        """
        aldb, sent = _setup_aldb(lambda _: SUCCESS)
        for _ in range(FAILURE_BURST):
            get_health(aldb.address).record_failure()

        assert await aldb.async_write() == (LINKS, 0)
        assert len(sent) == LINKS
        assert not get_health(aldb.address).can_attempt_maintenance()

    @async_case
    async def test_slow_device_is_not_a_failure(self):
        """A device that answers only the last try gets every write."""
        tries = {}

        def respond(mem_addr):
            tries[mem_addr] = tries.get(mem_addr, 0) + 1
            return SUCCESS if tries[mem_addr] == TRIES else NO_ANSWER

        aldb, _ = _setup_aldb(respond)
        assert await aldb.async_write() == (LINKS, 0)
        assert get_health(aldb.address).consecutive_failures == 0

    @async_case
    async def test_one_missed_write_does_not_stop_the_rest(self):
        """The records after a missed one are still written."""
        aldb, _ = _setup_aldb(lambda addr: NO_ANSWER if addr == 0x0FFF else SUCCESS)
        assert await aldb.async_write() == (LINKS - 1, 1)
        assert list(aldb.pending_changes) == [0x0FFF]
        assert get_health(aldb.address).consecutive_failures == 1

    @async_case
    async def test_refused_write_is_not_a_silent_device(self):
        """A device that refuses writes, or a modem that does, is not blamed."""
        for response in (ResponseStatus.DIRECT_NAK_ALDB, ResponseStatus.FAILURE):
            aldb, sent = _setup_aldb(lambda _, response=response: response)
            assert await aldb.async_write() == (0, LINKS)
            assert len(sent) == LINKS * TRIES
            assert get_health(aldb.address).consecutive_failures == 0

    @async_case
    async def test_one_answered_try_is_not_a_silent_device(self):
        """One answer among the tries is enough, whichever try it is."""
        for mode in (ReadWriteMode.STANDARD, ReadWriteMode.PEEK_POKE):
            for answered in (0, TRIES - 1):
                with self.subTest(mode=mode, answered=answered):
                    tries = [NO_ANSWER] * TRIES
                    tries[answered] = ResponseStatus.DIRECT_NAK_ALDB
                    send = AsyncMock(side_effect=tries * LINKS)
                    aldb, _ = _setup_aldb(None)
                    aldb.read_write_mode = mode
                    aldb._write_manager._write_handler.async_send = send
                    aldb._write_manager._poke_manager = AsyncMock(async_poke=send)
                    health = get_health(aldb.address)
                    for _ in range(FAILURE_BURST):
                        health.record_failure()

                    assert await aldb.async_write() == (0, LINKS)
                    # Every record was tried, also in backoff
                    assert send.await_count == LINKS * TRIES
                    assert health.consecutive_failures == FAILURE_BURST

    @async_case
    async def test_peek_poke_device(self):
        """Writes with poke commands stop in the same way."""
        aldb, _ = _setup_aldb(lambda _: NO_ANSWER)
        aldb.read_write_mode = ReadWriteMode.PEEK_POKE
        poke = AsyncMock(return_value=NO_ANSWER)
        aldb._write_manager._poke_manager = AsyncMock(async_poke=poke)

        assert await aldb.async_write() == (0, LINKS)
        assert poke.await_count == FAILURE_BURST * TRIES

    @async_case
    async def test_modem_writes_never_stop(self):
        """The modem's own writes do not use the backoff."""
        aldb = ModemALDB(random_address())
        aldb.read_write_mode = ReadWriteMode.EEPROM
        aldb.load_saved_records(ALDBStatus.LOADED, _records(random_address(), 0x1FFF))
        for _ in range(FAILURE_BURST):
            get_health(aldb.address).record_failure()
        aldb._write_manager.async_write = AsyncMock(return_value=ResponseStatus.FAILURE)
        _remove_all(aldb)

        assert await aldb.async_write() == (0, LINKS)
        assert aldb._write_manager.async_write.await_count == LINKS


class TestRemoveUnreachableDevice(TestCase):
    """Test removing a device that does not answer."""

    @async_case
    async def test_modem_links_are_removed(self):
        """The modem's links are removed after a bounded number of writes."""
        manager = DeviceManager()
        manager.modem = Hub(random_address(), 0x03, 0x33, 0xA5)
        device = create_device(DeviceId(random_address(), 0x01, 0x20, 0x41))
        manager[device.address] = device

        device.aldb.load_saved_records(
            ALDBStatus.LOADED, _records(manager.modem.address)
        )
        sent = _answer(device.aldb, lambda _: NO_ANSWER)

        modem_aldb = manager.modem.aldb
        modem_aldb.read_write_mode = ReadWriteMode.EEPROM
        modem_aldb.load_saved_records(
            ALDBStatus.LOADED, _records(device.address, 0x1FFF)
        )
        modem_aldb._write_manager.async_write = AsyncMock(return_value=SUCCESS)

        assert await manager.async_remove_device(device.address) == LINKS
        # The second pass, for group 0, adds one more write
        assert len(sent) == (FAILURE_BURST + 1) * TRIES
        assert not list(modem_aldb.find(target=device.address, in_use=True))
        assert len(device.aldb.pending_changes) == LINKS
