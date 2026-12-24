"""Tests for DirectCommandHandlerBase health tracking on timeout and responses."""

import asyncio
import unittest
from unittest.mock import patch

from pyinsteon import pub
from pyinsteon.constants import MessageFlagType, ResponseStatus
from pyinsteon.handlers.to_device import direct_command
from pyinsteon.handlers.to_device.off import OffCommand
from pyinsteon.handlers.to_device.on_level import OnLevelCommand
from pyinsteon.managers.device_health import get_health
from pyinsteon.topics import OFF, ON
from pyinsteon.utils import build_topic

from tests.utils import async_case, random_address


class TestDirectCommandHealth(unittest.TestCase):
    """Test direct command health tracking on timeout, direct ACK, and direct NAK."""

    @async_case
    async def test_device_unresponsive_skips_heard_without_recording_failure(self):
        """A DEVICE_UNRESPONSIVE timeout skips heard() and does not record a failure."""
        address = random_address()
        health = get_health(address)
        health.consecutive_failures = 0
        health.last_heard = None

        cmd = OffCommand(address, 1)
        send_topic = build_topic(OFF, "send", None, None, MessageFlagType.DIRECT)
        ack_topic = build_topic(OFF, "ack", address, 1, MessageFlagType.DIRECT)

        def on_send(address, group):
            pub.sendMessage(ack_topic, cmd1=0x13, cmd2=0x00, user_data=None)

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send()
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.DEVICE_UNRESPONSIVE
        assert health.consecutive_failures == 0
        assert health.last_heard is None

    @async_case
    async def test_direct_ack_marks_heard(self):
        """A Direct ACK marks the device as heard without recording a failure."""
        address = random_address()
        target = random_address()
        health = get_health(address)
        health.consecutive_failures = 0
        health.last_heard = None

        cmd = OffCommand(address, 1)
        send_topic = build_topic(OFF, "send", None, None, MessageFlagType.DIRECT)
        ack_topic = build_topic(OFF, "ack", address, 1, MessageFlagType.DIRECT)
        direct_ack_topic = build_topic(
            OFF, None, address, None, MessageFlagType.DIRECT_ACK
        )

        async def _send_direct_ack():
            await asyncio.sleep(0.01)
            pub.sendMessage(
                direct_ack_topic,
                cmd1=0x13,
                cmd2=0x00,
                target=target,
                user_data=None,
                hops_left=3,
            )

        def on_send(address, group):
            pub.sendMessage(ack_topic, cmd1=0x13, cmd2=0x00, user_data=None)
            asyncio.ensure_future(_send_direct_ack())

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send()
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.SUCCESS
        assert health.consecutive_failures == 0
        assert health.last_heard is not None

    @async_case
    async def test_direct_nak_marks_heard(self):
        """A Direct NAK proves the device replied and marks it as heard."""
        address = random_address()
        target = random_address()
        health = get_health(address)
        health.consecutive_failures = 0
        health.last_heard = None

        cmd = OnLevelCommand(address, 1)
        send_topic = build_topic(ON, "send", None, None, MessageFlagType.DIRECT)
        ack_topic = build_topic(ON, "ack", address, 1, MessageFlagType.DIRECT)
        direct_nak_topic = build_topic(
            ON, None, address, None, MessageFlagType.DIRECT_NAK
        )

        async def _send_direct_nak():
            await asyncio.sleep(0.01)
            pub.sendMessage(
                direct_nak_topic,
                cmd1=0x11,
                cmd2=0xFF,
                target=target,
                user_data=None,
                hops_left=3,
            )

        def on_send(address, on_level, group):
            pub.sendMessage(ack_topic, cmd1=0x11, cmd2=on_level, user_data=None)
            asyncio.ensure_future(_send_direct_nak())

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send(on_level=0xFF)
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.DIRECT_NAK_ALDB
        assert health.consecutive_failures == 0
        assert health.last_heard is not None


if __name__ == "__main__":
    unittest.main()
