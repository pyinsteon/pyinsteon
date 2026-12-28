"""Manage the ALDB write process for an Insteon Modem."""

import asyncio
from collections import Counter
from contextlib import suppress
import logging
from typing import Tuple

from ..aldb.aldb_record import ALDBRecord
from ..constants import ManageAllLinkRecordAction, ReadWriteMode, ResponseStatus
from ..handlers.get_im_info import GetImInfoHandler
from ..handlers.manage_all_link_record import ManageAllLinkRecordCommand
from ..handlers.write_eeprom import WriteEepromHandler
from .aldb_write_manager import ALDBWriteException

_LOGGER = logging.getLogger(__name__)
MAX_RETRIES = 5
MAX_SEARCHES = 3


def _count(links, link) -> int:
    """Count the links with the same content."""
    return sum(rec.is_same_link(link) for rec in links)


class ImWriteManager:
    """Manage writes to the Insteon Modem All-Link Database."""

    def __init__(self, aldb):
        """Init the ImWriteManager."""
        self._write_cmd = ManageAllLinkRecordCommand()
        self._info_cmd = GetImInfoHandler()
        self._aldb = aldb
        # Links that were deleted to reach another one and are not back yet
        self.lost_links = []

    @property
    def can_write(self):
        """Return true if the AlDB is loaded."""
        return self._aldb.is_loaded

    async def async_write(
        self, record, force=False
    ) -> Tuple[ResponseStatus, ALDBRecord]:
        """Write a record to the ALDB."""

        if not self.can_write and not force:
            raise ALDBWriteException(
                "All-Link databased must be loaded before writing."
            )
        if self._aldb.read_write_mode == ReadWriteMode.EEPROM:
            return await self.async_write_record(record)

        # A modem that did not take back a link must not get more changes
        if self.lost_links:
            return ResponseStatus.FAILURE

        # An edit can turn a link off and change its data, but the modem has the old data
        old_record = record.changed_from or record
        if record.is_in_use:
            return await self._async_write_change_standard(record)
        if old_record.overwritten:
            return ResponseStatus.SUCCESS
        return await self._async_write_delete_standard(old_record)

    async def async_write_record(self, record: ALDBRecord):
        """Write to EEPROM."""
        cmd = WriteEepromHandler()
        retries = 5
        result = ResponseStatus.UNSENT
        while retries and result != ResponseStatus.SUCCESS:
            result = await cmd.async_send(
                mem_addr=record.mem_addr,
                controller=record.is_controller,
                group=record.group,
                target=record.target,
                data1=record.data1,
                data2=record.data2,
                data3=record.data3,
                in_use=record.is_in_use,
                high_water_mark=record.is_high_water_mark,
                bit5=record.is_bit5_set,
                bit4=record.is_bit4_set,
            )
            retries -= 1
        return result

    async def _async_write_change_standard(
        self, record: ALDBRecord
    ) -> Tuple[ResponseStatus, ALDBRecord]:
        """Write a changed record."""
        # Another link can have the memory address since the last load
        old_record = record.changed_from
        if old_record and (old_record.overwritten or not old_record.is_in_use):
            old_record = None
        is_new = not old_record or not old_record.is_same_slot(record)

        # Cannot change a controller to a responder or vise versa so delete first
        flipped = old_record and old_record.is_controller != record.is_controller
        is_gone = not old_record or not is_new
        if flipped:
            result = await self._async_write_delete_standard(old_record)
            if self.lost_links:
                return ResponseStatus.FAILURE
            is_gone = result == ResponseStatus.SUCCESS
            if not is_gone and _count(
                await self._async_find_links(old_record), old_record
            ):
                return result

        # The modem replaces the first link with the same group, target and mode
        replaced = None
        if not is_new or any(rec.is_same_slot(record) for rec in self._known(record)):
            links = await self._async_find_all_links(record)
            links = [rec for rec in links if rec.is_same_slot(record)]
            if is_new:
                replaced = next(iter(links), None)
            elif (
                links
                and not links[0].is_same_link(old_record)
                and (len(links) > 1 or _count(self._known(record), links[0]))
            ):
                _LOGGER.error(
                    "Cannot change a link of the modem with group %d and device %s: "
                    "the modem would replace another link with this group and device",
                    record.group,
                    record.target,
                )
                return ResponseStatus.FAILURE
        result = await self._async_modify_or_add(record)
        if result != ResponseStatus.SUCCESS:
            return result
        if replaced:
            self._aldb.drop_overwritten(replaced)

        # The modem keeps the old link if the group or target is new. It is deleted
        # last, so that no link is lost if something fails.
        if not is_gone and not flipped:
            result = await self._async_write_delete_standard(old_record)
            is_gone = result == ResponseStatus.SUCCESS
        if is_gone or await self._async_is_gone(old_record):
            return ResponseStatus.SUCCESS
        return ResponseStatus.FAILURE

    async def _async_modify_or_add(self, record) -> ResponseStatus:
        """Replace the first link with the same group, target and mode or add one."""
        if record.is_controller:
            action = ManageAllLinkRecordAction.MOD_FIRST_CTRL_OR_ADD
        else:
            action = ManageAllLinkRecordAction.MOD_FIRST_RESP_OR_ADD

        result = await self._async_write_record_standard(action, record)

        # If the record is already identical to `record` the modem returns a NAK
        # So test if a matching record is in the modem's ALDB
        if result != ResponseStatus.SUCCESS:
            if await self._find_matching_record(record):
                return ResponseStatus.SUCCESS
        return result

    def _known(self, record) -> list:
        """Return the links in the list with the group and target of the record."""
        return list(
            self._aldb.find(group=record.group, target=record.target, in_use=True)
        )

    async def _async_is_gone(self, link, copies=1) -> bool:
        """Test if the modem has fewer than this many copies of a link."""
        # A search can miss a link, so one search is not enough
        for _ in range(MAX_SEARCHES):
            links = await self._async_find_links(link)
            if _count(links, link) >= copies:
                return False
            # No links at all can also mean that the modem does not answer
            if (
                not links
                and await self._info_cmd.async_send() != ResponseStatus.SUCCESS
            ):
                return False
        return True

    async def _async_write_delete_standard(
        self, record
    ) -> Tuple[ResponseStatus, ALDBRecord]:
        """Write a deleted record."""
        known = self._known(record)
        links = await self._async_find_links(record)
        # Be sure of the links before one is deleted that may have to be put back, or
        # that may have a copy
        if (
            not links
            or not links[0].is_same_link(record)
            or _count(links, record) != _count(known, record)
        ):
            links = await self._async_find_all_links(record)
        matches = [rec for rec in links if rec.is_same_link(record)]
        if not matches:
            matches = [rec for rec in links if rec.mode == record.mode]
            if not matches and await self._async_is_gone(record):
                return ResponseStatus.SUCCESS
            # Only a link that is not in the list can be the wanted one with new data
            matches = [rec for rec in matches if not _count(known, rec)]
            if len(matches) != 1:
                return ResponseStatus.FAILURE
        wanted = matches[0]
        copies = _count(links, wanted)
        # A link that the search missed could be overwritten or mistaken for another
        if wanted is not links[0] and (
            Counter(rec.mode for rec in known) - Counter(rec.mode for rec in links)
        ):
            return ResponseStatus.FAILURE

        try:
            if await self._async_delete_link(links, wanted, copies):
                return ResponseStatus.SUCCESS
        finally:
            # Also when the write is cancelled
            await self._async_put_back_links()

        if await self._async_is_gone(wanted, copies):
            return ResponseStatus.SUCCESS
        return ResponseStatus.FAILURE

    async def _async_delete_link(self, links, wanted, copies) -> bool:
        """Delete links from the top until the wanted one is confirmed as deleted.

        The modem can only delete the first link with a group and target. The other
        links that are deleted on the way are added to `lost_links`.
        """
        retries = 0
        while retries < MAX_RETRIES and _count(links, wanted) >= copies:
            first = links[0]
            is_wanted = first.is_same_link(wanted)
            if not is_wanted:
                if not self._can_put_back(first, links, wanted):
                    _LOGGER.error(
                        "Cannot delete a link of the modem with group %d and device %s: "
                        "the modem has other links with this group and device that "
                        "cannot be restored",
                        wanted.group,
                        wanted.target,
                    )
                    return False
                if not _count(self.lost_links, first):
                    self.lost_links.append(first)
            result = await self._async_delete_first(first)
            if result != ResponseStatus.SUCCESS:
                retries += 1
            elif is_wanted:
                return True
            links = await self._async_find_links(wanted)
        return False

    async def _async_delete_first(self, link):
        """Delete the first link with the group and target of this link."""
        # Not repeated here, since a second one deletes the next link
        return await self._async_write_record_standard(
            ManageAllLinkRecordAction.DELETE_FIRST, link, max_tries=1
        )

    def _can_put_back(self, link, links, wanted) -> bool:
        """Test that no other link would be overwritten by putting back a link."""
        index = next(i for i, rec in enumerate(links) if rec.is_same_link(wanted))
        others = links[:index] + links[index + 1 :] + self.lost_links
        return all(
            rec.is_same_link(link)
            for rec in others
            if rec.is_controller == link.is_controller
        )

    async def _async_put_back_links(self):
        """Put back the links that were deleted to reach another one."""
        for link in list(self.lost_links):
            copies = _count(self._known(link), link)
            links = []
            with suppress(asyncio.TimeoutError):
                await self._async_modify_or_add(link)
                links = await self._async_find_all_links(link, enough=max(copies, 1))
            if _count(links, link):
                self.lost_links.remove(link)
                # Identical copies become one link
                for _ in range(copies - _count(links, link)):
                    self._aldb.drop_overwritten(link)
                continue
            _LOGGER.error(
                "The modem lost its %s link with group %d and device %s. "
                "Write the changes of the modem again to restore it",
                "controller" if link.is_controller else "responder",
                link.group,
                link.target,
            )

    async def _async_find_all_links(self, record, enough=None):
        """Search several times, since a search can miss a link, and use the best.

        The search ends early if it has found `enough` copies of the record.
        """
        best = []
        for _ in range(MAX_SEARCHES):
            links = await self._async_find_links(record)
            best = max(best, links, key=len)
            if enough and _count(links, record) >= enough:
                return links
        return best

    async def _async_find_links(self, record):
        """Return all links in the modem with the group and target of the record."""
        return [
            rec
            async for rec in self._aldb.async_find_records(record.target, record.group)
            if rec
        ]

    async def _async_write_record_standard(
        self, action, record, max_tries=MAX_RETRIES
    ) -> Tuple[ResponseStatus, ALDBRecord]:
        """Perform the ALDB write action."""
        retries = 0
        response = ResponseStatus.UNSENT
        # A search tells if a change was done that the modem did not answer
        done = (ResponseStatus.SUCCESS, ResponseStatus.DEVICE_UNRESPONSIVE)
        while response not in done and retries < max_tries:
            response = await self._write_cmd.async_send(
                action=action,
                controller=record.is_controller,
                group=record.group,
                target=record.target,
                data1=record.data1,
                data2=record.data2,
                data3=record.data3,
                in_use=record.is_in_use,
                high_water_mark=record.is_high_water_mark,
                bit5=record.is_bit5_set,
                bit4=record.is_bit4_set,
            )
            retries += 1

        return response

    async def _find_matching_record(self, record: ALDBRecord):
        """Find a matching record in the ALDB."""
        async for rec in self._aldb.async_find_records(record.target, record.group):
            if record.is_exact_match(rec):
                return rec
        return None
