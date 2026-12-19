"""Check contact events against the documented default sensor messages."""

import unittest

from pyinsteon import pub
from pyinsteon.device_types.open_close_controller_base import (
    NormallyClosedControllerBase,
)
from pyinsteon.device_types.security_health_safety import (
    SecurityHealthSafety_OpenCloseSensor,
)
from pyinsteon.events import CLOSE_EVENT, OPEN_EVENT
from pyinsteon.protocol.messages.inbound import create
from pyinsteon.protocol.msg_to_topic import convert_to_topic

from tests.utils import async_case


class TestContactEventPolarity(unittest.TestCase):
    """Verify the decoded sensor events via unittest discovery."""

    @async_case
    async def test_contact_event_polarity(self):
        """Check both command polarities and the corresponding group state."""
        for normally_open in (True, False):
            for command in (0x11, 0x13):
                with self.subTest(normally_open=normally_open, command=command):
                    self._check_contact_event(normally_open, command)

    def _check_contact_event(self, normally_open, command):
        address = f"ab{int(normally_open):02x}{command:02x}"
        device_type = (
            SecurityHealthSafety_OpenCloseSensor
            if normally_open
            else NormallyClosedControllerBase
        )
        device = device_type(address, 0x10, 0x02)
        received = []

        def event_received(name, address, group, button):
            received.append((name, address, group))

        for event in device.events[1].values():
            event.subscribe(event_received)
        try:
            frame = bytearray.fromhex(f"0250{address}000001cf{command:02x}ff")
            message, remaining = create(frame)
            self.assertFalse(remaining)
            for topic, kwargs in convert_to_topic(message):
                pub.sendMessage(topic, **kwargs)
            opened = (command == 0x11) == normally_open
            self.assertEqual(
                received, [(OPEN_EVENT if opened else CLOSE_EVENT, address, 1)]
            )
            self.assertEqual(device.groups[1].value, 255 if opened else 0)
        finally:
            for event in device.events[1].values():
                event.unsubscribe(event_received)
