"""Test the subscriber base class."""

import gc
from unittest import TestCase
import weakref

from pyinsteon.subscriber_base import SubscriberBase

from .utils import async_case


class Event(SubscriberBase):
    """A minimal subscribable event."""

    def fire(self):
        """Call the subscribers."""
        self._call_subscribers(value=1)


class Listener:
    """A listener that counts its calls."""

    def __init__(self):
        """Init the listener."""
        self.calls = 0

    def __call__(self, value):
        """Count a call."""
        self.calls += 1


class TestSubscriberBase(TestCase):
    """Test the subscriber base class."""

    @async_case
    async def test_unsubscribe_releases_strong_ref(self):
        """A listener subscribed with a strong reference is released on unsubscribe."""
        event = Event("test_subscriber_base_strong_ref")
        listener = Listener()
        ref = weakref.ref(listener)

        event.subscribe(listener, force_strong_ref=True)
        event.fire()
        assert listener.calls == 1

        event.unsubscribe(listener)
        event.fire()
        assert listener.calls == 1

        del listener
        gc.collect()
        assert ref() is None
