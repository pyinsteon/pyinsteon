"""Handle asking a device how often its All-Link Database changed."""

from ...constants import ResponseStatus
from .get_operating_flags import GetOperatingFlagsCommand

DATABASE_DELTA_FLAG = 0x01


class GetALDBDeltaCommand(GetOperatingFlagsCommand):
    """Handle asking a device how often its All-Link Database changed."""

    def __init__(self, address):
        """Init the GetALDBDeltaCommand."""
        super().__init__(address)
        self._delta = None

    # pylint: disable=arguments-differ
    async def async_send(self):
        """Return the change counter or None if the device does not report it."""
        # A second echo from the modem can end the wait before the device answers
        self._delta = None
        result = await super().async_send(flags_requested=DATABASE_DELTA_FLAG)
        return self._delta if result == ResponseStatus.SUCCESS else None

    def _update_subscribers_on_direct_ack(
        self, cmd1, cmd2, target, user_data, hops_left
    ):
        """Keep the counter, the subscribers expect operating flags."""
        self._delta = cmd2
