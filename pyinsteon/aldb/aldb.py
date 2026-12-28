"""Insteon All-Link Database.

The All-Link database contains database records that represent links to other
Insteon devices that either respond to or control the current device.
"""

import asyncio
from copy import copy
from functools import partial
import logging
import time
from typing import Tuple

from ..constants import ALDBStatus, EngineVersion, ReadWriteMode
from ..handlers.to_device.get_aldb_delta import GetALDBDeltaCommand
from ..managers.aldb_read_manager import ALDBReadManager
from ..managers.device_health import get_health
from .aldb_base import HWM_RECORD, ALDBBase
from .aldb_record import new_aldb_record_from_existing

_LOGGER = logging.getLogger(__name__)

MAX_CONSECUTIVE_ERASED = 8


class ALDB(ALDBBase):
    """All-Link Database for a device."""

    def __init__(
        self,
        address,
        version=EngineVersion.UNKNOWN,
        mem_addr=0x0FFF,
    ):
        """Init the ALDB class."""
        super().__init__(address=address, version=version, mem_addr=mem_addr)
        self._delta_command = GetALDBDeltaCommand(self._address)
        # The change counter of the device that belongs to the loaded records
        self._delta = None
        # A device can start again at 0 after a power loss, so 0 proves nothing
        self._trust_zero = False
        self._top_mem_addr = mem_addr
        self._read_manager = ALDBReadManager(self._address, self._mem_addr)

    # pylint: disable=arguments-differ
    async def async_load(
        self, mem_addr: int = 0x00, num_recs: int = 0x00, refresh: bool = False
    ):
        """Load the All-Link Database."""
        waited = self._load_lock.locked()
        async with self._load_lock, self._write_lock:
            # A background load that lands behind a finished one is redundant.
            # A refresh is not; the caller asked for a fresh read.
            if waited and not refresh and self._status == ALDBStatus.LOADED:
                return self._status
            pending = dict(self._dirty_records)
            previous_records = dict(self._records)
            previous_status = self._status
            previous_mem_addr = self._mem_addr
            # Without a refresh, records from an earlier read can stay
            all_new = refresh or not previous_records
            delta = None
            if refresh or (
                all_new and get_health(self._address).can_attempt_maintenance()
            ):
                # Asked before the read, so that a change during the read is noticed
                delta = await self._async_read_delta()
            status = None
            try:
                status = await self._async_load(
                    mem_addr=mem_addr, num_recs=num_recs, refresh=refresh
                )
            finally:
                # The status is None if the load was cancelled
                if status == ALDBStatus.LOADED:
                    self._drop_outdated_changes(pending, previous_records)
                    if all_new:
                        self._delta = delta
                # A refresh that dies partway must not replace the last good set
                elif previous_records and (
                    refresh or (status is None and previous_status == ALDBStatus.LOADED)
                ):
                    pending = self._dirty_records
                    self.load_saved_records(
                        previous_status, previous_records, previous_mem_addr
                    )
                    self._dirty_records = pending
                elif status is None:
                    self.set_load_status()
            return self._status

    async def _async_reload(self) -> bool:
        """Read the list again and replace the old one when the new one is complete.

        Others can use the list while a write reloads it, so they must not see a
        part of it.
        """
        # pylint: disable=protected-access
        loader = copy(self)
        loader._records = {}
        loader._dirty_records = {}
        loader._failed_records = {}
        loader._dropped_records = {}
        # Status and link changes are announced for the address, not for the copy
        loader._update_status = partial(setattr, loader, "_status")
        loader._notify_change = lambda *args, **kwargs: None
        if await loader._async_load(refresh=True) != ALDBStatus.LOADED:
            return False
        pending = self._dirty_records
        previous_records = self._records
        self.load_saved_records(loader.status, loader._records)
        self._dirty_records = pending
        self._read_write_mode = loader.read_write_mode
        # Changes made during the reload are based on the old list as well
        self._drop_outdated_changes(dict(pending), previous_records)
        return True

    async def _async_read_delta(self):
        """Return the change counter of the device or None if there is none."""
        # Reading a list byte by byte takes too long to do it before a write
        if self._read_write_mode == ReadWriteMode.PEEK_POKE:
            return None
        return await self._delta_command.async_send()

    async def _async_write(self, pending, force) -> Tuple[int, int]:
        """Write the pending records, but reload first if the device changed."""
        delta = None
        if self._still_pending(pending) and self.is_loaded and not force:
            delta = await self._async_read_delta()
        if delta is None:
            return await super()._async_write(pending, force)

        if delta != self._delta or (delta == 0 and not self._trust_zero):
            if await self._async_reload():
                self._delta = delta
            elif self._delta not in (None, delta):
                _LOGGER.warning(
                    "Did not write the ALDB of %s: it changed in the device and could not be read. Load the links of the device again before you write",
                    self._address,
                )
                self._failed_records = self._still_pending(pending)
                return 0, len(self._failed_records)
            else:
                self._delta = None

        previous_records = dict(self._records)
        success, failed = await super()._async_write(pending, force)
        if not failed and self._delta == delta:
            await self._async_update_delta(previous_records)
        return success, failed

    async def _async_update_delta(self, previous_records):
        """Update the change counter after a write."""
        written = [
            rec
            for mem_addr, rec in self._records.items()
            if not rec.is_high_water_mark
            and not rec.is_exact_match(previous_records.get(mem_addr))
        ]
        # A device that just lost its last link to the modem may not answer anymore
        linked = {rec.target for rec in self.find(in_use=True)}
        if not any(rec.target in linked for rec in written):
            return
        delta = await self._async_read_delta()
        if delta is None:
            return
        # The number of a device that does not count stays the same
        self._trust_zero = delta == self._delta == 0
        # Any other number can hide a change by someone else
        if delta not in (self._delta, (self._delta + len(written)) & 0xFF):
            delta = None
        self._delta = delta

    def _still_pending(self, pending):
        """Return the changes that were not cleared, replaced or written since."""
        return {
            addr: rec
            for addr, rec in pending.items()
            if self._dirty_records.get(addr) is rec
        }

    async def _async_load(
        self, mem_addr: int = 0x00, num_recs: int = 0x00, refresh: bool = False
    ):
        """Load the All-Link Database without reentrancy protection."""
        health = get_health(self._address)
        if not refresh and not health.can_attempt_maintenance():
            _LOGGER.info(
                "Deferring ALDB load of %s: device unreachable, next attempt in %ds",
                self._address,
                max(0, int(health.next_maintenance - time.monotonic())),
            )
            return self._status
        _LOGGER.debug("Loading the ALDB async")
        self._update_status(ALDBStatus.LOADING)
        # Drop phantom records above the first record address. Erased 0xFF
        # cells from i3 devices were saved there by prior versions.
        self._mem_addr = min(self._mem_addr, self._top_mem_addr)
        for phantom_addr in [addr for addr in self._records if addr > self._mem_addr]:
            self._records.pop(phantom_addr)
        if refresh:
            # Failed changes were reported to the caller, the others are not sent yet
            pending = {}
            for addr, rec in self._dirty_records.items():
                if self._failed_records.get(addr) is rec:
                    self._dropped_records[addr] = rec
                else:
                    pending[addr] = rec
            self.clear()
            self._dirty_records = pending
        else:
            # Pop any unused records to make sure we query them
            unused = list(self.find(in_use=False))
            for rec in unused:
                self._records.pop(rec.mem_addr)

        if self._read_write_mode == ReadWriteMode.UNKNOWN:
            mode = ReadWriteMode.STANDARD
        else:
            mode = self._read_write_mode

        if self._mem_addr not in self._records:
            # Query the first record
            try:
                async for rec in self._read_manager.async_read(
                    mem_addr=0, num_recs=1, read_write_mode=mode
                ):
                    # A lower one can be a late record of a cancelled load
                    if self._mem_addr < rec.mem_addr <= self._top_mem_addr:
                        self._mem_addr = rec.mem_addr
                    self._add_record(rec)
            finally:
                await self._read_manager.async_stop()

        try:
            async for rec in self._read_manager.async_read(
                mem_addr=mem_addr,
                num_recs=num_recs,
                read_write_mode=mode,
            ):
                self._add_record(rec)
                await asyncio.sleep(0.1)
                if self._read_write_mode == ReadWriteMode.UNKNOWN:
                    self._read_write_mode = mode
                if self._is_loaded():
                    break
        finally:
            await self._read_manager.async_stop()

        if self._records and self._mem_addr not in self._records:
            # The device is silent now, so its answer is where the list starts
            async for rec in self._read_manager.async_read(
                mem_addr=0, num_recs=1, read_write_mode=mode
            ):
                if max(self._records) <= rec.mem_addr <= self._top_mem_addr:
                    self._mem_addr = rec.mem_addr
                self._add_record(rec)

        ended_in_erased_run = False
        if not self._is_loaded() and self._records:
            # Loading all records did not work so now we read individual missing
            # records. i3 devices erase deleted cells back to 0xFF rather than
            # clearing the in-use flag, so an erased cell mid-database is a
            # deleted slot. A single erased reply proves nothing, a garbled
            # response looks the same. Only a run of consecutive erased
            # cells ends the database; a silent cell just ends this attempt.
            consecutive_erased = 0
            next_record = self._calc_next_record()
            while next_record:
                got_record = False
                async for rec in self._read_manager.async_read(
                    mem_addr=next_record, num_recs=1
                ):
                    got_record = self._add_record(rec) or got_record
                if got_record:
                    consecutive_erased = 0
                elif self._read_manager.hit_erased:
                    consecutive_erased += 1
                    self._add_record(self._deleted_record(next_record))
                    if consecutive_erased >= MAX_CONSECUTIVE_ERASED:
                        ended_in_erased_run = True
                        break
                else:
                    # The ALDB did not return the requested record so stop
                    break
                next_record = self._calc_next_record()

        if ended_in_erased_run and not self._is_loaded():
            self._close_erased_aldb()

        if (
            not self._records
            and self._read_write_mode == ReadWriteMode.STANDARD
            and self._version == EngineVersion.I1
            and health.can_attempt_maintenance()
        ):
            # Peek reads are a last resort for confirmed i1 devices only. A
            # device that is simply not answering must not be walked one
            # byte at a time.
            self._read_write_mode = ReadWriteMode.PEEK_POKE
            return await self._async_load(
                mem_addr=mem_addr, num_recs=num_recs, refresh=refresh
            )

        self.set_load_status()
        if self._status == ALDBStatus.LOADED:
            get_health(self._address).record_success()

        return self._status

    def _deleted_record(self, mem_addr):
        """Return a record representing an erased (deleted) i3 cell."""
        return new_aldb_record_from_existing(
            HWM_RECORD, mem_addr=mem_addr, high_water_mark=False
        )

    def _close_erased_aldb(self):
        """Terminate a database that ends in erased 0xFF cells.

        i3 devices have no 0x00 high water mark record; the database ends at
        the first erased cell. Synthesize a high water mark there so the
        database can reach loaded status.
        """
        addrs = sorted(self._records, reverse=True)
        if not addrs or addrs[0] != self._mem_addr:
            return
        for first, second in zip(addrs, addrs[1:]):
            if first - second != 8:
                return
        hwm_addr = addrs[-1] - 8
        _LOGGER.debug("Synthesizing high water mark at 0x%04X", hwm_addr)
        self._add_record(new_aldb_record_from_existing(HWM_RECORD, mem_addr=hwm_addr))

    def _add_record(self, record) -> bool:
        """Add a record to the record set."""
        _LOGGER.debug("Loading record: %s", str(record))
        # Make sure the records make sense
        if record.mem_addr > self._mem_addr:
            _LOGGER.debug("Record is above the first record: %s", str(record))
            return False
        if (
            self.high_water_mark_mem_addr
            and record.mem_addr < self.high_water_mark_mem_addr
        ):
            _LOGGER.debug("Record is after the HWM: %s", str(record))
            return False

        # If an existing record will be replaced notify of change
        old_record = self._records.get(record.mem_addr)

        # If the old rec is identical to the new rec, do nothing
        if old_record and record.is_exact_match(old_record):
            _LOGGER.debug("Record has not changed:")
            _LOGGER.debug("Old: %s", str(old_record))
            _LOGGER.debug("New: %s", str(record))
            return False

        if old_record and old_record.is_in_use:
            self._notify_change(self._records[record.mem_addr], force_delete=True)

        self._records[record.mem_addr] = record
        self._notify_change(record)
        return True

    def _calc_next_record(self) -> int:
        """Calculate the memory address of the next missing record."""
        if not self._records:
            return self._mem_addr
        last_addr = list(self)[-1]
        if last_addr == self._mem_addr:
            return last_addr - 8

        for mem_addr in range(self._mem_addr, last_addr - 8, -8):
            try:
                rec = self._records[mem_addr]
                if rec.is_high_water_mark:
                    return None
            except KeyError:
                return mem_addr

        return last_addr - 8
