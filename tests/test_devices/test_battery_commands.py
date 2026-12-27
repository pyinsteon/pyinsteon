"""Test the commands that wait until a battery device wakes up."""

# pylint: disable=protected-access
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.constants import ALDBStatus, ResponseStatus
from pyinsteon.device_types import battery_base
from pyinsteon.device_types.general_controller import GeneralController_MiniRemote_8

from tests.utils import async_case, random_address

TARGET = "1a2b3c"
SUCCESS = ResponseStatus.SUCCESS
FAILURE = ResponseStatus.FAILURE


def _create_remote(write_results):
    """Return a sleeping remote and a mock that gives a result for each write."""
    remote = GeneralController_MiniRemote_8(random_address(), 0x00, 0x1B)
    remote.async_ping = AsyncMock(return_value=FAILURE)
    remote.async_keep_awake = AsyncMock(return_value=SUCCESS)
    hwm = ALDBRecord(
        memory=remote.aldb.first_mem_addr,
        controller=False,
        group=0,
        target="000000",
        data1=0,
        data2=0,
        data3=0,
        in_use=False,
        high_water_mark=True,
    )
    remote.aldb.load_saved_records(ALDBStatus.LOADED, {hwm.mem_addr: hwm})
    write = AsyncMock(side_effect=write_results)
    remote.aldb._write_manager.async_write = write
    return remote, write


async def _wake_until_done(remote):
    """Wake the device until no command is left and return how often it took."""
    wakes = 0
    while not remote._commands_queue.empty():
        wakes += 1
        remote._device_awake()
        await remote._last_run
        await asyncio.sleep(0)
    return wakes


class TestBatteryCommands(unittest.TestCase):
    """Test which commands are repeated when a battery device wakes up."""

    def setUp(self):
        """Do not wait long for more commands."""
        patcher = patch.object(battery_base, "TIMEOUT", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    @async_case
    async def test_successful_write_is_not_repeated(self):
        """One wake up is enough and the pings stop."""
        remote, write = _create_remote([SUCCESS])
        remote.aldb.add(group=1, target=TARGET, controller=True)
        await remote.aldb.async_write()
        assert await _wake_until_done(remote) == 1
        assert write.await_count == 1
        assert not remote.aldb.pending_changes
        assert remote._ping_task is None

    @async_case
    async def test_write_with_links_left_is_repeated(self):
        """Only the link that failed is written again."""
        remote, write = _create_remote([SUCCESS, FAILURE, SUCCESS])
        remote.aldb.add(group=1, target=TARGET, controller=True)
        remote.aldb.add(group=2, target=TARGET, controller=True)
        await remote.aldb.async_write()
        assert await _wake_until_done(remote) == 2
        assert write.await_count == 3
        assert not remote.aldb.pending_changes
        assert len(list(remote.aldb.find(target=TARGET, in_use=True))) == 2

    @async_case
    async def test_failed_write_is_repeated_three_times(self):
        """A write that never works ends after three retries."""
        remote, write = _create_remote([FAILURE] * 9)
        remote.aldb.add(group=1, target=TARGET, controller=True)
        await remote.aldb.async_write()
        assert await _wake_until_done(remote) == 4
        assert write.await_count == 4
        assert len(remote.aldb.pending_changes) == 1

    @async_case
    async def test_commands_that_return_a_status(self):
        """Commands other than a write are repeated only when they fail."""
        for result, wakes in (
            (SUCCESS, 1),
            (ALDBStatus.LOADED, 1),
            (FAILURE, 4),
            (ALDBStatus.PARTIAL, 4),
            (ResponseStatus.UNSENT, 4),
        ):
            with self.subTest(result=repr(result)):
                remote, _ = _create_remote([])
                command = AsyncMock(return_value=result)
                remote._run_on_wake(command)
                assert await _wake_until_done(remote) == wakes
                assert command.await_count == wakes
