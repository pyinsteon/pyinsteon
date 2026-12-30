"""Test the flags of older SwitchLinc Dimmer (2476D) firmware."""

import unittest

from pyinsteon.address import Address
from pyinsteon.config import KEY_BEEP_ON, LED_DIMMING, LED_OFF
from pyinsteon.device_types.dimmable_lighting_control import (
    DimmableLightingControl_SwitchLinc01,
)

SWITCHLINC_2476D = 0x19


class TestSwitchLincOldFirmware(unittest.TestCase):
    """Test the flags of older SwitchLinc Dimmer firmware."""

    def test_old_firmware_has_no_led_off_or_key_beep(self):
        """2476D firmware before 0x41 has no LED off or key beep flags."""
        for firmware in (0x38, 0x40):
            with self.subTest(firmware=hex(firmware)):
                device = DimmableLightingControl_SwitchLinc01(
                    Address("1a2b3c"), 0x01, SWITCHLINC_2476D, firmware
                )
                assert LED_OFF not in device.operating_flags
                assert KEY_BEEP_ON not in device.operating_flags
                assert LED_DIMMING in device.properties

    def test_newer_firmware_keeps_led_off_and_key_beep(self):
        """2476D firmware 0x41 and later keeps the LED off and key beep flags."""
        device = DimmableLightingControl_SwitchLinc01(
            Address("1a2b3d"), 0x01, SWITCHLINC_2476D, 0x41
        )
        assert LED_OFF in device.operating_flags
        assert KEY_BEEP_ON in device.operating_flags
        assert LED_DIMMING in device.properties
