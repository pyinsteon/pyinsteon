"""Test the thermostat."""

import asyncio
from datetime import datetime
import unittest
from unittest.mock import patch

from pyinsteon.constants import ResponseStatus, ThermostatMode
from pyinsteon.data_types.user_data import UserData
from pyinsteon.device_types.climate_control import ClimateControl_Thermostat
from pyinsteon.handlers.to_device.extended_set import ExtendedSetCommand
from pyinsteon.managers import thermostat_status_manager

from tests.utils import (
    async_case,
    async_protocol_manager,
    create_std_ext_msg,
    random_address,
)

# Mode and fan, cool set point, humidity, temperature (2), flags, heat set point
SETTINGS = bytes([0x11, 0x1B, 0x1E, 0x00, 0xE0, 0x88, 0x0E])


def _with_crc(data):
    """Return the 12 bytes of user data followed by their CRC."""
    user_data = UserData(bytes(data) + bytes(2))
    user_data.set_crc(0x2E, 0x02)
    return bytes(user_data)


STATUS = _with_crc([1, 3, 10, 20, 30, *SETTINGS])


class TestThermostat(unittest.TestCase):
    """Test the thermostat."""

    async def _async_set_day_time(self, now, status):
        """Set the time and return the result and the user data that was sent."""
        address = random_address()
        sent = []
        async with async_protocol_manager() as protocol:
            device = ClimateControl_Thermostat(address, 0x05, 0x0B)
            with (
                patch.object(thermostat_status_manager, "datetime") as mock_datetime,
                patch.object(thermostat_status_manager, "TIMEOUT", 0.2),
            ):
                mock_datetime.now.return_value = now
                task = asyncio.create_task(device.async_set_day_time())
                while not task.done():
                    try:
                        msg = await asyncio.wait_for(protocol.write_queue.get(), 0.3)
                    except asyncio.TimeoutError:
                        continue
                    assert bytes(msg)[6:8] == b"\x2e\x02"
                    sent.append(bytes(msg)[8:22])
                    # The modem answers first, then the device
                    await asyncio.sleep(0.1)
                    for flags, user_data in ((0x2F, None), (0x1F, status)):
                        if user_data or flags == 0x2F:
                            await protocol.read_queue.put(
                                create_std_ext_msg(
                                    address, flags, 0x2E, 2, user_data, "000001"
                                )
                            )
                        if sent[-1][0] == 2:
                            break
        return await task, sent

    @async_case
    async def test_set_day_time_on_every_day(self):
        """The day is sent as 0 for Sunday to 6 for Saturday."""
        for day in range(7):
            with self.subTest(day=day):
                # 1 March 2026 is a Sunday
                now = datetime(2026, 3, 1 + day, 14, 25, 36)
                result, sent = await self._async_set_day_time(now, STATUS)
                assert result == ResponseStatus.SUCCESS
                # The mode and the set points stay as they are
                assert sent == [
                    _with_crc(bytes(12)),
                    _with_crc([2, day, 14, 25, 36, *SETTINGS]),
                ]

    @async_case
    async def test_day_time_is_not_set_without_a_good_status(self):
        """A missing or garbled status must not end up in the thermostat."""
        garbled = bytearray(STATUS)
        garbled[6] ^= 0x40
        for status, tries in ((bytes(garbled), 1), (None, 3)):
            with self.subTest(status=status):
                result, sent = await self._async_set_day_time(datetime.now(), status)
                assert result != ResponseStatus.SUCCESS
                assert sent == [_with_crc(bytes(12))] * tries

    @async_case
    async def test_a_new_mode_is_not_overwritten(self):
        """A change made while the status is read is sent after the time."""
        address = random_address()
        sent = []
        async with async_protocol_manager() as protocol:
            device = ClimateControl_Thermostat(address, 0x05, 0x0B)
            tasks = [asyncio.create_task(device.async_set_day_time())]
            for user_data in (STATUS, None, None):
                msg = await asyncio.wait_for(protocol.write_queue.get(), 2)
                cmd1, cmd2 = bytes(msg)[6:8]
                sent.append((cmd1, bytes(msg)[8] if cmd1 == 0x2E else cmd2))
                if user_data:
                    tasks.append(
                        asyncio.create_task(device.async_set_mode(ThermostatMode.COOL))
                    )
                await asyncio.sleep(0.1)
                for flags, data in ((0x2F, None), (0x1F, user_data)):
                    if data or flags == 0x2F:
                        await protocol.read_queue.put(
                            create_std_ext_msg(
                                address, flags, cmd1, cmd2, data, "000001"
                            )
                        )
            assert await asyncio.gather(*tasks) == [ResponseStatus.SUCCESS] * 2
        # Read the status, set the time, set the mode
        assert sent == [(0x2E, 0), (0x2E, 2), (0x6B, 5)]

    def test_get_action_is_refused(self):
        """An extended set command must not be sent as a request for data."""
        for action in (0, 1):
            with self.assertRaises(ValueError):
                ExtendedSetCommand(random_address(), data1=1, data2=action)


if __name__ == "__main__":
    unittest.main()
