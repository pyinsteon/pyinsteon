"""Tests for SensorsActuators_IOLink status polling on broadcast."""

import unittest

from pyinsteon.device_types.sensors_actuators import (
    RELAY_GROUP,
    SENSOR_GROUP,
    SensorsActuators_IOLink,
)

from tests.utils import async_case, random_address


class TestIOLincBroadcastStatus(unittest.TestCase):
    """Test I/O Linc group selection in _async_on_off_received."""

    @async_case
    async def test_polls_sensor_group_first_and_stops_when_sensor_changed(self):
        """Poll SENSOR_GROUP (group=2) first and skip relay poll if sensor changed."""
        device = SensorsActuators_IOLink(random_address(), 0x07, 0x00)
        device.groups[RELAY_GROUP].set_value(0)
        device.groups[SENSOR_GROUP].set_value(0)

        polled_groups = []

        async def fake_status(group=None):
            polled_groups.append(group)
            if group == SENSOR_GROUP:
                device.groups[SENSOR_GROUP].set_value(1)

        device.async_status = fake_status
        await device._async_on_off_received(255)

        assert polled_groups == [SENSOR_GROUP]

    @async_case
    async def test_polls_relay_group_second_when_sensor_unchanged(self):
        """Poll RELAY_GROUP (group=1) second when sensor state did not change."""
        device = SensorsActuators_IOLink(random_address(), 0x07, 0x00)
        device.groups[RELAY_GROUP].set_value(0)
        device.groups[SENSOR_GROUP].set_value(1)

        polled_groups = []

        async def fake_status(group=None):
            polled_groups.append(group)
            if group == RELAY_GROUP:
                device.groups[RELAY_GROUP].set_value(255)

        device.async_status = fake_status
        await device._async_on_off_received(255)

        assert polled_groups == [SENSOR_GROUP, RELAY_GROUP]


if __name__ == "__main__":
    unittest.main()
