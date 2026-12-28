"""All-Link database for an Insteon Modem."""

import logging
from typing import Tuple

from .. import pub
from ..address import Address
from ..constants import ALDBStatus, EngineVersion, ReadWriteMode
from ..managers.aldb_im_read_manager import ImReadManager
from ..managers.aldb_im_write_manager import ImWriteManager
from ..topics import ALL_LINK_RECORD_RESPONSE
from .aldb_base import ALDBBase

_LOGGER = logging.getLogger(__name__)
MAX_MISSED_RECORDS = 3


class ModemALDB(ALDBBase):
    """All-Link database for modems.

    Subscribed topics:
    modem.aldb.loaded: Triggered when the ALDB load command completes.

    Messages sent:
    modem.aldb.load: Triggers the loading of the ALDB.
    """

    # Every command waits three minutes for a modem that does not answer
    _max_unanswered_writes = 1

    def __init__(self, address, version=EngineVersion.UNKNOWN, mem_addr=0x1FFF):
        """Init the ModemALDB."""

        super().__init__(address, version, mem_addr, write_manager=ImWriteManager)

        self._read_write_mode = ReadWriteMode.UNKNOWN
        # If we are not the first modem, don't subscribe to
        mgr = pub.getDefaultTopicMgr()
        topic = mgr.getTopic(ALL_LINK_RECORD_RESPONSE, okIfNone=True)
        if not topic:
            self._read_manager = ImReadManager(self)

    @property
    def read_write_mode(self) -> ReadWriteMode:
        """Emit the modem read mode."""
        return self._read_write_mode

    @read_write_mode.setter
    def read_write_mode(self, value: ReadWriteMode):
        """Set the modem read mode."""
        self._read_write_mode = ReadWriteMode(value)

    async def async_load(self, *args, refresh: bool = False, **kwargs):
        """Load the All-Link Database."""

        if self._read_manager is None:
            return None

        waited = self._load_lock.locked()
        async with self._load_lock, self._write_lock:
            if waited and not refresh and self._status == ALDBStatus.LOADED:
                return self._status
            pending = dict(self._dirty_records)
            previous_records = dict(self._records)
            previous_status = self._status
            previous_mem_addr = self._mem_addr
            status = await self._async_load()
            if status == ALDBStatus.LOADED:
                # Standard mode finds a link by its content, so its slot may move
                if self._read_write_mode == ReadWriteMode.EEPROM:
                    self._drop_outdated_changes(pending, previous_records)
            # A read that dies partway must not replace the last good set
            elif previous_records:
                pending = self._dirty_records
                self.load_saved_records(
                    previous_status, previous_records, previous_mem_addr
                )
                self._dirty_records = pending
            return self._status

    async def _async_load(self):
        """Load the All-Link Database without reentrancy protection."""
        self._update_status(ALDBStatus.LOADING)
        # See if we can use EEPROM reads
        if self._read_write_mode == ReadWriteMode.UNKNOWN:
            top_of_mem = await self._read_manager.async_confirm_eeprom_read()
            if top_of_mem:
                self._mem_addr = top_of_mem
                self._read_write_mode = ReadWriteMode.EEPROM
            else:
                self._read_write_mode = ReadWriteMode.STANDARD

        _LOGGER.debug("Loading the modem ALDB: %s", self._read_write_mode)
        if self._read_write_mode == ReadWriteMode.EEPROM:
            await self._async_load_eeprom()
        else:
            await self._async_load_standard()
        self.set_load_status()

        return self._status

    async def async_find_records(self, address: Address, group: int):
        """Find an All-Link record in the Modem ALDB."""
        async for rec in self._read_manager.async_find(address, group):
            yield rec

    async def async_read_record(self, mem_addr):
        """Read from EEPROM."""
        return await self._read_manager.async_read_record(mem_addr=mem_addr)

    async def _async_write(self, pending, force) -> Tuple[int, int]:
        """Write the pending records to the modem.

        A link that the modem lost during a delete counts as a failed change.
        """
        if self._read_write_mode == ReadWriteMode.STANDARD:
            # A new link can have the address of a change that failed before
            self._move_pending_changes()
        try:
            success, failed = await super()._async_write(pending, force)
        finally:
            lost = self._keep_lost_links()
        return success, failed + lost

    def drop_overwritten(self, link):
        """Drop a link from the list that the modem has replaced with another one."""
        copies = [
            rec for _, rec in self.items() if rec.is_in_use and rec.is_same_link(link)
        ]
        if not copies:
            return
        # If a change of this link is pending, it must not delete the copy that is left
        pending = [change.changed_from for change in self._dirty_records.values()]
        dropped = next(
            (rec for rec in copies if any(rec is old_rec for old_rec in pending)),
            copies[0],
        )
        dropped.overwritten = True
        self._records.pop(dropped.mem_addr)
        self._notify_change(dropped, force_delete=True)

    def _move_pending_changes(self):
        """Move the pending changes to the new memory addresses of their links.

        In standard mode the address is only the position in the list, so it can
        belong to another link after a load.
        """
        changes, self._dirty_records = self._dirty_records, {}
        links = [rec for rec in self._records.values() if rec.is_in_use]
        homeless = []
        for mem_addr, change in changes.items():
            if mem_addr <= 0:
                self._dirty_records[mem_addr] = change
                continue
            old_rec = change.changed_from or change
            found = [rec for rec in links if rec.is_same_link(old_rec)]
            if not found or old_rec.overwritten:
                homeless.append(change)
                continue
            links = [rec for rec in links if rec is not found[0]]
            if change.changed_from:
                change.changed_from = found[0]
            change.mem_addr = found[0].mem_addr
            self._dirty_records[change.mem_addr] = change

        for change in homeless:
            old_rec = change.changed_from or change
            other = self._records.get(change.mem_addr)
            # A link that got new data keeps its place
            is_free = (
                not other
                or not other.is_in_use
                or (other.is_same_slot(old_rec) and not old_rec.overwritten)
            )
            if not is_free or change.mem_addr in self._dirty_records:
                change.mem_addr = self._unused_mem_addr()
            self._dirty_records[change.mem_addr] = change

    def _unused_mem_addr(self) -> int:
        """Return a memory address below all links and pending changes."""
        used = [self._mem_addr + 8, *self._records, *self._dirty_records]
        return min(addr for addr in used if addr > 0) - 8

    def _keep_lost_links(self) -> int:
        """Make the links that the modem lost pending changes and count them."""
        lost_links = self._write_manager.lost_links
        self._write_manager.lost_links = []
        count = 0
        for link in lost_links:
            for mem_addr, rec in self.items():
                if rec.is_in_use and rec.is_exact_match(link):
                    self._records.pop(mem_addr)
                    self._notify_change(rec, force_delete=True)
                    break
            # A pending change of the same link must not be undone
            if any(
                link in (change, change.changed_from)
                for change in self._dirty_records.values()
            ):
                continue
            link.mem_addr = self._unused_mem_addr()
            self._dirty_records[link.mem_addr] = link
            count += 1
        return count

    async def _async_load_standard(self):
        """Load using get first and get next methods."""
        next_mem_addr = self.first_mem_addr
        self._records = {}
        async for rec in self._read_manager.async_load_standard():
            rec.mem_addr = next_mem_addr
            self._records[next_mem_addr] = rec
            self._notify_change(rec)
            next_mem_addr -= 8
        self._move_pending_changes()

    async def _async_load_eeprom(self):
        """Load using EEPROM read method."""
        _LOGGER.debug("Loading from EEPROM")
        self._records = {}
        missed = []
        found_hwm = False
        mem_addr = self.first_mem_addr

        while mem_addr > 0 and len(missed) < MAX_MISSED_RECORDS:
            record = await self._read_manager.async_read_record(mem_addr)
            if record is None:
                missed.append(mem_addr)
            else:
                self._records[mem_addr] = record
                self._notify_change(record)
                if record.is_high_water_mark:
                    found_hwm = True
                    break
            mem_addr -= 8

        for mem_addr in list(missed):
            record = await self._read_manager.async_read_record(mem_addr)
            if record is None:
                continue
            missed.remove(mem_addr)
            self._records[mem_addr] = record
            self._notify_change(record)

        if found_hwm and not missed:
            return

        _LOGGER.warning(
            "Modem %s ALDB is incomplete: %s",
            self._address,
            ", ".join(f"0x{addr:04x}" for addr in missed) or "no high water mark found",
        )

    def _is_loaded(self):
        """Calculate the AlDB load status."""
        if self._read_write_mode == ReadWriteMode.STANDARD:
            return ALDBStatus.LOADED
        return super()._is_loaded()
