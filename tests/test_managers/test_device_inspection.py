"""Test inspecting a newly added device."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from pyinsteon.constants import ALDBStatus, ResponseStatus
from pyinsteon.managers.device_manager import DeviceManager

from ..utils import async_case, random_address

LOGGER = "pyinsteon.managers.device_manager"


def _device(read_config, add_default_links):
    """Return a device whose reads give these results."""
    device = MagicMock()
    device.address = random_address()
    device.aldb.status = ALDBStatus.EMPTY
    device.async_read_config = AsyncMock(return_value=read_config)
    device.async_add_default_links = AsyncMock(return_value=add_default_links)
    return device


def _devices():
    """Return a device manager with a modem."""
    devices = DeviceManager()
    devices._modem = MagicMock()  # pylint: disable=protected-access
    devices.modem.aldb.async_load = AsyncMock()
    return devices


class TestDeviceInspection(unittest.TestCase):
    """Test inspecting a newly added device."""

    @async_case
    async def test_failed_read_is_logged(self):
        """A device that can't be read is logged."""
        devices = _devices()
        device = _device(ResponseStatus.FAILURE, ResponseStatus.UNSENT)

        with self.assertLogs(LOGGER, "WARNING") as logs:
            await devices.async_inspect_device(device)

        assert len(logs.records) == 2
        assert "configuration" in logs.output[0]
        assert str(device.address) in logs.output[0]
        assert "default links" in logs.output[1]

    @async_case
    async def test_successful_read_is_not_logged(self):
        """Nothing is logged for a device that is read, or waits to wake up."""
        for result in (ResponseStatus.SUCCESS, ResponseStatus.RUN_ON_WAKE):
            with self.subTest(result=result):
                devices = _devices()
                device = _device(result, result)

                with self.assertNoLogs(LOGGER, "WARNING"):
                    await devices.async_inspect_device(device)
