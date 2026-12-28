"""Test asking a device for the change counter of its links."""

import asyncio
from unittest import TestCase

from pyinsteon import pub
from pyinsteon.constants import ResponseStatus
from pyinsteon.handlers.to_device.get_aldb_delta import GetALDBDeltaCommand
from pyinsteon.handlers.to_device.get_operating_flags import GetOperatingFlagsCommand

from tests.utils import async_case, cmd_kwargs, random_address


class TestDeltaCommand(TestCase):
    """Test the request itself."""

    def _answer(self, address, answers, echoes=1):
        """Answer requests for flags like a device, all requests are recorded."""
        sent = []

        async def answer(flags_requested):
            topic = f"{address.id}.get_operating_flags"
            for _ in range(echoes):
                pub.sendMessage(
                    f"ack.{topic}.direct", **cmd_kwargs(0x1F, flags_requested, None)
                )
            await asyncio.sleep(0.02)
            cmd2 = answers[flags_requested]
            kind = "direct_ack" if cmd2 < 0xFB else "direct_nak"
            pub.sendMessage(f"{topic}.{kind}", **cmd_kwargs(0x1F, cmd2, None, "000001"))

        def listener(address, flags_requested, extended, topic=pub.AUTO_TOPIC):
            sent.append(flags_requested)
            asyncio.ensure_future(answer(flags_requested))

        pub.subscribe(listener, "send.get_operating_flags.direct")
        self.addCleanup(pub.unsubscribe, listener, "send.get_operating_flags.direct")
        return sent

    @async_case
    async def test_answer(self):
        """The counter is returned, but not on a NAK."""
        address = random_address()
        for cmd2, expected in ((7, 7), (0, 0), (0xFF, None)):
            with self.subTest(cmd2=cmd2):
                sent = self._answer(address, {1: cmd2})
                assert await GetALDBDeltaCommand(address).async_send() == expected
                assert sent == [1]
                self.doCleanups()

    @async_case
    async def test_repeated_echo(self):
        """An echo that comes twice does not return the answer from before."""
        address = random_address()
        command = GetALDBDeltaCommand(address)
        self._answer(address, {1: 5})
        assert await command.async_send() == 5
        self.doCleanups()
        self._answer(address, {1: 9}, echoes=2)
        assert await command.async_send() != 5

    @async_case
    async def test_flags_are_read_at_the_same_time(self):
        """Neither request takes the answer to the other one."""
        address = random_address()
        received = []

        def listener(group, flags):
            received.append((group, flags))

        command = GetOperatingFlagsCommand(address)
        command.subscribe(listener)
        self._answer(address, {0: 0x0A, 1: 0x55})
        delta, result = await asyncio.gather(
            GetALDBDeltaCommand(address).async_send(), command.async_send(0)
        )
        assert delta == 0x55
        assert result == ResponseStatus.SUCCESS
        assert received == [(0, 0x0A)]
