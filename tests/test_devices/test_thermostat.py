"""Test the thermostat."""

import asyncio
from datetime import datetime
import unittest
from unittest.mock import patch

from pyinsteon.constants import ResponseStatus
from pyinsteon.device_types import climate_control
from pyinsteon.device_types.climate_control import ClimateControl_Thermostat
from pyinsteon.handlers.to_device.extended_set import ExtendedSetCommand

from tests.utils import (
    async_case,
    async_protocol_manager,
    create_std_ext_msg,
    random_address,
)


class TestThermostat(unittest.TestCase):
    """Test the thermostat."""

    @async_case
    async def test_set_day_time_on_every_day(self):
        """The day is sent as 0 for Sunday to 6 for Saturday."""
        async with async_protocol_manager() as protocol:
            address = random_address()
            device = ClimateControl_Thermostat(address, 0x05, 0x0B)
            ack = create_std_ext_msg(address, 0x2F, 0x2E, 0x02, target="000001")
            for day in range(7):
                with self.subTest(day=day):
                    # 1 March 2026 is a Sunday
                    now = datetime(2026, 3, 1 + day, 14, 25, 36)
                    with patch.object(climate_control, "datetime") as mock_datetime:
                        mock_datetime.now.return_value = now
                        task = asyncio.create_task(device.async_set_day_time())
                        sent = await asyncio.wait_for(protocol.write_queue.get(), 1)
                    # The modem answers first, then the device
                    await asyncio.sleep(0.1)
                    await protocol.read_queue.put(ack)
                    assert await task == ResponseStatus.SUCCESS
                    assert bytes(sent)[6:13] == bytes([0x2E, 2, 2, day, 14, 25, 36])

    def test_get_action_is_refused(self):
        """An extended set command must not be sent as a request for data."""
        for action in (0, 1):
            with self.assertRaises(ValueError):
                ExtendedSetCommand(random_address(), data1=1, data2=action)


if __name__ == "__main__":
    unittest.main()
