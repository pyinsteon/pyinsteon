"""Test reading the links of a modem in standard mode."""

import asyncio
import unittest
from unittest.mock import patch

from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.device_types.hub import Hub
from pyinsteon.handlers.get_first_all_link_record import GetFirstAllLinkRecordHandler
from pyinsteon.handlers.get_next_all_link_record import GetNextAllLinkRecordHandler
from pyinsteon.managers.aldb_im_read_manager import ImReadManager

from tests.utils import async_case, random_address

MODULE = "pyinsteon.managers.aldb_im_read_manager"
LATE, LOST, SILENT = "late", "lost", "silent"


class _FakeModem:
    """A modem that goes on to the next link even if an answer is late or lost."""

    def __init__(self, groups, *reads):
        """Init the modem. Each read is a dictionary of the answers that go wrong."""
        self.groups = groups
        self.reads = list(reads)
        self.commands = 0
        self._faults = {}
        self._position = 0
        self._late = []
        # The real handlers would leave their topics behind for other tests
        with patch("pyinsteon.aldb.modem_aldb.ImReadManager"):
            self.aldb = Hub(random_address(), 0x03, 0x33, 0xA5).aldb
        with (
            patch(f"{MODULE}.AllLinkRecordResponseHandler"),
            patch(f"{MODULE}.ReadEepromResponseHandler"),
        ):
            self._reader = ImReadManager(self.aldb)
        self._reader._get_first_handler.async_send = self._async_get_first
        self._reader._get_next_handler.async_send = self._async_get_next
        self.aldb._read_manager = self._reader
        self.aldb.read_write_mode = ReadWriteMode.STANDARD

    async def _async_get_first(self):
        self._position = 0
        self._faults = self.reads.pop(0) if self.reads else {}
        return await self._async_get_next()

    async def _async_get_next(self):
        self.commands += 1
        for group in self._late:
            self._send(group)
        self._late = []
        fault = self._faults.get(self._position)
        if fault == SILENT:
            return ResponseStatus.DEVICE_UNRESPONSIVE
        if self._position == len(self.groups):
            return ResponseStatus.FAILURE
        group = self.groups[self._position]
        self._position += 1
        if fault == LATE:
            self._late.append(group)
        elif fault != LOST:
            self._send(group)
        return ResponseStatus.SUCCESS

    def _send(self, group):
        record = ALDBRecord(0, True, group, "010203", 0, 0, 0)
        self._reader._record_queue.put_nowait(record)

    async def async_load(self):
        """Load the list and return the groups of its links in their order."""
        with patch(f"{MODULE}.TIMEOUT", 0.01):
            await self.aldb.async_load(refresh=True)
        return [rec.group for _, rec in self.aldb.items()]


class TestImReadManagerLoad(unittest.TestCase):
    """Test loading the links of a modem in standard mode."""

    @async_case
    async def test_no_extra_commands(self):
        """A read without lost answers is not repeated, also if the modem is empty."""
        for groups in ([], [1], [1, 2, 3]):
            with self.subTest(groups=groups):
                modem = _FakeModem(groups)
                assert await modem.async_load() == groups
                assert modem.aldb.status == ALDBStatus.LOADED
                # The modem has to say three times that there are no more links
                assert modem.commands == len(groups) + 3

    @async_case
    async def test_late_link(self):
        """A late link is used without another read."""
        for late in ({0}, {1}, {3}, {1, 2}, {0, 1, 2, 3}):
            with self.subTest(late=late):
                modem = _FakeModem([1, 2, 3, 4], dict.fromkeys(late, LATE))
                assert await modem.async_load() == [1, 2, 3, 4]
                assert modem.aldb.status == ALDBStatus.LOADED
                assert modem.commands == 7

    @async_case
    async def test_lost_link(self):
        """The list is read again if a link is lost."""
        for lost in range(4):
            with self.subTest(lost=lost):
                modem = _FakeModem([1, 2, 3, 4], {lost: LOST})
                assert await modem.async_load() == [1, 2, 3, 4]
                assert modem.aldb.status == ALDBStatus.LOADED

    @async_case
    async def test_reads_complete_each_other(self):
        """Reads that miss different links make one complete list in the right order."""
        for groups, *reads in (
            ([1, 2, 3, 4], {0: LOST}, {3: LOST}),
            ([1, 2, 3, 4, 5], {1: LOST, 2: LOST}, {3: LOST, 4: LOST}),
            ([1, 1, 2, 3], {0: LOST}, {2: LOST}),
        ):
            with self.subTest(groups=groups, reads=reads):
                # A third read would not find any link
                modem = _FakeModem(groups, *reads, {0: SILENT})
                assert await modem.async_load() == groups
                assert modem.aldb.status == ALDBStatus.LOADED

    @async_case
    async def test_link_that_is_always_lost(self):
        """A list without one of the links does not count as complete."""
        for groups, listed in (([1, 2, 3], [1, 3]), ([1, 2, 2], [1, 2])):
            with self.subTest(groups=groups):
                modem = _FakeModem(groups, *[{1: LOST}] * 3)
                assert await modem.async_load() == listed
                assert modem.aldb.status == ALDBStatus.PARTIAL
                assert not modem.aldb.is_loaded

    @async_case
    async def test_modem_stops_answering(self):
        """A modem that stops answering is not taken for the end of the list."""
        for position, status in ((0, ALDBStatus.EMPTY), (2, ALDBStatus.PARTIAL)):
            with self.subTest(position=position):
                modem = _FakeModem([1, 2, 3], *[{position: SILENT}] * 3)
                assert await modem.async_load() == [1, 2, 3][:position]
                assert modem.aldb.status == status
                assert modem.commands == 3 * (position + 1)

    @async_case
    async def test_answers_without_links(self):
        """A modem that confirms the requests but never sends a link ends the load."""
        modem = _FakeModem([1] * 20, *[dict.fromkeys(range(20), LOST)] * 3)
        assert await modem.async_load() == []
        assert modem.aldb.status == ALDBStatus.EMPTY
        assert modem.commands == 9

    @async_case
    async def test_last_good_list_is_kept(self):
        """An incomplete read does not replace a complete list or the changes."""
        for fault in ({1: LOST}, {0: SILENT}, {2: SILENT}):
            with self.subTest(fault=fault):
                modem = _FakeModem([1, 2, 3], {}, *[fault] * 3)
                assert await modem.async_load() == [1, 2, 3]
                modem.aldb.remove(0x1FFF)
                assert await modem.async_load() == [1, 2, 3]
                assert modem.aldb.status == ALDBStatus.LOADED
                assert list(modem.aldb.pending_changes) == [0x1FFF]

    @async_case
    async def test_not_loaded_before_the_end(self):
        """The list does not count as loaded while it is read."""
        modem = _FakeModem([1, 2, 3], {1: LATE})
        load = asyncio.create_task(modem.async_load())
        while modem.commands < 3:
            assert not modem.aldb.is_loaded
            await asyncio.sleep(0)
        await load
        assert modem.aldb.is_loaded

    @async_case
    async def test_no_answer_differs_from_a_nak(self):
        """The commands report if the modem did not answer at all."""
        with patch("pyinsteon.handlers.outbound_base.MSG_TIME", 0.01):
            for handler in (GetFirstAllLinkRecordHandler, GetNextAllLinkRecordHandler):
                response = await handler().async_send()
                assert response == ResponseStatus.DEVICE_UNRESPONSIVE


if __name__ == "__main__":
    unittest.main()
