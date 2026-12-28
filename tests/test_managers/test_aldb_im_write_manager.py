"""Test the modem ALDB write manager."""

# pylint: disable=protected-access
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from pyinsteon.address import Address
from pyinsteon.aldb.aldb_record import ALDBRecord
from pyinsteon.constants import (
    ALDBStatus,
    ManageAllLinkRecordAction,
    ReadWriteMode,
    ResponseStatus,
)
from pyinsteon.device_types.hub import Hub
from pyinsteon.managers.aldb_im_read_manager import ImReadManager
from pyinsteon.managers.aldb_im_write_manager import ImWriteManager

from tests.utils import async_case, random_address


class _FakeModemALDB:
    """Modem ALDB stand-in serving a fixed record list."""

    def __init__(self, records):
        """Init the _FakeModemALDB class."""
        self._record_list = records
        self.is_loaded = True
        self.read_write_mode = ReadWriteMode.STANDARD

    async def async_find_records(self, address, group):
        """Yield records matching the address and group."""
        for rec in self._record_list:
            if rec.target == address and rec.group == group:
                yield rec


class _FakeWriteCmd:
    """Capture the manage-all-link-record sends."""

    def __init__(self):
        """Init the _FakeWriteCmd class."""
        self.calls = []

    async def async_send(self, **kwargs):
        """Record the call and report success."""
        self.calls.append(kwargs)
        return ResponseStatus.SUCCESS


class TestImWriteManagerStandardDelete(unittest.TestCase):
    """Test the standard-mode delete path."""

    def _manager(self, modem_records):
        mgr = ImWriteManager(_FakeModemALDB(modem_records))
        mgr._write_cmd = _FakeWriteCmd()
        return mgr

    @async_case
    async def test_delete_sends_the_matching_record(self):
        """Deleting a record sends DELETE_FIRST for the record found."""
        target = random_address()
        existing = ALDBRecord(
            0x1FFF,
            controller=True,
            group=1,
            target=target,
            data1=2,
            data2=10,
            data3=44,
        )
        deleted = ALDBRecord(
            0x1FFF,
            controller=True,
            group=1,
            target=target,
            data1=2,
            data2=10,
            data3=44,
            in_use=False,
        )
        mgr = self._manager([existing])
        result = await mgr.async_write(deleted)
        assert result == ResponseStatus.SUCCESS
        assert len(mgr._write_cmd.calls) == 1
        call = mgr._write_cmd.calls[0]
        assert call["action"] == ManageAllLinkRecordAction.DELETE_FIRST
        assert call["group"] == 1
        assert call["target"] == target
        assert call["controller"]

    @async_case
    async def test_delete_without_a_matching_record_fails(self):
        """Deleting a record the modem does not hold sends nothing."""
        deleted = ALDBRecord(
            0x1FFF,
            controller=True,
            group=1,
            target=random_address(),
            data1=0,
            data2=0,
            data3=0,
            in_use=False,
        )
        mgr = self._manager([])
        result = await mgr.async_write(deleted)
        assert result == ResponseStatus.FAILURE
        assert not mgr._write_cmd.calls


TOP = 0x1FFF
OLD, OTHER, NEW = "010101", "a1a1a1", "b2b2b2"
READER = "pyinsteon.managers.aldb_im_read_manager"


def _link(controller, group, target, data1=0):
    return ALDBRecord(0, controller, group, target, data1, 0, 0)


class _FakeModem:
    """A modem in standard mode that finds links by content only."""

    def __init__(self, *links):
        """Init the modem with its links and an ALDB that is connected to it."""
        self.links = list(links)
        self.refuse_changes = False
        # A real reader that is replaced leaves its topic behind for other tests
        with patch("pyinsteon.aldb.modem_aldb.ImReadManager"):
            self.aldb = Hub(random_address(), 0x03, 0x33, 0xA5).aldb
        self.aldb.read_write_mode = ReadWriteMode.STANDARD
        self.aldb._read_manager = self
        self.aldb._write_manager._write_cmd = self

    async def async_load_standard(self):
        """Yield all links in the order of the memory."""
        for link in self.links:
            yield link.copy()

    async def async_find(self, target, group):
        """Yield the links with this target and group."""
        for link in self._find(target, group):
            yield link

    def _find(self, target, group):
        return [ln for ln in self.links if (ln.target, ln.group) == (target, group)]

    async def async_send(self, action, controller, group, target, data1, **kwargs):
        """Delete, change or add a link like the modem does."""
        found = self._find(target, group)
        if action == ManageAllLinkRecordAction.DELETE_FIRST:
            if not found:
                return ResponseStatus.FAILURE
            self.links.remove(found[0])
            return ResponseStatus.SUCCESS
        if self.refuse_changes:
            return ResponseStatus.FAILURE
        assert controller == (action == ManageAllLinkRecordAction.MOD_FIRST_CTRL_OR_ADD)
        new = _link(controller, group, target, data1)
        same_mode = [link for link in found if link.is_controller == controller]
        if same_mode:
            self.links[self.links.index(same_mode[0])] = new
        else:
            self.links.append(new)
        return ResponseStatus.SUCCESS

    @property
    def content(self):
        """Return the links in a form that is easy to compare."""
        return {
            (ln.is_controller, ln.group, ln.target.id, ln.data1) for ln in self.links
        }


class TestImWriteManagerStandardChange(unittest.TestCase):
    """Test changes to a modem in standard mode."""

    @async_case
    async def test_other_link_at_the_address_is_kept(self):
        """A link that moved to the address of a pending change is not deleted."""
        for controller in (True, False):
            for other in ((5, OTHER), (2, OLD)):
                with self.subTest(controller=controller, other=other):
                    modem = _FakeModem(_link(True, 1, OTHER), _link(controller, 2, OLD))
                    assert await modem.aldb.async_load() == ALDBStatus.LOADED
                    modem.aldb.modify(TOP - 8, data1=5)

                    modem.links.pop(0)
                    modem.links.append(_link(not controller, *other))
                    await modem.aldb.async_load()
                    assert modem.aldb[TOP - 8].is_controller != controller

                    assert await modem.aldb.async_write() == (1, 0)
                    assert modem.content == {
                        (controller, 2, OLD, 5),
                        (not controller, other[0], other[1], 0),
                    }

    @async_case
    async def test_change_between_controller_and_responder(self):
        """The old link is replaced, also if it moved since the change."""
        for controller in (True, False):
            for change in ({}, {"group": 7}, {"target": NEW}):
                for moved in (False, True):
                    with self.subTest(
                        controller=controller, change=change, moved=moved
                    ):
                        modem = _FakeModem(
                            _link(True, 1, OTHER),
                            _link(not controller, 2, OLD),
                            _link(controller, 5, OTHER),
                        )
                        await modem.aldb.async_load()
                        modem.aldb.modify(TOP - 8, controller=controller, **change)
                        if moved:
                            modem.links.insert(0, modem.links.pop())
                            await modem.aldb.async_load()

                        assert await modem.aldb.async_write() == (1, 0)
                        assert modem.content == {
                            (True, 1, OTHER, 0),
                            (controller, 5, OTHER, 0),
                            (
                                controller,
                                change.get("group", 2),
                                change.get("target", OLD),
                                0,
                            ),
                        }

    @async_case
    async def test_assigned_record(self):
        """A record that is assigned to an address replaces the old link as well."""
        for controller in (True, False):
            with self.subTest(controller=controller):
                modem = _FakeModem(_link(not controller, 2, OLD), _link(True, 5, OTHER))
                await modem.aldb.async_load()
                modem.aldb[TOP] = _link(controller, 2, OLD, 7)
                assert await modem.aldb.async_write() == (1, 0)
                assert modem.content == {(controller, 2, OLD, 7), (True, 5, OTHER, 0)}
                # The old links must not pile up in memory
                assert modem.aldb[TOP].changed_from is None

    @async_case
    async def test_old_link_is_gone(self):
        """Nothing is deleted if the modem no longer has the old link."""
        modem = _FakeModem(_link(True, 2, OLD), _link(True, 5, OTHER))
        await modem.aldb.async_load()
        modem.aldb.modify(TOP, controller=False)
        modem.links.pop(0)
        await modem.aldb.async_load()
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.content == {(False, 2, OLD, 0), (True, 5, OTHER, 0)}

    @async_case
    async def test_failed_change_is_written_later(self):
        """A second try after the delete adds the link and deletes no other."""
        modem = _FakeModem(_link(True, 2, OLD), _link(True, 5, OTHER))
        await modem.aldb.async_load()
        modem.aldb.modify(TOP, controller=False)
        modem.refuse_changes = True
        assert await modem.aldb.async_write() == (0, 1)
        await modem.aldb.async_load()
        modem.refuse_changes = False
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.content == {(False, 2, OLD, 0), (True, 5, OTHER, 0)}


class TestImReadManagerFind(unittest.TestCase):
    """Test the search for links in the modem."""

    @staticmethod
    def _manager():
        """Return a manager with a mocked search command."""
        # The real handlers would leave their topics behind for other tests
        with (
            patch(f"{READER}.AllLinkRecordResponseHandler"),
            patch(f"{READER}.ReadEepromResponseHandler"),
        ):
            manager = ImReadManager(_FakeModemALDB([]))
        manager._find_cmd = AsyncMock()
        return manager

    @async_case
    async def test_first_answer_is_lost(self):
        """The search starts again if its confirmation or its first link is lost."""
        manager = self._manager()
        links = [_link(True, 1, OLD), _link(False, 1, OLD)]
        for lost in ("link", "confirmation"):
            with self.subTest(lost=lost):
                searches = []

                async def _async_send(action, searches=searches, lost=lost, **kwargs):
                    if action == ManageAllLinkRecordAction.FIND_FIRST:
                        searches.append(iter(links))
                    link = next(searches[-1], None)
                    is_lost = lost if len(searches) == 1 else None
                    if link and is_lost != "link":
                        manager._record_queue.put_nowait(link)
                    if not link or is_lost == "confirmation":
                        return ResponseStatus.FAILURE
                    return ResponseStatus.SUCCESS

                manager._find_cmd.async_send.side_effect = _async_send
                with patch(f"{READER}.TIMEOUT", 0.01):
                    find = manager.async_find(Address(OLD), 1)
                    assert [rec async for rec in find if rec] == links

    @async_case
    async def test_links_of_another_search(self):
        """Only links of the searched group and device are found."""
        manager = self._manager()
        links = [_link(True, 1, OLD), _link(False, 1, OLD)]
        others = [_link(True, 1, NEW), _link(True, 2, OLD)]
        answers = iter(links)

        async def _async_send(**kwargs):
            link = next(answers, None)
            for record in (*others, link) if link else ():
                manager._record_queue.put_nowait(record)
            return ResponseStatus.SUCCESS if link else ResponseStatus.FAILURE

        manager._find_cmd.async_send.side_effect = _async_send
        find = manager.async_find(Address(OLD), 1)
        assert [rec async for rec in find if rec] == links

    @async_case
    async def test_slow_caller(self):
        """The timer of the search does not cancel the work of its caller."""
        manager = self._manager()
        links = [_link(True, 1, OLD), _link(False, 1, OLD)]
        answers = iter(links)

        async def _async_send(**kwargs):
            manager._record_queue.put_nowait(next(answers))
            return ResponseStatus.SUCCESS

        manager._find_cmd.async_send.side_effect = _async_send
        with patch(f"{READER}.TIMEOUT", 0.01):
            find = manager.async_find(Address(OLD), 1)
            for link in links:
                assert await anext(find) == link
                await asyncio.sleep(0.03)


if __name__ == "__main__":
    unittest.main()
