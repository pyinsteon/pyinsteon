"""Manage outbound ON command to a device."""

from ...topics import ON
from .broadcast_command import BroadcastCommandHandlerBase


class OnLevelInbound(BroadcastCommandHandlerBase):
    """On Level command inbound."""

    def __init__(self, address, group, get_local_level=None):
        """Init the OnLevelInbound class."""
        super().__init__(topic=ON, address=address, group=group)
        self._get_local_level = get_local_level

    def _handle_message_received(self, cmd1, cmd2, target, user_data, hops_left):
        """Handle the ON command from a device."""
        if cmd2 == 0 and self._get_local_level is not None:
            cmd2 = self._get_local_level()
        self._call_subscribers(on_level=cmd2 or 0xFF)
