"""Test the wet / dry manager of a leak sensor."""

from unittest import TestCase

from pyinsteon.managers.wet_dry_manager import WetDryManager

from ..utils import async_case, random_address


class TestWetDryManager(TestCase):
    """Test the wet / dry manager."""

    @async_case
    async def test_unsubscribe(self):
        """A listener stops getting wet and dry events once unsubscribed."""
        manager = WetDryManager(random_address())
        received = []

        def listener(dry):
            received.append(dry)

        manager.subscribe(listener)
        manager._wet(on_level=0xFF)
        manager._dry(on_level=0xFF)
        assert received == [False, True]

        manager.unsubscribe(listener)
        manager._wet(on_level=0xFF)
        manager._dry(on_level=0xFF)
        assert received == [False, True]
