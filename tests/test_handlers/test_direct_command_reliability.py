"""Tests for DirectCommandHandlerBase retry and health tracking."""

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


class TestDirectCommandReliability(unittest.TestCase):
    """Test direct command timeouts, health tracking, and retries."""

    @async_case
    async def test_device_unresponsive_records_failure_not_heard(self):
        """A DEVICE_UNRESPONSIVE timeout must record a failure and not call heard()."""
        address = random_address()
        health = get_health(address)
        health.consecutive_failures = 0
        health.last_heard = None

        cmd = OffCommand(address, 1)
        send_topic = build_topic(OFF, "send", None, None, MessageFlagType.DIRECT)
        ack_topic = build_topic(OFF, "ack", address, 1, MessageFlagType.DIRECT)
        send_count = 0

        def on_send(address, group):
            nonlocal send_count
            send_count += 1
            pub.sendMessage(ack_topic, cmd1=0x13, cmd2=0x00, user_data=None)

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send(retries=1)
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.DEVICE_UNRESPONSIVE
        assert send_count == 1
        assert health.consecutive_failures == 1
        assert health.last_heard is None

    @async_case
    async def test_off_command_retries_once_on_device_unresponsive(self):
        """Interactive OffCommand retries once after a dropped Direct ACK."""
        address = random_address()
        target = random_address()
        health = get_health(address)
        health.consecutive_failures = 0
        health.last_heard = None

        cmd = OffCommand(address, 1)
        observed = []

        def on_off(on_level):
            observed.append(on_level)

        cmd.subscribe(on_off)

        send_topic = build_topic(OFF, "send", None, None, MessageFlagType.DIRECT)
        ack_topic = build_topic(OFF, "ack", address, 1, MessageFlagType.DIRECT)
        direct_ack_topic = build_topic(
            OFF, None, address, None, MessageFlagType.DIRECT_ACK
        )
        send_count = 0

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
            nonlocal send_count
            send_count += 1
            pub.sendMessage(ack_topic, cmd1=0x13, cmd2=0x00, user_data=None)
            if send_count == 2:
                asyncio.ensure_future(_send_direct_ack())

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send()
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.SUCCESS
        assert send_count == 2
        assert observed == [0]
        assert health.consecutive_failures == 1
        assert health.last_heard is not None

    @async_case
    async def test_direct_nak_does_not_retry_and_marks_heard(self):
        """A Direct NAK proves the device replied and should not be retried."""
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
        send_count = 0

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
            nonlocal send_count
            send_count += 1
            pub.sendMessage(ack_topic, cmd1=0x11, cmd2=on_level, user_data=None)
            asyncio.ensure_future(_send_direct_nak())

        pub.subscribe(on_send, send_topic)
        try:
            with patch.object(direct_command, "TIMEOUT", 0.2):
                result = await cmd.async_send(on_level=0xFF)
        finally:
            pub.unsubscribe(on_send, send_topic)

        assert result == ResponseStatus.DIRECT_NAK_ALDB
        assert send_count == 1
        assert health.consecutive_failures == 0
        assert health.last_heard is not None


if __name__ == "__main__":
    unittest.main()
