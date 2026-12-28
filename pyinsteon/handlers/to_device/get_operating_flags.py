"""Handle sending a read request for ALDB records."""

import asyncio
from collections import defaultdict

from .. import ack_handler
from ...address import Address
from ...topics import GET_OPERATING_FLAGS
from .direct_command import DirectCommandHandlerBase

# A reply does not say which flags it holds, so ask a device for one at a time
_DEVICE_LOCKS = defaultdict(asyncio.Lock)


class GetOperatingFlagsCommand(DirectCommandHandlerBase):
    """Handle sending a read request for ALDB records."""

    def __init__(self, address: Address):
        """Init the GetOperatingFlagsCommand."""
        super().__init__(topic=GET_OPERATING_FLAGS, address=address)
        self._group = None

    # pylint: disable=arguments-differ
    async def async_send(self, flags_requested=0, extended=False):
        """Send Get Operating Flags message asyncronously."""
        async with _DEVICE_LOCKS[self._address.id]:
            self._group = flags_requested
            return await super().async_send(
                flags_requested=self._group, extended=extended
            )

    @ack_handler
    async def async_handle_ack(self, cmd1, cmd2, user_data):
        """Handle the message ACK."""
        if cmd2 == self._group:
            await super().async_handle_ack(cmd1=cmd1, cmd2=cmd2, user_data=user_data)

    def _update_subscribers_on_direct_ack(
        self, cmd1, cmd2, target, user_data, hops_left
    ):
        """Update subscribers."""
        self._call_subscribers(group=self._group, flags=cmd2)
        self._group = None
