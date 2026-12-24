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
    async def test_polls_both_sensor_and_relay_when_sensor_changed(self):
        """Poll both SENSOR_GROUP (2) and RELAY_GROUP (1) even if sensor changed."""
        device = SensorsActuators_IOLink(random_address(), 0x07, 0x00)
        device.groups[RELAY_GROUP].set_value(0)
        device.groups[SENSOR_GROUP].set_value(0)
        orig_sensor = device.groups[SENSOR_GROUP].value

        polled_groups = []

        async def fake_status(group=None):
            polled_groups.append(group)
            if group == SENSOR_GROUP:
                device.groups[SENSOR_GROUP].set_value(1)
            elif group == RELAY_GROUP:
                device.groups[RELAY_GROUP].set_value(255)

        device.async_status = fake_status
        await device._async_on_off_received(255)

        assert polled_groups == [SENSOR_GROUP, RELAY_GROUP]
        assert device.groups[SENSOR_GROUP].value != orig_sensor
        assert device.groups[RELAY_GROUP].value == 255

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
