"""Test ALDB writes and loads that overlap."""

# pylint: disable=protected-access
import asyncio
from itertools import product
from unittest import TestCase
from unittest.mock import patch

import async_timeout

from pyinsteon.aldb.aldb import ALDB
from pyinsteon.aldb.aldb_battery import ALDBBattery
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.device_types.hub import Hub
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.utils import create_device

from tests.utils import async_case, random_address, without_aldb_delta

setUpModule, tearDownModule = without_aldb_delta()

SUCCESS = ResponseStatus.SUCCESS
NO_ANSWER = ResponseStatus.DEVICE_UNRESPONSIVE
OLD, NEW_1, NEW_2, NEW_3 = "010101", "a1a1a1", "b2b2b2", "c3c3c3"


class FakeMemory:
    """The link memory of a device, or of a modem read by address."""

    def __init__(self, aldb, links=1):
        """Load the ALDB with links to the old device and connect it to the memory."""
        self.aldb = aldb
        self.top = aldb.first_mem_addr
        self.answers = True
        self.hit_erased = False
        self.sent = []
        self.reads = 0
        self.records = {}
        for i in range(links):
            addr = self.top - 8 * i
            self.records[addr] = ALDBRecord(addr, True, i + 1, OLD, 0, 0, 0)
        aldb.load_saved_records(
            ALDBStatus.LOADED, {**self.records, **self._end()}, self.top
        )
        aldb._read_manager = self
        aldb._write_manager.async_write = self._write

    def _end(self):
        addr = self.top - 8 * len(self.records)
        return {
            addr: ALDBRecord(
                addr, False, 0, "000000", 0, 0, 0, in_use=False, high_water_mark=True
            )
        }

    async def _write(self, record, force=False):
        self.sent.append(record.mem_addr)
        await asyncio.sleep(0.01)
        if not self.answers:
            return NO_ANSWER
        self.records[record.mem_addr] = record
        return SUCCESS

    async def async_read(self, mem_addr=0, num_recs=0, **kwargs):
        """Yield the records in the memory."""
        self.reads += 1
        await asyncio.sleep(0.01)
        if self.answers:
            for addr, rec in {**self.records, **self._end()}.items():
                if num_recs != 1 or addr == (mem_addr or self.top):
                    yield rec

    async def async_read_record(self, mem_addr):
        """Return one record, as from the EEPROM of a modem."""
        self.reads += 1
        await asyncio.sleep(0.001)
        if self.answers:
            return {**self.records, **self._end()}.get(mem_addr)
        return None

    async def async_load_standard(self):
        """Yield the links, as from a modem that is read link by link."""
        for rec in self.records.values():
            await asyncio.sleep(0.01)
            yield rec

    async def async_stop(self):
        """Stop reading."""

    @property
    def targets(self):
        """Return the targets of the links in the memory."""
        return {rec.target.id for rec in self.records.values() if rec.is_in_use}


def _device(links=1):
    return FakeMemory(ALDB(random_address()), links)


def _hub():
    # A real reader that is replaced leaves its topic behind for other tests
    with patch("pyinsteon.aldb.modem_aldb.ImReadManager"):
        return Hub(random_address(), 0x03, 0x33, 0xA5)


def _modem(links=1):
    aldb = _hub().aldb
    aldb.read_write_mode = ReadWriteMode.EEPROM
    return FakeMemory(aldb, links)


def _battery(links=1):
    queue = []

    def run_command(command, **kwargs):
        queue.append((command, kwargs))

    aldb = ALDBBattery(random_address(), run_command=run_command)
    return FakeMemory(aldb, links), queue


def _pending(aldb):
    return {rec.target.id for rec in aldb.pending_changes.values()}


async def _start(coro):
    """Start a task and let it send its first message."""
    task = asyncio.create_task(coro)
    # Not a fixed time, on a busy computer the write could be done by then
    for _ in range(5):
        await asyncio.sleep(0)
    return task


class TestOverlappingWrites(TestCase):
    """Test changes and writes during a write."""

    @async_case
    async def test_second_write_with_a_new_link(self):
        """Both links are written and each call counts its own."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup()
                memory.aldb.add(group=1, target=NEW_1)
                first = await _start(memory.aldb.async_write())
                memory.aldb.add(group=1, target=NEW_2)
                second = await _start(memory.aldb.async_write())
                memory.aldb.add(group=1, target=NEW_3)
                third = await _start(memory.aldb.async_write())

                assert await asyncio.gather(first, second, third) == [(1, 0)] * 3
                assert memory.targets == {OLD, NEW_1, NEW_2, NEW_3}
                assert len(set(memory.sent)) == 3
                assert not memory.aldb.pending_changes

    @async_case
    async def test_link_added_during_a_write_stays_pending(self):
        """A link without its own write is kept, and is not counted."""
        for answers, result in ((True, (1, 0)), (False, (0, 1))):
            with self.subTest(answers=answers):
                memory = _device()
                memory.answers = answers
                memory.aldb.add(group=1, target=NEW_1)
                write = await _start(memory.aldb.async_write())
                memory.aldb.add(group=1, target=NEW_2)
                assert await write == result
                assert _pending(memory.aldb) == {NEW_2} | (
                    set() if answers else {NEW_1}
                )

                memory.answers = True
                await memory.aldb.async_write()
                assert memory.targets == {OLD, NEW_1, NEW_2}

    @async_case
    async def test_newer_change_to_the_record_being_written(self):
        """The newest change wins, whether or not the first write succeeds."""
        for answers in (True, False):
            with self.subTest(answers=answers):
                memory = _device()
                memory.answers = answers
                memory.aldb.modify(memory.top, data1=1)
                write = await _start(memory.aldb.async_write())
                memory.aldb.modify(memory.top, data1=2)
                await write

                memory.answers = True
                assert await memory.aldb.async_write() == (1, 0)
                assert memory.records[memory.top].data1 == 2

    @async_case
    async def test_link_added_again_while_it_is_removed(self):
        """A link that is added again during its removal is written again."""
        memory = _device()
        memory.aldb.remove(memory.top)
        write = await _start(memory.aldb.async_write())
        memory.aldb.add(group=1, target=OLD, controller=True)
        await write
        await memory.aldb.async_write()
        assert memory.targets == {OLD}
        assert not memory.aldb.pending_changes

    @async_case
    async def test_two_writes_without_an_answer(self):
        """Nothing is dropped when both writes fail."""
        memory = _device(8)
        memory.answers = False
        for addr in memory.records:
            memory.aldb.remove(addr)
        writes = asyncio.gather(memory.aldb.async_write(), memory.aldb.async_write())
        assert await writes == [(0, 8), (0, 8)]
        assert len(memory.aldb.pending_changes) == 8

    @async_case
    async def test_clear_pending_during_a_write(self):
        """A reset drops what is not sent yet, also for a write that waits."""
        memory = _device(4)
        for addr in memory.records:
            memory.aldb.remove(addr)
        first = await _start(memory.aldb.async_write())
        second = await _start(memory.aldb.async_write())
        memory.aldb.clear_pending()
        assert await asyncio.gather(first, second) == [(1, 0), (0, 0)]
        assert memory.sent == [memory.top]
        assert not memory.aldb.pending_changes

    @async_case
    async def test_default_links_for_two_devices(self):
        """The modem gets the links of both devices."""
        manager = DeviceManager()
        manager.modem = _hub()
        manager.modem.aldb.read_write_mode = ReadWriteMode.EEPROM
        modem = FakeMemory(manager.modem.aldb)
        devices = []
        for address in (NEW_1, NEW_2):
            devices.append(create_device(DeviceId(address, 0x01, 0x20, 0x41)))
            FakeMemory(devices[-1].aldb)

        with patch("pyinsteon.devices", manager):
            results = await asyncio.gather(
                *(device.async_add_default_links() for device in devices)
            )
        assert results == [SUCCESS, SUCCESS]
        links = [rec.target.id for rec in modem.records.values()]
        for device in devices:
            assert links.count(device.address.id) == len(device.default_links)


class TestLoadAndWrite(TestCase):
    """Test a load during a write and a write during a load."""

    @async_case
    async def test_load_during_a_write(self):
        """The load waits, and the write sends everything."""
        for setup in (_device, _modem):
            for refresh in (True, False):
                with self.subTest(setup=setup.__name__, refresh=refresh):
                    memory = setup(4)
                    for addr in memory.records:
                        memory.aldb.modify(addr, target=NEW_1)
                    write = await _start(memory.aldb.async_write())
                    load = await _start(memory.aldb.async_load(refresh=refresh))
                    assert not memory.reads
                    memory.aldb.add(group=9, target=NEW_2)

                    assert await write == (4, 0)
                    assert await load == ALDBStatus.LOADED
                    assert memory.reads
                    assert memory.targets == {NEW_1}
                    assert _pending(memory.aldb) == {NEW_2}

    @async_case
    async def test_read_back_during_a_write(self):
        """Reading a record back after a pre-NAK does not wait for the write."""
        memory = _device()
        memory.aldb.modify(memory.top, data1=1)
        write_record = memory.aldb._write_manager.async_write

        async def pre_nak(record, force=False):
            await write_record(record, force)
            return ResponseStatus.DIRECT_NAK_PRE_NAK

        memory.aldb._write_manager.async_write = pre_nak
        assert await asyncio.wait_for(memory.aldb.async_write(), 1) == (1, 0)
        assert memory.reads == 1

    @async_case
    async def test_write_behind_a_reload(self):
        """A link is kept when a reload runs between adding and writing it."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup()
                memory.aldb.add(group=1, target=NEW_1)
                first = await _start(memory.aldb.async_write())
                load = await _start(memory.aldb.async_load(refresh=True))
                memory.aldb.add(group=1, target=NEW_2)
                second = await _start(memory.aldb.async_write())

                await load
                assert await asyncio.gather(first, second) == [(1, 0), (1, 0)]
                assert memory.targets == {OLD, NEW_1, NEW_2}

    @async_case
    async def test_write_during_a_failed_reload(self):
        """A reload that fails keeps a link that was added meanwhile."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup()
                memory.answers = False
                load = await _start(memory.aldb.async_load(refresh=True))
                memory.aldb.add(group=1, target=NEW_1)
                write = await _start(memory.aldb.async_write())
                await load
                memory.answers = True
                assert await write == (1, 0)
                assert memory.targets == {OLD, NEW_1}

    @async_case
    async def test_reload_drops_reported_failures(self):
        """A reload still drops changes that a write reported as failed."""
        memory = _device()
        memory.answers = False
        memory.aldb.add(group=1, target=NEW_1)
        write = await _start(memory.aldb.async_write())
        memory.aldb.add(group=1, target=NEW_2)
        assert await write == (0, 1)
        memory.answers = True
        await memory.aldb.async_load(refresh=True)
        assert _pending(memory.aldb) == {NEW_2}


class TestChangedSlot(TestCase):
    """Test unsent changes to a slot that a load finds changed."""

    async def _load(self, memory, dropped, refresh=True):
        """Load and check whether the change to the last slot is dropped."""
        addr = memory.top - 8
        logger = "pyinsteon.aldb.aldb_base"
        if not dropped:
            with self.assertNoLogs(logger, "WARNING"):
                await memory.aldb.async_load(refresh=refresh)
            assert addr in memory.aldb.pending_changes
            return
        with self.assertLogs(logger, "WARNING") as logs:
            await memory.aldb.async_load(refresh=refresh)
        assert str(memory.aldb.address) in logs.output[0]
        assert f"0x{addr:04X}" in logs.output[0]
        assert addr not in memory.aldb.pending_changes

    @async_case
    async def test_slot_reused(self):
        """A link that took the slot is not erased or replaced."""
        for setup in (_device, _modem, lambda links: _battery(links)[0]):
            for refresh in (True, False):
                for change in ({"in_use": False}, {"data1": 5}):
                    with self.subTest(setup=setup, refresh=refresh, change=change):
                        memory = setup(2)
                        addr = memory.top - 8
                        memory.aldb.modify(addr, **change)
                        memory.aldb.add(group=1, target=NEW_2)
                        memory.records[addr] = ALDBRecord(addr, True, 5, NEW_1, 0, 0, 0)
                        if isinstance(memory.aldb, ALDBBattery):
                            memory.aldb.async_load = memory.aldb.async_load_on_wake
                            memory.aldb.async_write = memory.aldb.async_write_on_wake
                        await self._load(memory, True, refresh)
                        # A later refresh must not bring the change back
                        await memory.aldb.async_load(refresh=True)
                        assert await memory.aldb.async_write() == (1, 0)
                        assert memory.targets == {OLD, NEW_1, NEW_2}

    @async_case
    async def test_waiting_write_counts_a_dropped_change(self):
        """A write that waited for the load does not report a success."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup(2)
                addr = memory.top - 8
                memory.records[addr] = ALDBRecord(addr, True, 5, NEW_1, 0, 0, 0)
                memory.aldb.remove(addr)
                memory.aldb.add(group=1, target=NEW_2)
                load = await _start(memory.aldb.async_load(refresh=True))
                write = await _start(memory.aldb.async_write())
                assert await load == ALDBStatus.LOADED
                assert await write == (1, 1)
                assert memory.targets == {OLD, NEW_1, NEW_2}
                assert await memory.aldb.async_write() == (0, 0)

    @async_case
    async def test_waiting_write_counts_a_dropped_failure(self):
        """A second write does not report a success if a reload drops the change."""
        memory = _device()
        memory.answers = False
        memory.aldb.add(group=1, target=NEW_1)
        first = await _start(memory.aldb.async_write())
        load = await _start(memory.aldb.async_load(refresh=True))
        second = await _start(memory.aldb.async_write())
        assert await first == (0, 1)
        await load
        assert await second == (0, 1)
        assert not memory.aldb.pending_changes

    @async_case
    async def test_slot_is_the_high_water_mark(self):
        """A link that is gone is not written over the end of the list."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup(2)
                addr = memory.top - 8
                memory.aldb.modify(addr, data1=5)
                del memory.records[addr]
                await self._load(memory, True)
                assert await memory.aldb.async_write() == (0, 0)
                assert not memory.sent

    @async_case
    async def test_slot_unchanged(self):
        """The change is kept and written."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup(2)
                addr = memory.top - 8
                memory.aldb.modify(addr, data1=5)
                # The device updates the hop bits of a controller by itself
                memory.records[addr] = ALDBRecord(
                    addr, True, 2, OLD, 0, 0, 0, bit4=True
                )
                await self._load(memory, False)
                assert await memory.aldb.async_write() == (1, 0)
                assert memory.records[addr].data1 == 5

    @async_case
    async def test_edit_during_a_load(self):
        """An edit of a record that was just loaded is kept."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup(2)
                addr = memory.top - 8
                memory.records[addr] = ALDBRecord(addr, True, 5, NEW_1, 0, 0, 0)
                load = asyncio.create_task(memory.aldb.async_load(refresh=True))
                while (rec := memory.aldb[addr]) is None or rec.target.id == OLD:
                    await asyncio.sleep(0)
                assert not load.done()
                memory.aldb.modify(addr, data1=5)

                assert await load == ALDBStatus.LOADED
                assert await memory.aldb.async_write() == (1, 0)
                assert memory.records[addr].target.id == NEW_1
                assert memory.records[addr].data1 == 5

    @async_case
    async def test_failed_refresh_keeps_the_change(self):
        """The old records are back, and so is the change."""
        for setup in (_device, _modem):
            with self.subTest(setup=setup.__name__):
                memory = setup(2)
                memory.aldb.modify(memory.top - 8, data1=5)
                memory.answers = False
                status = await memory.aldb.async_load(refresh=True)
                assert status == ALDBStatus.LOADED
                memory.answers = True
                assert await memory.aldb.async_write() == (1, 0)
                assert memory.records[memory.top - 8].data1 == 5

    @async_case
    async def test_link_added_again_to_an_erased_slot(self):
        """An i3 device erases a deleted record, but the slot is still free."""
        memory = _device(2)
        addr = memory.top - 8
        memory.aldb.remove(addr)
        write = await _start(memory.aldb.async_write())
        memory.aldb.add(group=2, target=OLD, controller=True)
        assert await write == (1, 0)
        memory.records[addr] = ALDBRecord(
            addr, False, 0, "000000", 0, 0, 0, in_use=False
        )
        await self._load(memory, False)
        assert await memory.aldb.async_write() == (1, 0)
        assert memory.records[addr].target.id == OLD

    @async_case
    async def test_modem_in_standard_mode(self):
        """The slots move after a delete, but the change still finds its link."""
        memory = _modem(3)
        memory.aldb.read_write_mode = ReadWriteMode.STANDARD
        addr = memory.top - 8
        memory.aldb.remove(addr)

        async def async_load_standard():
            for group in (2, 3):
                yield ALDBRecord(0, True, group, OLD, 0, 0, 0)

        memory.async_load_standard = async_load_standard
        with self.assertNoLogs("pyinsteon.aldb.aldb_base", "WARNING"):
            await memory.aldb.async_load(refresh=True)
        (change,) = memory.aldb.pending_changes.values()
        assert (change.group, change.is_in_use) == (2, False)


class TestInterruptedWrite(TestCase):
    """Test a write that is cancelled or raises."""

    async def _check(self, memory):
        """Check that nothing is lost and that writes and loads still work."""
        assert len(memory.aldb.pending_changes) == 3
        assert await asyncio.wait_for(memory.aldb.async_write(), 1) == (3, 0)
        await asyncio.wait_for(memory.aldb.async_load(refresh=True), 1)
        assert memory.targets == {OLD, NEW_1, NEW_2, NEW_3}

    def _setup(self):
        memory = _device()
        for target in (NEW_1, NEW_2, NEW_3):
            memory.aldb.add(group=1, target=target)
        return memory

    @async_case
    async def test_cancelled_write(self):
        """A cancelled write keeps its changes and lets the next one run."""
        memory = self._setup()
        write = await _start(memory.aldb.async_write())
        write.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await write
        await self._check(memory)

    @async_case
    async def test_write_that_raises(self):
        """A write that raises keeps its changes and lets the next one run."""
        memory = self._setup()
        with patch.object(
            memory.aldb._write_manager, "async_write", side_effect=OSError
        ):
            with self.assertRaises(OSError):
                await memory.aldb.async_write()
        await self._check(memory)


class TestBatteryQueue(TestCase):
    """Test writes and loads that wait until a battery device wakes up."""

    async def _wake(self, queue):
        for command, kwargs in list(queue):
            queue.pop(0)
            await command(**kwargs)

    @async_case
    async def test_link_added_after_a_queued_reload(self):
        """A queued reload does not drop a link that is written after it."""
        memory, queue = _battery()
        await memory.aldb.async_load(refresh=True)
        memory.aldb.add(group=1, target=NEW_1)
        await memory.aldb.async_write()
        await self._wake(queue)
        assert memory.targets == {OLD, NEW_1}

    @async_case
    async def test_reload_after_a_failed_write(self):
        """The caller is not told about a failure, so the link stays pending."""
        memory, queue = _battery()
        memory.aldb.add(group=1, target=NEW_1)
        await memory.aldb.async_write()
        await memory.aldb.async_load(refresh=True)
        memory.answers = False
        await self._wake(queue)
        assert _pending(memory.aldb) == {NEW_1}

    @async_case
    async def test_link_added_while_the_queue_runs(self):
        """A link added during a write on wake up is written by the next one."""
        memory, queue = _battery()
        memory.aldb.add(group=1, target=NEW_1)
        await memory.aldb.async_write()
        wake = await _start(self._wake(queue))
        memory.aldb.add(group=1, target=NEW_2)
        await memory.aldb.async_write()
        await wake
        await self._wake(queue)
        assert memory.targets == {OLD, NEW_1, NEW_2}


class TestCancelledLoad(TestCase):
    """Test a load that is cancelled before it is done."""

    async def _cancel_load(self, memory, **kwargs):
        load = await _start(memory.aldb.async_load(**kwargs))
        assert memory.aldb.status == ALDBStatus.LOADING
        load.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await load

    @async_case
    async def test_links_are_kept(self):
        """The links from before the load are still there and can be written."""
        for setup, refresh in ((_device, True), (_device, False), (_modem, True)):
            with self.subTest(setup=setup.__name__, refresh=refresh):
                memory = setup(3)
                before = dict(memory.aldb.items())
                memory.aldb.modify(memory.top, data1=5)
                await self._cancel_load(memory, refresh=refresh)
                assert memory.aldb.status == ALDBStatus.LOADED
                assert dict(memory.aldb.items()) == before
                assert await memory.aldb.async_write() == (1, 0)
                assert memory.records[memory.top].data1 == 5

    @async_case
    async def test_incomplete_list(self):
        """A load that completes a list keeps what it has read so far."""
        memory = _device(5)
        for addr in list(memory.aldb)[2:]:
            memory.aldb._records.pop(addr)
        memory.aldb._update_status(ALDBStatus.PARTIAL)
        load = await _start(memory.aldb.async_load())
        async with async_timeout.timeout(5):
            while len(memory.aldb) < 4:
                await asyncio.sleep(0)
        load.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await load
        assert memory.aldb.status == ALDBStatus.PARTIAL
        assert len(memory.aldb) == 4

    @async_case
    async def test_first_load(self):
        """A list that was never loaded is not reported as loading or complete."""
        for setup, mode in (
            (_device, None),
            (_modem, ReadWriteMode.EEPROM),
            (_modem, ReadWriteMode.STANDARD),
        ):
            for started in (False, True):
                with self.subTest(setup=setup.__name__, mode=mode, started=started):
                    memory = setup(3)
                    memory.aldb.clear()
                    memory.aldb._update_status(ALDBStatus.EMPTY)
                    if mode is not None:
                        memory.aldb.read_write_mode = mode
                    load = await _start(memory.aldb.async_load())
                    async with async_timeout.timeout(5):
                        while started and not len(memory.aldb):
                            await asyncio.sleep(0.001)
                    load.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await load
                    assert memory.aldb.status == (
                        ALDBStatus.PARTIAL if len(memory.aldb) else ALDBStatus.EMPTY
                    )
                    assert not memory.aldb.is_loaded
                    assert await memory.aldb.async_load() == ALDBStatus.LOADED

    @async_case
    async def test_battery_device(self):
        """A load that waited for the wake-up is no different."""
        memory, queue = _battery(3)
        await memory.aldb.async_load(refresh=True)
        command, kwargs = queue.pop()
        load = await _start(command(**kwargs))
        load.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await load
        assert memory.aldb.status == ALDBStatus.LOADED
        assert len(memory.aldb) == 4


class TestLateRecords(TestCase):
    """Test the real reader with a device that still answers a cancelled load."""

    def setUp(self):
        """Do not wait 10 seconds for a device that is done."""
        timer = patch("pyinsteon.managers.aldb_read_manager.TIMER_RECORD", 0.6)
        timer.start()
        self.addCleanup(timer.stop)

    def _connect(self, top, copies=1, lost=None):
        """Return the ALDB of a device with 5 links and the requests it gets."""
        aldb = ALDB(random_address())
        records = {
            addr: ALDBRecord(addr, True, 1, OLD, 0, 0, 0)
            for addr in range(top, top - 40, -8)
        }
        records[top - 40] = ALDBRecord(
            top - 40, False, 0, "000000", 0, 0, 0, in_use=False, high_water_mark=True
        )
        requests = []
        busy = asyncio.Lock()

        async def answer(mem_addr, num_recs):
            async with busy:
                for addr in range(mem_addr or top, top - 48, -8):
                    await asyncio.sleep(0.2)
                    for _ in range(copies if addr != lost or num_recs else 0):
                        aldb._read_manager._record_queue.put_nowait(records[addr])
                    if num_recs:
                        return

        async def async_send(mem_addr, num_recs):
            requests.append((mem_addr, num_recs))
            self.answers.append(asyncio.create_task(answer(mem_addr, num_recs)))
            return SUCCESS

        self.answers = []
        aldb._read_manager._read_handler.async_send = async_send
        return aldb, requests

    async def _load_after_a_cancelled_load(self, top, copies, loaded_before, lost):
        aldb, requests = self._connect(top, copies, top if lost else None)
        if loaded_before:
            await aldb.async_load()
            requests.clear()
        load = asyncio.create_task(aldb.async_load(refresh=True))
        async with async_timeout.timeout(5):
            while (0, 0) not in requests or len(aldb) < 2:
                await asyncio.sleep(0.001)
        load.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await load
        async with async_timeout.timeout(20):
            status = await aldb.async_load(refresh=True)
        return status, aldb.first_mem_addr, len(aldb)

    @async_case
    async def test_load_after_a_cancelled_load(self):
        """The list is complete, also with repeated records or a lost first one."""
        cases = list(product((0x0FFF, 0x0FF7), (1, 2), (False, True), (False, True)))
        results = await asyncio.gather(
            *(self._load_after_a_cancelled_load(*case) for case in cases)
        )
        for case, result in zip(cases, results):
            top, copies, loaded_before, lost = case
            with self.subTest(
                top=top, copies=copies, loaded_before=loaded_before, lost=lost
            ):
                assert result == (ALDBStatus.LOADED, top, 6)

    @async_case
    async def test_requests(self):
        """Only the first load of a device that starts lower asks once more."""
        first, all_records = (0, 1), (0, 0)
        for top, expected in (
            (0x0FFF, [first, all_records]),
            (0x0FF7, [first, all_records, first]),
        ):
            with self.subTest(top=top):
                aldb, requests = self._connect(top)
                assert await aldb.async_load() == ALDBStatus.LOADED
                assert requests == expected
                requests.clear()
                assert await aldb.async_load(refresh=True) == ALDBStatus.LOADED
                assert requests == [first, all_records]

    @async_case
    async def test_load_right_after_a_load(self):
        """The end of the first load does not stop the second one."""
        aldb, requests = self._connect(0x0FFF)
        await aldb.async_load()
        requests.clear()
        assert await aldb.async_load() == ALDBStatus.LOADED
        assert requests == [(0, 0)]
