"""Test queued ALDB writes to battery devices and the callers that use the result."""

# pylint: disable=protected-access
import unittest
from unittest.mock import AsyncMock, patch

import pyinsteon
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.constants import ALDBStatus, ResponseStatus
from pyinsteon.device_types.dimmable_lighting_control import (
    DimmableLightingControl_LampLinc,
)
from pyinsteon.device_types.general_controller import GeneralController_MiniRemote_8
from pyinsteon.device_types.hub import Hub
from pyinsteon.managers import scene_manager
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.link_manager import async_link_devices
from pyinsteon.managers.link_manager.default_links import async_add_default_links

from tests.utils import async_case, random_address

SCENE = 25


def _load_empty(device):
    """Give the device a loaded ALDB without links and a transport that works."""
    aldb = device.aldb
    hwm = ALDBRecord(
        memory=aldb.first_mem_addr,
        controller=False,
        group=0,
        target="000000",
        data1=0,
        data2=0,
        data3=0,
        in_use=False,
        high_water_mark=True,
    )
    aldb.load_saved_records(ALDBStatus.LOADED, {hwm.mem_addr: hwm})
    aldb._write_manager.async_write = AsyncMock(return_value=ResponseStatus.SUCCESS)


def _links(device, target):
    """Return the group of each link the device has to the target."""
    return [rec.group for rec in device.aldb.find(target=target.address, in_use=True)]


class TestBatteryAldbWrite(unittest.TestCase):
    """Test the callers of async_write with a battery device that is asleep."""

    async def _async_setup(self):
        """Create a modem, a sleeping remote and a lamp."""
        self.modem = Hub(random_address(), 0x03, 51, 165)
        self.remote = GeneralController_MiniRemote_8(random_address(), 0x00, 0x1B)
        self.remote.async_ping = AsyncMock(return_value=ResponseStatus.SUCCESS)
        self.lamp = DimmableLightingControl_LampLinc(random_address(), 0x01, 0x00)
        self.devices = DeviceManager()
        self.devices.modem = self.modem
        for device in (self.remote, self.lamp):
            self.devices._devices[device.address] = device
        for device in (self.modem, self.remote, self.lamp):
            _load_empty(device)
        for target in (pyinsteon, scene_manager):
            patcher = patch.object(target, "devices", self.devices)
            patcher.start()
            self.addCleanup(patcher.stop)

    @async_case
    async def test_queued_changes_are_not_written(self):
        """The result counts all pending changes as not written."""
        await self._async_setup()
        assert await self.remote.aldb.async_write() == (0, 0)
        self.remote.aldb.add(group=1, target=self.modem.address, controller=True)
        self.remote.aldb.add(group=2, target=self.modem.address, controller=True)
        assert await self.remote.aldb.async_write() == (0, 2)
        assert len(self.remote.aldb.pending_changes) == 2
        assert await self.remote.aldb.async_write_on_wake() == (2, 0)

    @async_case
    async def test_link_devices(self):
        """The other device is written and a retry after the wake up succeeds."""
        for battery_is_controller in (True, False):
            with self.subTest(battery_is_controller=battery_is_controller):
                await self._async_setup()
                pair = [self.remote, self.modem]
                if not battery_is_controller:
                    pair.reverse()
                for _ in range(2):  # trying again does not queue the link twice
                    result = await async_link_devices(*pair, group=1)
                    assert result == ResponseStatus.FAILURE
                    assert _links(self.modem, self.remote) == [1]
                    assert len(self.remote.aldb.pending_changes) == 1

                await self.remote.aldb.async_write_on_wake()
                assert _links(self.remote, self.modem) == [1]
                result = await async_link_devices(*pair, group=1)
                assert result == ResponseStatus.SUCCESS

    @async_case
    async def test_save_and_delete_scene(self):
        """A scene is complete only after the battery device is written."""
        await self._async_setup()
        links = [
            {"address": device.address.id, "data1": 255, "data2": 28, "data3": 1}
            for device in (self.remote, self.lamp)
        ]

        async def _save():
            return await scene_manager.async_add_or_update_scene(SCENE, links, "Test")

        self.addCleanup(scene_manager._scene_names.pop, SCENE, None)
        assert await _save() == (SCENE, ResponseStatus.FAILURE)
        assert _links(self.lamp, self.modem) == [SCENE]
        assert _links(self.modem, self.remote) == [SCENE]
        await self.remote.aldb.async_write_on_wake()
        assert await _save() == (SCENE, ResponseStatus.SUCCESS)

        result = await scene_manager.async_delete_scene(SCENE, None)
        assert result == ResponseStatus.FAILURE
        assert SCENE in scene_manager._scene_names
        assert not _links(self.modem, self.remote)
        await self.remote.aldb.async_write_on_wake()
        result = await scene_manager.async_delete_scene(SCENE, None)
        assert result == ResponseStatus.SUCCESS
        assert SCENE not in scene_manager._scene_names

    @async_case
    async def test_remove_device_that_a_battery_device_links_to(self):
        """The links of the modem are removed too."""
        await self._async_setup()
        for device in (self.remote, self.modem):
            device.aldb.add(group=1, target=self.lamp.address, controller=True)
        await self.remote.aldb.async_write_on_wake()
        await self.modem.aldb.async_write()

        await self.devices.async_remove_device(self.lamp.address, remove_all_refs=True)
        assert not _links(self.modem, self.lamp)
        assert len(self.remote.aldb.pending_changes) == 1
        await self.remote.aldb.async_write_on_wake()
        assert not _links(self.remote, self.lamp)

    @async_case
    async def test_add_default_links(self):
        """The modem gets its links while those of the device are queued."""
        await self._async_setup()
        count = len(self.remote.default_links)
        assert count
        result = await async_add_default_links(self.remote)
        assert result == ResponseStatus.FAILURE
        assert len(_links(self.modem, self.remote)) == count
        assert len(self.remote.aldb.pending_changes) == count


if __name__ == "__main__":
    unittest.main()
