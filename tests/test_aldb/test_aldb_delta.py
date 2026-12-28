"""Test noticing that the links of a device changed since they were loaded."""

# pylint: disable=protected-access
import asyncio
from unittest import TestCase
from unittest.mock import Mock, patch

import async_timeout

from pyinsteon import pub
from pyinsteon.aldb.aldb import ALDB
from pyinsteon.aldb.aldb_battery import ALDBBattery
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.config import DATABASE_DELTA
from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.device_types.dimmable_lighting_control import (
    DimmableLightingControl_FanLinc,
)
from pyinsteon.device_types.hub import Hub
from pyinsteon.handlers.to_device.get_aldb_delta import GetALDBDeltaCommand
from pyinsteon.handlers.to_device.get_operating_flags import GetOperatingFlagsCommand
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.link_manager import async_unlink_devices
from pyinsteon.managers.scene_manager import async_remove_device_from_scene
from pyinsteon.managers.utils import create_device

from tests.test_aldb.test_aldb_overlap import FakeMemory
from tests.utils import async_case, cmd_kwargs, random_address

OLD, NEW_1, NEW_2, BY_HAND = "010101", "a1a1a1", "b2b2b2", "c3c3c3"


class FakeDevice(FakeMemory):
    """A device that counts the changes of its links."""

    def __init__(self, links=1, delta=3, step=1, aldb=None):
        """Start with a list from a saved file, its counter is not known."""
        super().__init__(ALDB(random_address()) if aldb is None else aldb, links)
        self.delta = delta
        self.step = step
        self.asked = 0
        self.reads_list = True
        self.aldb._delta_command.async_send = self._async_delta

    async def _async_delta(self):
        self.asked += 1
        await asyncio.sleep(0.001)
        return self.delta if self.answers else None

    async def _write(self, record, force=False):
        result = await super()._write(record, force)
        if self.answers:
            self.count(self.step)
        return result

    async def async_read(self, mem_addr=0, num_recs=0, **kwargs):
        """Yield the records in the memory."""
        async for rec in super().async_read(mem_addr, num_recs, **kwargs):
            if self.reads_list:
                yield rec

    def count(self, changes):
        """Count changes like a device, in one byte."""
        if self.delta is not None:
            self.delta = (self.delta + changes) & 0xFF

    def link_by_hand(self, target=BY_HAND, addr=None):
        """Make a link with the Set button."""
        addr = addr or self.top - 8 * len(self.records)
        self.records[addr] = ALDBRecord(addr, True, 9, target, 0, 0, 0)
        self.count(1)

    async def load(self):
        """Load the list in this session."""
        assert await self.aldb.async_load(refresh=True) == ALDBStatus.LOADED
        self.asked = self.reads = 0

    async def until_reading(self):
        """Wait until the list is being read."""
        for _ in range(100):
            if self.reads:
                return
            await asyncio.sleep(0.001)
        raise AssertionError("The list is not read")

    async def add(self, target):
        """Add and write one link."""
        self.aldb.add(group=1, target=target)
        return await self.aldb.async_write()


class TestChangedDevice(TestCase):
    """Test writes to a device that got a link by hand."""

    @async_case
    async def test_link_by_hand_after_the_load(self):
        """The new link does not take the slot of the link made by hand."""
        for loaded in (False, True):
            with self.subTest(loaded=loaded):
                device = FakeDevice()
                if loaded:
                    await device.load()
                device.link_by_hand()
                assert await device.add(NEW_1) == (1, 0)
                assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_link_by_hand_between_two_writes(self):
        """The second write notices a link that was made after the first."""
        device = FakeDevice()
        assert await device.add(NEW_1) == (1, 0)
        device.link_by_hand()
        assert await device.add(NEW_2) == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1, NEW_2}

    @async_case
    async def test_link_by_hand_during_a_write(self):
        """The next write notices it."""
        device = FakeDevice(links=3)
        await device.load()
        device.aldb.modify(device.top, data1=1)
        write = asyncio.create_task(device.aldb.async_write())
        await asyncio.sleep(0.005)
        assert device.sent
        device.link_by_hand()
        assert await write == (1, 0)
        assert await device.add(NEW_1) == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_link_by_hand_during_a_load(self):
        """The next write notices it."""
        device = FakeDevice()
        original = device.async_read

        async def async_read(*args, **kwargs):
            async for rec in original(*args, **kwargs):
                yield rec
            if BY_HAND not in device.targets:
                device.link_by_hand()

        with patch.object(device, "async_read", async_read):
            await device.load()
        assert await device.add(NEW_1) == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_power_loss(self):
        """A counter that starts again at 0 is not trusted."""
        device = FakeDevice(delta=0)
        await device.load()
        device.link_by_hand()
        device.delta = 0
        assert await device.add(NEW_1) == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_counter_wraps(self):
        """The counter goes from 255 to 0."""
        device = FakeDevice(delta=0xFF)
        await device.load()
        device.aldb.add(group=1, target=NEW_1)
        assert await device.add(NEW_2) == (2, 0)
        device.aldb.modify(device.top, data1=1)
        assert await device.aldb.async_write() == (1, 0)
        assert device.reads == 0
        device.link_by_hand()
        assert await device.add("d4d4d4") == (1, 0)
        assert device.targets == {OLD, NEW_1, NEW_2, BY_HAND, "d4d4d4"}

    @async_case
    async def test_device_counts_differently(self):
        """A step that does not fit can hide a change, so the list is read again."""
        device = FakeDevice(step=2)
        await device.load()
        assert await device.add(NEW_1) == (1, 0)
        device.link_by_hand()
        assert await device.add(NEW_2) == (1, 0)
        assert device.targets == {OLD, NEW_1, NEW_2, BY_HAND}

    @async_case
    async def test_removal_of_a_link_that_is_gone(self):
        """The link that has its slot now is not erased and the caller is told."""
        device = FakeDevice(links=2)
        await device.load()
        addr = device.top - 8
        device.aldb.remove(addr)
        device.link_by_hand(addr=addr)
        device.aldb.add(group=1, target=NEW_1)
        with self.assertLogs("pyinsteon.aldb.aldb_base", "WARNING"):
            assert await device.aldb.async_write() == (1, 1)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_failed_change_is_tried_again(self):
        """The reload before a second try does not drop the change."""
        device = FakeDevice()
        await device.load()
        device.answers = False
        assert await device.add(NEW_1) == (0, 1)
        device.answers = True
        device.link_by_hand()
        assert await device.aldb.async_write() == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_lost_answer(self):
        """A change that the device already has counts as written."""
        for change in ({"in_use": False}, {"data1": 5}):
            with self.subTest(change=change):
                device = FakeDevice(links=2)
                await device.load()
                addr = device.top - 8
                write = device.aldb._write_manager.async_write

                async def no_answer(record, force=False, write=write):
                    await write(record, force)
                    return ResponseStatus.DEVICE_UNRESPONSIVE

                device.aldb.modify(addr, **change)
                with patch.object(device.aldb._write_manager, "async_write", no_answer):
                    assert await device.aldb.async_write() == (0, 1)
                device.sent.clear()
                with self.assertNoLogs("pyinsteon.aldb", "WARNING"):
                    assert await device.aldb.async_write() == (1, 0)
                assert not device.sent
                assert not device.aldb.pending_changes

    @async_case
    async def test_lost_answer_of_a_device_that_erases(self):
        """A removal counts as written if the device also erased the data."""
        device = FakeDevice(links=2)
        await device.load()
        addr = device.top - 8
        device.aldb.remove(addr)
        device.records[addr] = ALDBRecord(
            addr, False, 0, "000000", 0, 0, 0, in_use=False
        )
        device.count(1)
        with self.assertNoLogs("pyinsteon.aldb", "WARNING"):
            assert await device.aldb.async_write() == (1, 0)
        assert not device.records[addr].is_in_use
        assert not device.aldb.pending_changes

    @async_case
    async def test_changes_cleared_or_replaced_during_the_reload(self):
        """Only changes that had to be dropped count as failed."""
        for reads_list, replaced in (
            (True, False),
            (True, True),
            (False, False),
        ):
            with self.subTest(reads_list=reads_list, replaced=replaced):
                device = FakeDevice(links=2)
                await device.load()
                first = asyncio.create_task(device.add(NEW_1))
                await asyncio.sleep(0)
                device.aldb.modify(device.top, data1=1)
                second = asyncio.create_task(device.aldb.async_write())
                assert await first == (1, 0)
                device.link_by_hand()
                device.reads_list = reads_list
                await device.until_reading()
                if replaced:
                    device.aldb._dirty_records[device.top] = ALDBRecord(
                        device.top, True, 1, OLD, 7, 0, 0
                    )
                else:
                    device.aldb.clear_pending()
                assert await second == (0, 0)
                device.reads_list = True
                expected = (len(device.aldb.pending_changes), 0)
                assert await device.aldb.async_write() == expected
                assert device.records[device.top].data1 == (7 if replaced else 0)
                assert device.targets == {OLD, NEW_1, BY_HAND}

    @async_case
    async def test_cancelled_reload(self):
        """The list and the change are kept, and the next write works."""
        device = FakeDevice(links=3)
        await device.load()
        device.link_by_hand()
        before = dict(device.aldb.items())
        write = asyncio.create_task(device.add(NEW_1))
        await device.until_reading()
        write.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await write
        assert device.aldb.status == ALDBStatus.LOADED
        assert dict(device.aldb.items()) == before
        assert not device.sent
        assert await device.aldb.async_write() == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_plain_load_does_not_confirm_old_records(self):
        """A load without refresh can keep records of an earlier load."""
        device = FakeDevice()
        await device.load()
        device.link_by_hand()
        device.reads_list = False
        await device.aldb.async_load()
        device.reads_list = True
        await device.aldb.async_load()
        device.asked = device.reads = 0
        assert await device.add(NEW_1) == (1, 0)
        assert device.reads
        assert device.targets == {OLD, BY_HAND, NEW_1}


class TestUseDuringReload(TestCase):
    """Test others that use the list while the first write of a session reloads it."""

    async def _start_write(self, device):
        """Start a write that reloads the list."""
        write = asyncio.create_task(device.add(NEW_1))
        await device.until_reading()
        return write

    def _manager(self, controller=True):
        """Return a manager and one of its devices, linked with the modem."""
        manager = DeviceManager()
        with patch("pyinsteon.aldb.modem_aldb.ImReadManager"):
            manager.modem = Hub(OLD, 0x03, 0x33, 0xA5)
        manager.modem.aldb.read_write_mode = ReadWriteMode.EEPROM
        FakeMemory(manager.modem.aldb)
        insteon_device = create_device(DeviceId(random_address(), 0x01, 0x20, 0x41))
        manager[insteon_device.address] = insteon_device
        device = FakeDevice(links=3, aldb=insteon_device.aldb)
        for addr, rec in device.records.items():
            device.records[addr] = ALDBRecord(addr, controller, rec.group, OLD, 0, 0, 0)
            device.aldb._records[addr] = device.records[addr]
        return manager, insteon_device, device

    @async_case
    async def test_list_stays_complete(self):
        """The old list is used, saved and shown until the new one is complete."""
        device = FakeDevice(links=3)
        device.link_by_hand()
        before = dict(device.aldb.items())
        write = await self._start_write(device)
        async with async_timeout.timeout(5):
            while not device.sent:
                assert device.aldb.status == ALDBStatus.LOADED
                assert dict(device.aldb.items()) == before
                await asyncio.sleep(0)
        assert await write == (1, 0)
        assert BY_HAND in {rec.target.id for _, rec in device.aldb.items()}

    @async_case
    async def test_unlink(self):
        """The links are removed, not just reported as removed."""
        device = FakeDevice(links=3)
        write = await self._start_write(device)
        result = await async_unlink_devices(
            Mock(address=device.aldb.address, aldb=device.aldb), OLD
        )
        assert result == ResponseStatus.SUCCESS
        assert await write == (1, 0)
        assert device.targets == {NEW_1}

    @async_case
    async def test_remove_device(self):
        """The device loses its links to the modem."""
        manager, insteon_device, device = self._manager()
        write = await self._start_write(device)
        await manager.async_remove_device(insteon_device.address)
        assert await write == (1, 0)
        assert device.targets == {NEW_1}

    @async_case
    async def test_change_scene(self):
        """The device leaves the scene and keeps its other links."""
        manager, insteon_device, device = self._manager(controller=False)
        write = await self._start_write(device)
        with patch("pyinsteon.managers.scene_manager.devices", manager):
            await async_remove_device_from_scene(insteon_device.address, 2)
        assert await write == (1, 0)
        groups = [
            rec.group
            for rec in device.records.values()
            if rec.is_in_use and rec.target.id == OLD
        ]
        assert groups == [1, 3]

    @async_case
    async def test_edit_of_a_changed_slot(self):
        """An edit of a link that the reload finds replaced is not written."""
        device = FakeDevice(links=2)
        addr = device.top - 8
        device.link_by_hand(addr=addr)
        write = await self._start_write(device)
        device.aldb.modify(addr, data1=5)
        second = asyncio.create_task(device.aldb.async_write())
        assert await write == (1, 0)
        assert await second == (0, 1)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_links_are_announced(self):
        """Listeners hear about new and removed links when the list is replaced."""
        device = FakeDevice(links=2)
        device.link_by_hand(addr=device.top - 8)
        heard = []

        def listener(record, sender, deleted):
            heard.append((record.target.id, record.group, deleted))

        device.aldb.subscribe_record_changed(listener)
        await device.add(NEW_1)
        assert (OLD, 2, True) in heard
        assert (BY_HAND, 9, False) in heard


class TestFailedReload(TestCase):
    """Test a device that reports its counter but not its list."""

    @async_case
    async def test_changed_device_is_not_written(self):
        """The changes stay pending, count as failed and can be tried again."""
        device = FakeDevice()
        await device.load()
        device.link_by_hand()
        device.reads_list = False
        with self.assertLogs("pyinsteon.aldb.aldb", "WARNING") as logs:
            assert await device.add(NEW_1) == (0, 1)
        assert str(device.aldb.address) in logs.output[0]
        assert "Load the links" in logs.output[0]
        assert not device.sent
        assert len(device.aldb.pending_changes) == 1

        device.reads_list = True
        assert await device.aldb.async_write() == (1, 0)
        assert device.targets == {OLD, BY_HAND, NEW_1}

    @async_case
    async def test_unknown_counter(self):
        """The write goes on as without a counter, but does not confirm the list."""
        for delta, loaded in ((3, False), (0, False), (0, True)):
            with self.subTest(delta=delta, loaded=loaded):
                device = FakeDevice(delta=delta)
                if loaded:
                    await device.load()
                device.reads_list = False
                assert await device.add(NEW_1) == (1, 0)
                assert device.targets == {OLD, NEW_1}
                device.reads_list = True
                device.reads = 0
                assert await device.add(NEW_2) == (1, 0)
                assert device.reads


class TestTraffic(TestCase):
    """Test that nothing is asked or read without need."""

    @async_case
    async def test_unchanged_device_is_not_read_again(self):
        """A list from this session and our own writes need no reload."""
        device = FakeDevice()
        await device.load()
        assert await device.add(NEW_1) == (1, 0)
        assert await device.add(NEW_2) == (1, 0)
        assert device.reads == 0
        assert device.asked == 4

    @async_case
    async def test_saved_list_is_read_once(self):
        """Only the first write of the session reads the list."""
        device = FakeDevice()
        assert await device.add(NEW_1) == (1, 0)
        reads = device.reads
        assert reads
        assert await device.add(NEW_2) == (1, 0)
        assert device.reads == reads

    @async_case
    async def test_nothing_to_write(self):
        """A write without changes asks nothing."""
        device = FakeDevice()
        assert await device.aldb.async_write() == (0, 0)
        assert device.asked == 0

    @async_case
    async def test_no_answer(self):
        """A silent device is asked once and then written as before."""
        device = FakeDevice()
        device.answers = False
        assert await device.add(NEW_1) == (0, 1)
        assert device.asked == 1
        assert len(device.sent) == 1
        assert device.reads == 0

    @async_case
    async def test_device_goes_silent(self):
        """A device that stops answering during the write is not asked again."""
        device = FakeDevice(links=2)
        await device.load()
        device.aldb.modify(device.top, data1=1)
        device.aldb.modify(device.top - 8, data1=1)
        write = asyncio.create_task(device.aldb.async_write())
        await asyncio.sleep(0.015)
        device.answers = False
        assert await write == (1, 1)
        assert device.asked == 1

    @async_case
    async def test_device_without_a_counter(self):
        """A number that never moves costs two requests and no reload."""
        for delta in (5, 0):
            with self.subTest(delta=delta):
                device = FakeDevice(delta=delta, step=0)
                await device.load()
                assert await device.add(NEW_1) == (1, 0)
                device.asked = device.reads = 0
                assert await device.add(NEW_2) == (1, 0)
                assert device.asked == 2
                assert device.reads == 0
                # It counts after all, so the change is still noticed
                device.link_by_hand()
                assert await device.add("d4d4d4") == (1, 0)
                assert device.targets == {OLD, NEW_1, NEW_2, BY_HAND, "d4d4d4"}

    @async_case
    async def test_plain_load_keeps_the_counter(self):
        """A load without refresh is no reason to read the list again."""
        device = FakeDevice()
        await device.load()
        await device.aldb.async_load()
        device.reads = 0
        assert await device.add(NEW_1) == (1, 0)
        assert device.reads == 0

    @async_case
    async def test_removal(self):
        """Without its last link the device may not know the modem anymore."""
        device = FakeDevice(links=2)
        await device.load()
        device.aldb.remove(device.top - 8)
        assert await device.aldb.async_write() == (1, 0)
        assert device.asked == 2
        device.aldb.remove(device.top)
        assert await device.aldb.async_write() == (1, 0)
        assert device.asked == 3
        assert device.reads == 0

    @async_case
    async def test_force(self):
        """A forced write does not look at the device first."""
        device = FakeDevice()
        device.aldb.add(group=1, target=NEW_1)
        assert await device.aldb.async_write(force=True) == (1, 0)
        assert device.asked == device.reads == 0

    @async_case
    async def test_device_read_with_peeks(self):
        """A list that is read byte by byte is too slow to read before a write."""
        device = FakeDevice()
        device.aldb.read_write_mode = ReadWriteMode.PEEK_POKE
        assert await device.add(NEW_1) == (1, 0)
        assert device.asked == device.reads == 0

    @async_case
    async def test_battery_device(self):
        """A battery device is not asked."""
        aldb = ALDBBattery(random_address(), run_command=None)
        device = FakeDevice(aldb=aldb)
        await aldb.async_load_on_wake(refresh=True)
        aldb.add(group=1, target=NEW_1)
        assert await aldb.async_write_on_wake() == (1, 0)
        assert device.asked == 0

    @async_case
    async def test_overlapping_calls(self):
        """A reload inside a write does not wait for a load that waits for it."""
        device = FakeDevice()
        device.link_by_hand()
        device.aldb.add(group=1, target=NEW_1)
        first = asyncio.create_task(device.aldb.async_write())
        await asyncio.sleep(0)
        load = asyncio.create_task(device.aldb.async_load(refresh=True))
        device.aldb.add(group=1, target=NEW_2)
        second = asyncio.create_task(device.aldb.async_write())
        results = await asyncio.wait_for(asyncio.gather(first, load, second), 5)
        assert results == [(1, 0), ALDBStatus.LOADED, (1, 0)]
        assert device.targets == {OLD, BY_HAND, NEW_1, NEW_2}


class TestDeltaCommand(TestCase):
    """Test the request itself."""

    def _answer(self, address, answers, echoes=1):
        """Answer requests for flags like a device, all requests are recorded."""
        sent = []

        async def answer(flags_requested):
            topic = f"{address.id}.get_operating_flags"
            for _ in range(echoes):
                pub.sendMessage(
                    f"ack.{topic}.direct", **cmd_kwargs(0x1F, flags_requested, None)
                )
            await asyncio.sleep(0.02)
            cmd2 = answers[flags_requested]
            kind = "direct_ack" if cmd2 < 0xFB else "direct_nak"
            pub.sendMessage(f"{topic}.{kind}", **cmd_kwargs(0x1F, cmd2, None, "000001"))

        def listener(address, flags_requested, extended, topic=pub.AUTO_TOPIC):
            sent.append(flags_requested)
            asyncio.ensure_future(answer(flags_requested))

        pub.subscribe(listener, "send.get_operating_flags.direct")
        self.addCleanup(pub.unsubscribe, listener, "send.get_operating_flags.direct")
        return sent

    @async_case
    async def test_answer(self):
        """The counter is returned, but not on a NAK."""
        address = random_address()
        for cmd2, expected in ((7, 7), (0, 0), (0xFF, None)):
            with self.subTest(cmd2=cmd2):
                sent = self._answer(address, {1: cmd2})
                assert await GetALDBDeltaCommand(address).async_send() == expected
                assert sent == [1]
                self.doCleanups()

    @async_case
    async def test_repeated_echo(self):
        """An echo that comes twice does not return the answer from before."""
        address = random_address()
        command = GetALDBDeltaCommand(address)
        self._answer(address, {1: 5})
        assert await command.async_send() == 5
        self.doCleanups()
        self._answer(address, {1: 9}, echoes=2)
        assert await command.async_send() != 5

    @async_case
    async def test_stored_flags_do_not_change(self):
        """The answer is not stored as an operating flag of the device."""
        address = random_address()
        device = DimmableLightingControl_FanLinc(address, 0x01, 0x2E)
        flags = {name: flag.value for name, flag in device.operating_flags.items()}
        assert DATABASE_DELTA in flags
        self._answer(address, {1: 0x55})
        assert await device.aldb._async_read_delta() == 0x55
        assert flags == {
            name: flag.value for name, flag in device.operating_flags.items()
        }

    @async_case
    async def test_flags_are_read_at_the_same_time(self):
        """Neither request takes the answer to the other one."""
        address = random_address()
        received = []

        def listener(group, flags):
            received.append((group, flags))

        command = GetOperatingFlagsCommand(address)
        command.subscribe(listener)
        self._answer(address, {0: 0x0A, 1: 0x55})
        delta, result = await asyncio.gather(
            GetALDBDeltaCommand(address).async_send(), command.async_send(0)
        )
        assert delta == 0x55
        assert result == ResponseStatus.SUCCESS
        assert received == [(0, 0x0A)]
