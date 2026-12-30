"""Test the device manager."""

import unittest

from pyinsteon.address import Address
from pyinsteon.managers.device_id_manager import DeviceId
from pyinsteon.managers.device_manager import DeviceManager
from pyinsteon.managers.utils import create_device, create_x10_device
from pyinsteon.x10_address import X10Address

from ..utils import async_case


class TestDeviceManager(unittest.TestCase):
    """Test the device manager."""

    @async_case
    async def test_pop_insteon_device(self):
        """Test removing an Insteon device by address."""
        devices = DeviceManager()
        device = create_device(DeviceId(Address("1a2b3c"), 0x01, 0x20, 0x00))
        devices[device.address] = device

        devices.pop("1a2b3c")

        assert devices[Address("1a2b3c")] is None
        assert len(devices) == 0

    @async_case
    async def test_pop_x10_device(self):
        """Test removing an X10 device by address."""
        devices = DeviceManager()
        device = create_x10_device("c", 1, "on_off")
        devices[device.address] = device

        devices.pop("X10.C.01")

        assert devices[X10Address("X10.C.01")] is None
        assert len(devices) == 0
