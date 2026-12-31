"""Test for Dimmable Lighting Control devices."""

import unittest

from pyinsteon.address import Address
from pyinsteon.config import OFF_MASK, ON_LEVEL, ON_MASK, RESUME_DIM_ON
from pyinsteon.constants import ResponseStatus
from pyinsteon.device_types.dimmable_lighting_control import (
    DimmableLightingControl,
    DimmableLightingControl_KeypadLinc_8,
    DimmableLightingControl_SwitchLincBase,
)
from pyinsteon.device_types.general_controller import (
    GeneralController_MiniRemote_Switch,
)
from pyinsteon.device_types.variable_controller_base import ON_LEVEL_MANAGER
from pyinsteon.topics import OFF, OFF_FAST, ON, ON_FAST
from tests import set_log_levels
from tests.utils import TopicItem, async_case, cmd_kwargs, send_topics


class TestDimmableLIghtingControl(unittest.TestCase):
    """Test dimmable lighting control device."""

    @async_case
    async def test_paddle_on_level(self):
        """Only an ordinary ON without a level uses the current local preset."""
        device = DimmableLightingControl_SwitchLincBase(Address("123456"), 1, 1)
        manager = device._managers[1][ON_LEVEL_MANAGER]
        target = Address("000001")
        for preset, cmd2, expected in (
            (None, 0, 255),
            (0, 0, 255),
            (26, 128, 128),
            (26, 0, 26),
            (26, 255, 255),
        ):
            with self.subTest(preset=preset, cmd2=cmd2):
                if preset is not None:
                    device.properties[ON_LEVEL].set_value(preset)
                device.groups[1].value = 0
                manager._on_handler._handle_message_received(
                    0x11, cmd2, target, None, 3
                )
                assert device.groups[1].value == expected

        device.groups[1].value = 0
        manager._on_fast_handler._handle_message_received(0x12, 0, target, None, 3)
        assert device.groups[1].value == 255

        device.operating_flags[RESUME_DIM_ON].set_value(True)
        device.groups[1].value = 0
        manager._on_handler._handle_message_received(0x11, 0, target, None, 3)
        assert device.groups[1].value == 255

    @async_case
    async def test_second_paddle_tap(self):
        """A tap at the preset goes to full; any other tap goes to the preset."""
        device = DimmableLightingControl_SwitchLincBase(Address("123456"), 1, 1)
        device.properties[ON_LEVEL].set_value(26)
        handler = device._managers[1][ON_LEVEL_MANAGER]._on_handler
        for start, expected in ((0, 26), (26, 255), (255, 26), (100, 26)):
            with self.subTest(start=start):
                device.groups[1].value = start
                handler._handle_message_received(0x11, 0, Address("000001"), None, 3)
                assert device.groups[1].value == expected

    @async_case
    async def test_keypad_paddle_on(self):
        """The load uses its preset, but a following keypad button is binary."""
        keypad = DimmableLightingControl_KeypadLinc_8(Address("123458"), 1, 9)
        keypad.properties[ON_LEVEL].set_value(26)
        keypad.properties[ON_MASK].set_value(0x02)
        keypad.properties[OFF_MASK].set_value(0)
        handler = keypad._managers[1][ON_LEVEL_MANAGER]._on_handler
        handler._handle_message_received(0x11, 0, Address("000001"), None, 3)
        assert keypad.groups[1].value == 26
        assert keypad.groups[2].value == 255

    @async_case
    async def test_remote_on_without_level(self):
        """A remote's group 1 ON still reports full brightness."""
        remote = GeneralController_MiniRemote_Switch(Address("123457"), 0, 1)
        handler = remote._managers[1][ON_LEVEL_MANAGER]._on_handler
        handler._handle_message_received(0x11, 0, Address("000001"), None, 3)
        assert remote.groups[1].value == 255

    def state_updated(self, value, group, name, address):
        """Run when the state is updated."""
        self.state_value = value

    async def async_setup(self):
        """Set up the test."""
        self.state_value = None
        self.address = Address("1a2b3c")
        self.device = DimmableLightingControl(
            self.address, 0x01, 0x02, 0x03, "Test", "Modem 1"
        )
        self.device.groups[1].subscribe(self.state_updated)
        set_log_levels(
            logger="info",
            logger_pyinsteon="info",
            logger_messages="info",
            logger_topics=True,
        )

    @async_case
    async def test_on_command(self):
        """Test an ON message."""
        await self.async_setup()
        self.device.groups[1].value = 0
        cmd1 = 0x22
        cmd2 = 0x23
        target = Address("4d5e6f")
        user_data = None
        ack = "ack.{}.1.{}.direct".format(self.device.address.id, ON)
        direct_ack = "{}.{}.direct_ack".format(self.device.address.id, ON)
        responses = [
            TopicItem(ack, cmd_kwargs(cmd1, cmd2, user_data), 0.25),
            TopicItem(direct_ack, cmd_kwargs(cmd1, cmd2, user_data, target), 0.25),
        ]
        send_topics(responses)

        response = await self.device.async_on(on_level=cmd2, fast=False)
        assert response == ResponseStatus.SUCCESS
        assert self.state_value == cmd2

    @async_case
    async def test_on_fast_command(self):
        """Test an ON message."""
        await self.async_setup()
        self.device.groups[1].value = 0
        cmd1 = 0x22
        cmd2 = 0x23
        target = Address("4d5e6f")
        user_data = None
        ack = "ack.{}.1.{}.direct".format(self.device.address.id, ON_FAST)
        direct_ack = "{}.{}.direct_ack".format(self.device.address.id, ON_FAST)
        responses = [
            TopicItem(ack, cmd_kwargs(cmd1, cmd2, user_data), 0.25),
            TopicItem(direct_ack, cmd_kwargs(cmd1, cmd2, user_data, target), 0.25),
        ]
        send_topics(responses)

        response = await self.device.async_on(on_level=cmd2, fast=True)
        assert response == ResponseStatus.SUCCESS
        assert self.state_value == cmd2

    @async_case
    async def test_off_fast_command(self):
        """Test an ON message."""
        await self.async_setup()
        self.device.groups[1].value = 255
        cmd1 = 0x22
        cmd2 = 0x23
        target = Address("4d5e6f")
        user_data = None
        ack = "ack.{}.1.{}.direct".format(self.device.address.id, OFF_FAST)
        direct_ack = "{}.{}.direct_ack".format(self.device.address.id, OFF_FAST)
        responses = [
            TopicItem(ack, cmd_kwargs(cmd1, cmd2, user_data), 0.25),
            TopicItem(direct_ack, cmd_kwargs(cmd1, cmd2, user_data, target), 0.25),
        ]
        send_topics(responses)

        response = await self.device.async_off(fast=True)
        assert response == ResponseStatus.SUCCESS
        assert self.state_value == 0x00

    @async_case
    async def test_off_command(self):
        """Test an ON message."""
        await self.async_setup()
        self.device.groups[1].value = 255
        cmd1 = 0x22
        cmd2 = 0x23
        target = Address("4d5e6f")
        user_data = None
        ack = "ack.{}.1.{}.direct".format(self.device.address.id, OFF)
        direct_ack = "{}.{}.direct_ack".format(self.device.address.id, OFF)
        responses = [
            TopicItem(ack, cmd_kwargs(cmd1, cmd2, user_data), 0.25),
            TopicItem(direct_ack, cmd_kwargs(cmd1, cmd2, user_data, target), 0.25),
        ]
        send_topics(responses)

        response = await self.device.async_off(fast=False)
        assert response == ResponseStatus.SUCCESS
        assert self.state_value == 0x00
