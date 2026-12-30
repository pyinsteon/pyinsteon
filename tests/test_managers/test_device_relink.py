"""Test linking a device the device manager already knows."""

import unittest
from unittest.mock import AsyncMock

from pyinsteon.address import Address
from pyinsteon.constants import AllLinkMode, DeviceAction
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.utils import create_device

from ..utils import async_case

DEVICE_ID = DeviceId(Address("1a2b3c"), 0x01, 0x20, 0x45)


def _devices():
    """Return a device manager that knows one device."""
    devices = DeviceManager()
    devices[DEVICE_ID.address] = create_device(DEVICE_ID)
    devices.async_inspect_device = AsyncMock()
    return devices


class TestDeviceRelink(unittest.TestCase):
    """Test linking a device the device manager already knows."""

    @async_case
    async def test_relinked_device_is_inspected(self):
        """A known device that is linked again is read again."""
        for link_mode in (AllLinkMode.CONTROLLER, AllLinkMode.RESPONDER):
            with self.subTest(link_mode=link_mode):
                devices = _devices()

                # pylint: disable=protected-access
                await devices._async_device_identified(DEVICE_ID, link_mode)

                devices.async_inspect_device.assert_awaited_once_with(
                    devices[DEVICE_ID.address]
                )

    @async_case
    async def test_identified_device_is_not_inspected(self):
        """A known device that is only identified is not read again."""
        for link_mode in (None, DeviceAction.ADDED):
            with self.subTest(link_mode=link_mode):
                devices = _devices()

                # pylint: disable=protected-access
                await devices._async_device_identified(DEVICE_ID, link_mode)

                devices.async_inspect_device.assert_not_awaited()

    @async_case
    async def test_relinked_device_waits_while_adding_several(self):
        """While adding several devices, a relinked one is read at the end."""
        devices = _devices()
        devices.delay_inspection = True

        # pylint: disable=protected-access
        await devices._async_device_identified(DEVICE_ID, AllLinkMode.CONTROLLER)
        await devices._async_device_identified(DEVICE_ID, AllLinkMode.CONTROLLER)

        devices.async_inspect_device.assert_not_awaited()
        assert devices._to_be_inspected == [devices[DEVICE_ID.address]]
