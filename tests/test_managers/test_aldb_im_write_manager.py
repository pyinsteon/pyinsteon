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
from pyinsteon.handlers.manage_all_link_record import ManageAllLinkRecordCommand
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

    def find(self, **kwargs):
        """Return no loaded records."""
        return []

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
        mgr._info_cmd = AsyncMock()
        mgr._info_cmd.async_send.return_value = ResponseStatus.SUCCESS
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
    async def test_delete_without_a_matching_record(self):
        """A record that the modem does not hold is gone if the modem answers."""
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
        assert await mgr.async_write(deleted) == ResponseStatus.SUCCESS
        mgr._info_cmd.async_send.return_value = ResponseStatus.FAILURE
        assert await mgr.async_write(deleted) == ResponseStatus.FAILURE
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
        self.is_silent = False
        self.deletes = 0
        self.searches = 0
        self.skip_find = None
        self.before_answer = None
        self.during_write = None
        self.commands = 0
        # The commands that are done without an answer and the first that is not done
        self.unanswered = ()
        self.unplugged_at = float("inf")
        # A real reader that is replaced leaves its topic behind for other tests
        with patch("pyinsteon.aldb.modem_aldb.ImReadManager"):
            self.aldb = Hub(random_address(), 0x03, 0x33, 0xA5).aldb
        self.aldb.read_write_mode = ReadWriteMode.STANDARD
        self.aldb._read_manager = self
        self.aldb._write_manager._write_cmd = self
        self.aldb._write_manager._info_cmd = AsyncMock()
        self.aldb._write_manager._info_cmd.async_send.side_effect = self._async_answer

    async def _async_answer(self):
        """Answer a request for information if the modem is there."""
        return ResponseStatus.FAILURE if self.is_silent else ResponseStatus.SUCCESS

    def _is_unanswered(self):
        """Count a command and return True if it gets no answer."""
        self.commands += 1
        return self.commands in self.unanswered or self.commands >= self.unplugged_at

    async def async_load_standard(self):
        """Yield all links in the order of the memory."""
        for link in self.links:
            yield link.copy()

    async def async_find(self, target, group):
        """Yield the links with this target and group."""
        self.searches += 1
        if self._is_unanswered():
            raise asyncio.TimeoutError
        for index, link in enumerate(self._find(target, group)):
            if index == self.skip_find:
                # The answer got lost and the modem goes on with the next link
                self.skip_find = None
                continue
            yield link.copy()
        yield None

    def _find(self, target, group):
        return [ln for ln in self.links if (ln.target, ln.group) == (target, group)]

    async def async_send(self, **kwargs):
        """Do a command, also if its answer is lost."""
        is_unanswered = self._is_unanswered()
        if self.commands < self.unplugged_at:
            result = await self._async_do(**kwargs)
        return ResponseStatus.DEVICE_UNRESPONSIVE if is_unanswered else result

    async def _async_do(self, action, controller, group, target, data1, **kwargs):
        """Delete, change or add a link like the modem does."""
        during_write, self.during_write = self.during_write, None
        if during_write:
            during_write()
        found = self._find(target, group)
        if action == ManageAllLinkRecordAction.DELETE_FIRST:
            self.deletes += 1
            if self.before_answer:
                answer = await self.before_answer(self.deletes)
                if answer is not None:
                    return answer
            return self.delete_first(target, group)
        if self.refuse_changes:
            return ResponseStatus.FAILURE
        assert controller == (action == ManageAllLinkRecordAction.MOD_FIRST_CTRL_OR_ADD)
        new = _link(controller, group, target, data1)
        new._data2, new._data3 = kwargs["data2"], kwargs["data3"]
        same_mode = [link for link in found if link.is_controller == controller]
        if same_mode:
            self.links[self.links.index(same_mode[0])] = new
        else:
            self.links.append(new)
        return ResponseStatus.SUCCESS

    def delete_first(self, target, group):
        """Delete the first link with this target and group."""
        for index, link in enumerate(self.links):
            if link in self._find(Address(target), group):
                self.links.pop(index)
                return ResponseStatus.SUCCESS
        return ResponseStatus.FAILURE

    @property
    def all_data(self):
        """Return all links with all their data, sorted."""
        return sorted(
            (ln.is_controller, ln.group, ln.target.id, ln.data1, ln.data2, ln.data3)
            for ln in self.links
        )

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


CTRL, RESP = (True, 1, OLD, 1, 2, 3), (False, 1, OLD, 4, 5, 6)
RESP_2 = (False, 2, OLD, 4, 5, 6)
UNRELATED = (True, 1, OTHER, 7, 8, 9)


class TestImWriteManagerStandardDeleteOne(unittest.TestCase):
    """Test deleting one of several links with the same group and device."""

    @staticmethod
    def _list_of(modem):
        """Return the links that the ALDB shows, like `all_data`."""
        return sorted(
            (ln.is_controller, ln.group, ln.target.id, ln.data1, ln.data2, ln.data3)
            for _, ln in modem.aldb.items()
            if ln.is_in_use
        )

    async def _modem(self, *links):
        modem = _FakeModem(*(ALDBRecord(0, *link) for link in links))
        await modem.aldb.async_load()
        return modem

    @async_case
    async def test_only_the_wanted_link_is_deleted(self):
        """The other link stays with all its data, whichever is first."""
        for first, second in ((CTRL, RESP), (RESP, CTRL)):
            for wanted in (0, 1):
                with self.subTest(first=first, wanted=wanted):
                    modem = await self._modem(first, second, UNRELATED)
                    modem.searches = 0
                    modem.aldb.remove(TOP - 8 * wanted)
                    assert await modem.aldb.async_write() == (1, 0)
                    kept = second if wanted == 0 else first
                    assert modem.all_data == sorted([kept, UNRELATED])
                    # One delete is enough if the wanted link is first
                    assert modem.deletes == wanted + 1
                    # Each search takes seconds
                    assert modem.searches <= (6 if wanted else 1)
                    assert not modem.aldb.pending_changes

    @async_case
    async def test_both_links_are_deleted(self):
        """Deleting both links needs one delete each (guard)."""
        modem = await self._modem(CTRL, RESP, UNRELATED)
        modem.aldb.remove(TOP)
        modem.aldb.remove(TOP - 8)
        assert await modem.aldb.async_write() == (2, 0)
        assert modem.all_data == [UNRELATED]
        assert modem.deletes == 2

    @async_case
    async def test_change_of_the_second_link(self):
        """A link that changes its direction does not take the other one along."""
        modem = await self._modem(CTRL, RESP)
        modem.aldb.modify(TOP - 8, controller=True, group=9)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == sorted([CTRL, (True, 9, OLD, 4, 5, 6)])

    @async_case
    async def test_new_group_or_target(self):
        """The old link does not stay in the modem next to the new one."""
        for controller in (True, False):
            for group, target, data1 in ((2, OLD, 1), (1, NEW, 1), (2, NEW, 9)):
                with self.subTest(controller=controller, group=group, target=target):
                    other = (not controller, 1, OLD, 4, 5, 6)
                    modem = await self._modem(
                        other, (controller, 1, OLD, 1, 2, 3), UNRELATED
                    )
                    modem.aldb.modify(TOP - 8, group=group, target=target, data1=data1)
                    assert await modem.aldb.async_write() == (1, 0)
                    changed = (controller, group, target, data1, 2, 3)
                    assert modem.all_data == sorted([other, changed, UNRELATED])

    @async_case
    async def test_links_that_trade_places(self):
        """A link that took the place of an old one is not deleted (guard)."""
        for controller in (True, False):
            for data3 in (3, 4):
                for groups in ((2, 1), (2, 3), (3, 1)):
                    with self.subTest(
                        controller=controller, data3=data3, groups=groups
                    ):
                        modem = await self._modem(
                            (controller, 1, OLD, 1, 2, 3),
                            (controller, 2, OLD, 1, 2, data3),
                        )
                        modem.aldb.modify(TOP, group=groups[0])
                        modem.aldb.modify(TOP - 8, group=groups[1])
                        assert await modem.aldb.async_write() == (2, 0)
                        assert modem.all_data == sorted(
                            [
                                (controller, groups[0], OLD, 1, 2, 3),
                                (controller, groups[1], OLD, 1, 2, data3),
                            ]
                        )

    @async_case
    async def test_link_that_replaces_a_removed_one(self):
        """The changed link stays if the link it overwrote is removed as well."""
        for data3 in (3, 4):
            for first in (0, 1):
                for change in ({"group": 2}, {"group": 2, "controller": False}):
                    with self.subTest(data3=data3, first=first, change=change):
                        controller = change.get("controller", True)
                        links = [
                            (True, 1, OLD, 1, 2, 3),
                            (controller, 2, OLD, 1, 2, data3),
                        ]
                        modem = await self._modem(links[first], links[1 - first])
                        modem.aldb.modify(TOP - 8 * first, **change)
                        modem.aldb.remove(TOP - 8 * (1 - first))
                        assert await modem.aldb.async_write() == (2, 0)
                        assert modem.all_data == [(controller, 2, OLD, 1, 2, 3)]

    @async_case
    async def test_links_that_become_the_same_link(self):
        """The modem keeps only the last one, and other changes still work."""
        for data1 in (None, 9):
            for removed in (False, True):
                with self.subTest(data1=data1, removed=removed):
                    modem = await self._modem(
                        (True, 1, OLD, 1, 2, 3), (True, 2, OLD, 1, 2, 4), RESP_2
                    )
                    modem.aldb.modify(TOP, group=2)
                    if data1:
                        modem.aldb.modify(TOP - 8, data1=data1)
                    if removed:
                        modem.aldb.remove(TOP - 16)
                    else:
                        modem.aldb.modify(TOP - 16, group=4)
                    changes = len(modem.aldb.pending_changes)
                    assert await modem.aldb.async_write() == (changes, 0)
                    left = [(True, 2, OLD, *((data1, 2, 4) if data1 else (1, 2, 3)))]
                    if not removed:
                        left.append((False, 4, *RESP_2[2:]))
                    assert modem.all_data == sorted(left)

    @async_case
    async def test_links_that_trade_directions(self):
        """Both links are still there if each one takes the direction of the other."""
        links = [(True, 1, OLD, 1, 2, 3), (False, 1, OLD, 1, 2, 3)]
        modem = await self._modem(*links)
        modem.aldb.modify(TOP, controller=False)
        modem.aldb.modify(TOP - 8, controller=True)
        assert await modem.aldb.async_write() == (2, 0)
        assert modem.all_data == sorted(links)

    @async_case
    async def test_new_group_for_one_of_two_copies(self):
        """The other copy of the link stays."""
        modem = await self._modem(CTRL, CTRL)
        modem.aldb.modify(TOP, group=2)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == sorted([CTRL, (True, 2, OLD, 1, 2, 3)])

    @async_case
    async def test_new_group_fails(self):
        """The old link stays until the new one is there, and a new try finishes it."""
        changed = (True, 2, OLD, 1, 2, 3)
        for refuse_delete in (False, True):
            with self.subTest(refuse_delete=refuse_delete):
                modem = await self._modem(CTRL, UNRELATED)
                modem.aldb.modify(TOP, group=2)

                async def _before_answer(count):
                    return ResponseStatus.FAILURE

                modem.refuse_changes = not refuse_delete
                modem.before_answer = _before_answer
                assert await modem.aldb.async_write() == (0, 1)
                left = (
                    [CTRL, changed, UNRELATED] if refuse_delete else [CTRL, UNRELATED]
                )
                assert modem.all_data == sorted(left)
                assert list(modem.aldb.pending_changes) == [TOP]

                modem.refuse_changes = False
                modem.before_answer = None
                assert await modem.aldb.async_write() == (1, 0)
                assert modem.all_data == sorted([changed, UNRELATED])
                assert not modem.aldb.pending_changes

    @async_case
    async def test_identical_links(self):
        """Only one of two identical links is deleted, also without an answer."""
        for lost_answer in (False, True):
            with self.subTest(lost_answer=lost_answer):
                modem = await self._modem(RESP, RESP)

                async def _before_answer(count, modem=modem, lost=lost_answer):
                    if lost and count == 1:
                        modem.delete_first(OLD, 1)
                        return ResponseStatus.FAILURE
                    return None

                modem.before_answer = _before_answer
                modem.aldb.remove(TOP)
                assert await modem.aldb.async_write() == (1, 0)
                assert modem.all_data == [RESP]
                assert modem.deletes == 1

    @async_case
    async def test_wanted_link_is_gone(self):
        """Nothing is deleted, also if a load has taken the link off the list."""
        for left in ([CTRL], []):
            for reload in (False, True):
                with self.subTest(left=left, reload=reload):
                    modem = await self._modem(*left, RESP)
                    modem.aldb.remove(TOP - 8 * len(left))
                    modem.links.pop()
                    if reload:
                        await modem.aldb.async_load()
                    assert await modem.aldb.async_write() == (1, 0)
                    assert modem.all_data == left
                    assert modem.deletes == 0
                    assert not modem.aldb.pending_changes

    @async_case
    async def test_search_misses_the_wanted_link(self):
        """Another link of the same direction is not deleted instead."""
        other = (False, 1, OLD, 11, 12, 13)
        modem = await self._modem(RESP, other)
        modem.aldb.remove(TOP - 8)
        find = modem.async_find

        async def _find(target, group):
            modem.skip_find = 1
            async for link in find(target, group):
                yield link

        modem.async_find = _find
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == sorted([RESP, other])
        assert modem.deletes == 0
        assert list(modem.aldb.pending_changes) == [TOP - 8]

        # A single lost answer does not matter
        modem.async_find = find
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [RESP]

    @async_case
    async def test_other_link_with_the_same_direction_is_left(self):
        """Another known link is not deleted if the wanted one is gone."""
        for reload in (False, True):
            with self.subTest(reload=reload):
                modem = await self._modem(RESP, (False, 1, OLD, 11, 12, 13))
                modem.aldb.remove(TOP - 8)
                modem.links.pop(1)
                if reload:
                    await modem.aldb.async_load()
                assert await modem.aldb.async_write() == (0, 1)
                assert modem.all_data == [RESP]
                assert modem.deletes == 0

    @async_case
    async def test_search_misses_a_link_on_the_way(self):
        """A missed link is not overwritten when another one is put back."""
        other = (False, 1, OLD, 11, 12, 13)
        for links in ((RESP, other, CTRL), (RESP, CTRL, other)):
            for skip in (1, 2):
                with self.subTest(links=links, skip=skip):
                    modem = await self._modem(*links)
                    mem_addr = TOP - 8 * links.index(CTRL)
                    modem.aldb.remove(mem_addr)
                    modem.skip_find = skip
                    assert await modem.aldb.async_write() == (0, 1)
                    assert modem.all_data == sorted(links)
                    assert modem.deletes == 0
                    assert list(modem.aldb.pending_changes) == [mem_addr]

    @async_case
    async def test_list_is_out_of_date(self):
        """More links in the modem are no problem, fewer need a reload."""
        modem = await self._modem(CTRL)
        modem.aldb.remove(TOP)
        modem.links.insert(0, ALDBRecord(0, *RESP))
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [RESP]

        other = (True, 1, OLD, 11, 12, 13)
        modem = await self._modem(RESP, CTRL, other)
        modem.aldb.remove(TOP - 8)
        modem.links.pop(2)
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.deletes == 0
        await modem.aldb.async_load()
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [RESP]

    @async_case
    async def test_link_with_new_data_is_deleted(self):
        """A link whose data changed since the last load is still found (guard)."""
        modem = await self._modem(CTRL, RESP)
        modem.aldb.remove(TOP - 8)
        modem.links[1] = ALDBRecord(0, False, 1, OLD, 11, 12, 13)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [CTRL]

    @async_case
    async def test_link_is_turned_off_and_changed(self):
        """The link from before the edit is deleted, not one with the new content."""
        other = (False, 1, OLD, 11, 12, 13)
        for change in (
            {"data1": 99},
            {"data1": 11, "data2": 12, "data3": 13},
            {"group": 9},
            {"target": OTHER, "controller": True},
        ):
            with self.subTest(change=change):
                modem = await self._modem(CTRL, other, RESP, UNRELATED)
                modem.links.pop(1)
                modem.links.append(ALDBRecord(0, *other))
                modem.aldb.modify(TOP - 16, in_use=False, **change)
                assert await modem.aldb.async_write() == (1, 0)
                assert modem.all_data == sorted([CTRL, other, UNRELATED])

    @async_case
    async def test_two_links_with_new_data(self):
        """Nothing is deleted if it is not clear which link is the wanted one."""
        modem = await self._modem(RESP, (False, 1, OLD, 11, 12, 13))
        changed = [(False, 1, OLD, 21, 22, 23), (False, 1, OLD, 31, 32, 33)]
        modem.aldb.remove(TOP - 8)
        modem.links = [ALDBRecord(0, *link) for link in changed]
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == changed
        assert modem.deletes == 0

    @async_case
    async def test_new_data_after_a_reload(self):
        """The removal waits until the link is removed again or the changes are reset."""
        for reset in (False, True):
            with self.subTest(reset=reset):
                modem = await self._modem(CTRL, RESP)
                changed = (False, 1, OLD, 11, 12, 13)
                modem.aldb.remove(TOP - 8)
                modem.links[1] = ALDBRecord(0, *changed)
                await modem.aldb.async_load()
                assert await modem.aldb.async_write() == (0, 1)
                assert modem.all_data == sorted([CTRL, changed])
                if reset:
                    modem.aldb.clear_pending()
                    assert await modem.aldb.async_write() == (0, 0)
                else:
                    modem.aldb.remove(TOP - 8)
                    assert await modem.aldb.async_write() == (1, 0)
                    assert modem.all_data == [CTRL]
                assert not modem.aldb.pending_changes

    @async_case
    async def test_delete_without_an_answer(self):
        """A delete that worked without an answer is not sent again."""
        for lost_at in (1, 2):
            for deleted in (True, False):
                with self.subTest(lost_at=lost_at, deleted=deleted):
                    modem = await self._modem(CTRL, RESP, UNRELATED)

                    async def _before_answer(
                        count, modem=modem, lost_at=lost_at, deleted=deleted
                    ):
                        if count != lost_at:
                            return None
                        if deleted:
                            modem.delete_first(OLD, 1)
                        return ResponseStatus.FAILURE

                    modem.before_answer = _before_answer
                    modem.aldb.remove(TOP - 8)
                    assert await modem.aldb.async_write() == (1, 0)
                    assert modem.all_data == sorted([CTRL, UNRELATED])
                    assert modem.deletes == (2 if deleted else 3)

    @async_case
    async def test_delete_is_refused(self):
        """The first link is put back if the wanted one cannot be deleted."""
        modem = await self._modem(CTRL, RESP)

        async def _before_answer(count):
            return None if count == 1 else ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        modem.aldb.remove(TOP - 8)
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == sorted([CTRL, RESP])
        assert list(modem.aldb.pending_changes) == [TOP - 8]

    @async_case
    async def test_link_that_cannot_be_put_back_is_kept(self):
        """The lost link is a failed change and is written the next time."""
        for reload in (False, True):
            with self.subTest(reload=reload):
                modem = await self._modem(CTRL, RESP, UNRELATED)
                modem.aldb.remove(TOP - 8)
                modem.refuse_changes = True
                with self.assertLogs("pyinsteon", "ERROR") as logs:
                    assert await modem.aldb.async_write() == (1, 1)
                assert "group 1 and device" in logs.output[0]
                assert modem.all_data == [UNRELATED]
                assert not list(modem.aldb.find(target=OLD, in_use=True))
                (lost,) = modem.aldb.pending_changes.values()
                assert (lost.is_controller, lost.target.id) == (True, OLD)

                if reload:
                    await modem.aldb.async_load()
                modem.refuse_changes = False
                assert await modem.aldb.async_write() == (1, 0)
                assert modem.all_data == sorted([CTRL, UNRELATED])
                assert not modem.aldb.pending_changes

    @async_case
    async def test_no_more_changes_after_a_lost_link(self):
        """Other changes wait, and a change of the lost link is not undone."""
        modem = await self._modem(RESP, CTRL, UNRELATED)
        # The order in the modem is not the order of the last load
        modem.links.insert(0, modem.links.pop(1))
        modem.aldb.modify(TOP - 8, group=1, data1=99)
        modem.aldb.remove(TOP)
        modem.aldb.remove(TOP - 16)
        modem.refuse_changes = True
        assert await modem.aldb.async_write() == (1, 2)
        assert modem.all_data == [UNRELATED]
        assert set(modem.aldb.pending_changes) == {TOP - 8, TOP - 16}

        modem.refuse_changes = False
        assert await modem.aldb.async_write() == (2, 0)
        assert modem.all_data == [(True, 1, OLD, 99, 2, 3)]

    @async_case
    async def test_cancelled_delete(self):
        """The other link is put back, or kept as a pending change."""
        for cancel_at in (1, 2):
            for deleted in (True, False):
                for refuse in (False, True):
                    with self.subTest(at=cancel_at, deleted=deleted, refuse=refuse):
                        modem = await self._modem(CTRL, RESP)
                        waiting = asyncio.Event()

                        async def _before_answer(
                            count,
                            modem=modem,
                            waiting=waiting,
                            at=cancel_at,
                            done=deleted,
                        ):
                            if count != at:
                                return None
                            if done:
                                modem.delete_first(OLD, 1)
                            waiting.set()
                            await asyncio.sleep(60)

                        modem.before_answer = _before_answer
                        modem.refuse_changes = refuse
                        modem.aldb.remove(TOP - 8)
                        write = asyncio.create_task(modem.aldb.async_write())
                        await asyncio.wait_for(waiting.wait(), 1)
                        write.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await write

                        kept = [CTRL]
                        if (cancel_at, deleted) != (2, True):
                            kept.append(RESP)
                        if refuse and (cancel_at, deleted) != (1, False):
                            modem.before_answer = None
                            modem.refuse_changes = False
                            pending = modem.aldb.pending_changes.values()
                            assert CTRL[:2] in [
                                (rec.is_controller, rec.group) for rec in pending
                            ]
                            modem.aldb._dirty_records.pop(TOP - 8, None)
                            assert await modem.aldb.async_write() == (1, 0)
                        assert modem.all_data == sorted(kept)

    @async_case
    async def test_links_that_would_overwrite_each_other(self):
        """Nothing is deleted if a link could not be put back."""
        other = (True, 1, OLD, 11, 12, 13)
        modem = await self._modem(CTRL, other, RESP)
        modem.aldb.remove(TOP - 16)
        with self.assertLogs("pyinsteon", "ERROR"):
            assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == sorted([CTRL, other, RESP])

        # The second controller can go, since the first one can be put back then
        modem.aldb.clear_pending()
        modem.aldb.remove(TOP - 8)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == sorted([CTRL, RESP])

    @async_case
    async def test_modem_that_does_not_answer(self):
        """No answer at all is not a success."""
        modem = await self._modem(CTRL)

        async def _before_answer(count):
            modem.links.clear()
            modem.is_silent = True
            return ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        modem.aldb.remove(TOP)
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.deletes == 1

    @async_case
    async def test_only_link_with_a_lost_answer(self):
        """The only link of the modem is deleted, but the answer is lost."""
        modem = await self._modem(CTRL)

        async def _before_answer(count):
            modem.links.clear()
            return ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        modem.aldb.remove(TOP)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.deletes == 1

    @async_case
    async def test_silent_after_a_change(self):
        """The old link counts as deleted only if the modem still answers."""
        modem = await self._modem(CTRL)
        find = modem.async_find

        async def _find(target, group):
            if not modem.is_silent:
                async for link in find(target, group):
                    yield link

        async def _before_answer(count):
            modem.is_silent = True
            return ResponseStatus.FAILURE

        modem.async_find = _find
        modem.before_answer = _before_answer
        modem.aldb.modify(TOP, group=2)
        assert await modem.aldb.async_write() == (0, 1)
        assert len(modem.links) == 2

        modem.before_answer, modem.is_silent = None, False
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [(True, 2, *CTRL[2:])]

    @async_case
    async def test_copy_after_a_link_was_replaced(self):
        """An identical copy is still deleted after another link was replaced."""
        moved = (False, 2, *RESP[2:])
        modem = await self._modem(RESP, moved, moved)
        modem.aldb.modify(TOP, group=2)
        assert await modem.aldb.async_write() == (1, 0)
        assert self._list_of(modem) == modem.all_data == [moved, moved]

        modem.aldb.remove(TOP - 16)
        assert await modem.aldb.async_write() == (1, 0)
        assert self._list_of(modem) == modem.all_data == [moved]

    @async_case
    async def test_replaced_link_is_removed_after_a_failure(self):
        """The new link stays if its old one can't be deleted at first."""
        moved = (False, 2, *RESP[2:])
        modem = await self._modem(RESP, moved)
        modem.aldb.modify(TOP, group=2)
        modem.aldb.remove(TOP - 8)

        async def _before_answer(count):
            return ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        assert await modem.aldb.async_write() == (1, 1)
        assert moved in modem.all_data

        modem.before_answer = None
        assert await modem.aldb.async_write() == (1, 0)
        assert self._list_of(modem) == modem.all_data == [moved]

    @async_case
    async def test_change_behind_a_similar_link(self):
        """A change is refused if the modem would replace another link with it."""
        changed = (*RESP[:3], 9, *RESP[4:])
        similar = ALDBRecord(0, *RESP[:3], 11, 12, 13)
        for is_known in (True, False):
            with self.subTest(is_known=is_known):
                modem = await self._modem(RESP)
                modem.links.insert(0, similar)
                if is_known:
                    await modem.aldb.async_load()
                before = modem.all_data
                modem.aldb.modify(TOP - 8 * is_known, data1=9)
                assert await modem.aldb.async_write() == (0, 1)
                assert modem.all_data == before

                await modem.aldb.async_load()
                modem.aldb.remove(TOP)
                assert await modem.aldb.async_write() == (2, 0)
                assert self._list_of(modem) == modem.all_data == [changed]

    @async_case
    async def test_change_of_a_link_that_is_gone(self):
        """The change does not replace another link that the list knows."""
        similar = (*RESP[:3], 11, 12, 13)
        modem = await self._modem(similar, RESP)
        modem.links.pop(1)
        modem.aldb.modify(TOP - 8, data1=9)
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == [similar]

    @async_case
    async def test_new_link_at_the_address_after_a_reload(self):
        """The old link is still deleted if the list shows the new one already."""
        modem = await self._modem(CTRL, (False, 2, *RESP[2:]))
        modem.aldb.remove(TOP)
        modem.aldb.modify(TOP - 8, group=3)

        async def _before_answer(count):
            return None if count == 1 else ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        assert await modem.aldb.async_write() == (1, 1)
        await modem.aldb.async_load()
        assert modem.aldb[TOP - 8].group == 3

        modem.before_answer = None
        assert await modem.aldb.async_write() == (1, 0)
        assert self._list_of(modem) == modem.all_data == [(False, 3, *RESP[2:])]

    @async_case
    async def test_copy_that_could_not_be_removed_at_first(self):
        """One of two copies stays if they become one while a removal is pending."""
        behind = (*RESP[:3], 11, 12, 13)
        modem = await self._modem(RESP, RESP, behind)
        modem.aldb.remove(TOP - 8)
        modem.aldb.modify(TOP - 16, group=3)

        find = modem.async_find

        async def _find(target, group):
            # The delete fails, and the answer to the next search is lost as well
            if modem.is_silent:
                modem.is_silent = False
                return
            async for link in find(target, group):
                yield link

        async def _before_answer(count):
            modem.is_silent = count == 1
            return ResponseStatus.FAILURE if count == 1 else None

        modem.async_find = _find
        modem.before_answer = _before_answer
        assert await modem.aldb.async_write() == (1, 1)
        assert await modem.aldb.async_write() == (1, 0)
        expected = sorted([RESP, (False, 3, *behind[2:])])
        assert self._list_of(modem) == modem.all_data == expected

    @async_case
    async def test_copy_that_is_not_in_the_list(self):
        """Only one of two copies is deleted if the answer is lost."""
        modem = await self._modem(RESP)
        modem.links.append(ALDBRecord(0, *RESP))

        async def _before_answer(count):
            modem.delete_first(OLD, 1)
            return ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        modem.aldb.remove(TOP)
        assert await modem.aldb.async_write() == (1, 0)
        assert modem.all_data == [RESP]
        assert modem.deletes == 1

    @async_case
    async def test_list_with_a_copy_too_many(self):
        """A refused delete is no success if the modem never had a second copy."""
        modem = await self._modem(RESP, RESP)
        modem.links.pop(1)

        async def _before_answer(count):
            return ResponseStatus.FAILURE

        modem.before_answer = _before_answer
        modem.aldb.remove(TOP)
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == [RESP]

    @async_case
    async def test_search_misses_an_unknown_link(self):
        """A link that is not in the list survives a lost answer."""
        unknown = (*CTRL[:3], 11, 12, 13)
        modem = await self._modem(CTRL, RESP)
        modem.links.insert(1, ALDBRecord(0, *unknown))
        modem.aldb.remove(TOP - 8)
        modem.skip_find = 1
        assert await modem.aldb.async_write() == (0, 1)
        assert modem.all_data == sorted([CTRL, unknown, RESP])

    @async_case
    async def test_pending_changes_follow_their_links(self):
        """No pending change is dropped if a load moves the links."""
        modem = await self._modem(CTRL, RESP_2)
        modem.aldb.modify(TOP, group=3)
        modem.aldb.modify(TOP - 8, group=4)
        modem.links.pop(0)
        await modem.aldb.async_load()
        assert len(modem.aldb.pending_changes) == 2

        assert await modem.aldb.async_write() == (2, 0)
        expected = sorted([(True, 3, *CTRL[2:]), (False, 4, *RESP_2[2:])])
        assert self._list_of(modem) == modem.all_data == expected

    @async_case
    async def test_new_link_at_the_address_of_a_failed_change(self):
        """The change does not take the new link off the list."""
        modem = await self._modem(CTRL, (True, 2, OLD, 4, 5, 6), UNRELATED)
        modem.aldb.modify(TOP, group=2)
        modem.aldb.modify(TOP - 8, group=5)
        modem.aldb.add(group=3, target=NEW, controller=True)
        send = modem.async_send

        async def _async_send(group, **kwargs):
            if group == 5:
                return ResponseStatus.FAILURE
            return await send(group=group, **kwargs)

        modem.async_send = _async_send
        assert await modem.aldb.async_write() == (2, 1)
        modem.async_send = send
        assert await modem.aldb.async_write() == (1, 0)
        assert len(modem.links) == 4
        assert self._list_of(modem) == modem.all_data

    @async_case
    async def test_load_and_write_at_the_same_time(self):
        """No change is skipped if a load moves the links, whichever starts first."""
        for load_first in (False, True):
            with self.subTest(load_first=load_first):
                modem = await self._modem(UNRELATED, CTRL, RESP_2)
                modem.aldb.remove(TOP - 8)
                modem.aldb.remove(TOP - 16)
                modem.links.pop(0)
                load = modem.async_load_standard

                async def _slow_load(load=load):
                    await asyncio.sleep(0.001)
                    async for link in load():
                        yield link

                async def _before_answer(count):
                    await asyncio.sleep(0.001)

                modem.async_load_standard = _slow_load
                modem.before_answer = _before_answer
                calls = [modem.aldb.async_write(), modem.aldb.async_load(refresh=True)]
                results = await asyncio.gather(*(calls[::-1] if load_first else calls))
                assert (2, 0) in results
                assert self._list_of(modem) == modem.all_data == []
                assert not modem.aldb.pending_changes

    @async_case
    async def test_changes_during_a_write(self):
        """A link that is changed or removed while it is written ends up right."""
        for name, first, second, expected in (
            ("data twice", {"data1": 8}, {"data1": 9}, {(True, 1, OLD, 9)}),
            ("group twice", {"group": 8}, {"group": 9}, {(True, 9, OLD, 1)}),
            ("data, group", {"data1": 8}, {"group": 9}, {(True, 9, OLD, 1)}),
            ("group, data", {"group": 8}, {"data1": 9}, {(True, 1, OLD, 9)}),
            ("data, remove", {"data1": 8}, None, set()),
            ("group, remove", {"group": 8}, None, set()),
            ("add, remove", None, None, set()),
        ):
            with self.subTest(name):
                modem = await self._modem(CTRL)
                aldb = modem.aldb

                def _second(aldb=aldb, second=second):
                    if second:
                        aldb.modify(TOP, **second)
                    else:
                        aldb.remove(TOP)

                modem.during_write = _second
                if first:
                    aldb.modify(TOP, **first)
                else:
                    aldb.add(1, OLD, controller=True, data1=8)
                assert await aldb.async_write() == (1, 0)
                assert len(aldb.pending_changes) == 1
                assert await aldb.async_write() == (1, 0)
                assert modem.content == expected
                assert self._list_of(modem) == modem.all_data
                assert not aldb.pending_changes

    @async_case
    async def test_silent_modem_ends_the_write(self):
        """A write ends at the first search without an answer and keeps its changes."""
        modem = await self._modem(RESP, CTRL, UNRELATED)
        modem.aldb.remove(TOP)
        modem.aldb.modify(TOP - 8, data1=9)
        modem.aldb.modify(TOP - 16, group=9)
        modem.unplugged_at = 1
        assert await modem.aldb.async_write() == (0, 3)
        assert modem.commands == 1
        assert len(modem.aldb.pending_changes) == 3
        modem.unplugged_at = 1000
        assert await modem.aldb.async_write() == (3, 0)
        assert modem.all_data == [(True, 1, OLD, 9, 2, 3), (True, 9, *UNRELATED[2:])]

    @async_case
    async def test_modem_is_unplugged_during_a_write(self):
        """No link is lost, whenever the modem stops answering."""
        for change, expected in (
            (None, []),
            ({"data1": 9}, [(True, 1, OLD, 9, 2, 3)]),
            ({"group": 9}, [(True, 9, *CTRL[2:])]),
            ({"controller": False, "group": 9}, [(False, 9, *CTRL[2:])]),
        ):
            expected = sorted([RESP, UNRELATED, *expected])
            for number in range(1, 100):
                # The last command can be done without an answer
                for is_done in (False, True):
                    with self.subTest(change=change, number=number, is_done=is_done):
                        modem = await self._modem(RESP, CTRL, UNRELATED)
                        if change:
                            modem.aldb.modify(TOP - 8, **change)
                        else:
                            modem.aldb.remove(TOP - 8)
                        modem.unanswered = (number,)
                        modem.unplugged_at = number + is_done
                        result = await modem.aldb.async_write()
                        # The links on the way are tried to be put back
                        assert modem.commands <= number + 3
                        assert bool(result[1]) == bool(modem.aldb.pending_changes)
                        modem.unanswered, modem.unplugged_at = (), 1000
                        assert (await modem.aldb.async_write())[1] == 0
                        assert modem.all_data == self._list_of(modem) == expected
                if result == (1, 0):
                    break

    @async_case
    async def test_one_answer_is_missing(self):
        """A change without an answer is not done twice or forgotten."""
        for links, expected in (
            ((CTRL, CTRL), [CTRL]),
            ((RESP, CTRL), [RESP]),
            ((RESP, CTRL, CTRL), [CTRL, RESP]),
        ):
            for number in range(1, 20):
                with self.subTest(links=len(links), number=number):
                    modem = await self._modem(*links)
                    modem.aldb.remove(TOP - 8)
                    modem.unanswered = (number,)
                    while modem.aldb.pending_changes:
                        await modem.aldb.async_write()
                        assert modem.commands < 100
                    assert modem.all_data == sorted(expected)
                    assert self._list_of(modem) == sorted(expected)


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

    @async_case
    async def test_no_answer(self):
        """A search ends if the modem does not answer, also after the first link."""
        with patch("pyinsteon.handlers.outbound_base.MSG_TIME", 0.01):
            no_answer = await ManageAllLinkRecordCommand().async_send(
                ManageAllLinkRecordAction.FIND_FIRST, False, 1, Address(OLD)
            )
        for found in range(3):
            with self.subTest(found=found):
                manager = self._manager()
                sent = []

                async def _async_send(
                    manager=manager, found=found, sent=sent, **kwargs
                ):
                    sent.append(kwargs)
                    if len(sent) > found:
                        return no_answer
                    manager._record_queue.put_nowait(_link(True, 1, OLD))
                    return ResponseStatus.SUCCESS

                manager._find_cmd.async_send.side_effect = _async_send
                with self.assertRaises(asyncio.TimeoutError):
                    async for _ in manager.async_find(Address(OLD), 1):
                        pass
                assert len(sent) == found + 1


if __name__ == "__main__":
    unittest.main()
