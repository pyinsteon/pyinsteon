"""Insteon Modem ALDB Read Manager."""

import asyncio
from collections import Counter
import logging

import async_timeout

from .. import pub
from ..address import Address
from ..aldb.aldb_record import ALDBRecord
from ..constants import ManageAllLinkRecordAction, ResponseStatus
from ..handlers.all_link_record_response import AllLinkRecordResponseHandler
from ..handlers.get_first_all_link_record import GetFirstAllLinkRecordHandler
from ..handlers.get_next_all_link_record import GetNextAllLinkRecordHandler
from ..handlers.manage_all_link_record import ManageAllLinkRecordCommand
from ..handlers.read_eeprom import ReadEepromHandler
from ..handlers.read_eeprom_response import ReadEepromResponseHandler
from ..topics import ALL_LINK_RECORD_RESPONSE

_LOGGER = logging.getLogger(__name__)
TIMEOUT = 2
RETRIES = 3
RETRY_WAIT = 0.5


def _content(record):
    """Return all that the modem stores about a link."""
    return (
        record.is_controller,
        record.group,
        record.target,
        record.data1,
        record.data2,
        record.data3,
    )


def _add_missing(records, found):
    """Insert the links that only `found` has, in the order of the modem."""
    missing = Counter(map(_content, found)) - Counter(map(_content, records))
    position = 0
    for record in found:
        link = _content(record)
        if missing[link]:
            missing[link] -= 1
            records.insert(position, record)
            position += 1
        else:
            later = [_content(rec) for rec in records[position:]]
            if link in later:
                position += later.index(link) + 1


class ImReadManager:
    """Insteon Modem ALDB Read Manager."""

    def __init__(self, aldb):
        """Init the ImReadManager class."""
        self._aldb = aldb
        self._get_first_handler = GetFirstAllLinkRecordHandler()
        self._get_next_handler = GetNextAllLinkRecordHandler()
        self._find_cmd = ManageAllLinkRecordCommand()
        mgr = pub.getDefaultTopicMgr()
        topic = mgr.getTopic(ALL_LINK_RECORD_RESPONSE, okIfNone=True)
        if not topic:
            self._receive_record_handler = AllLinkRecordResponseHandler()
            self._receive_record_handler.subscribe(self._receive_record)
            self._receive_eeprom_record_handler = ReadEepromResponseHandler()
            self._receive_eeprom_record_handler.subscribe(self._receive_eeprom_record)
        self._load_lock = asyncio.Lock()
        self._record_queue = asyncio.Queue()

    async def async_load_standard(self):
        """Load the Insteon Modem ALDB using standard method.

        Raises `TimeoutError` after the last record if the list is not complete.
        """
        records = []
        for _ in range(RETRIES):
            found, count = await self._async_read_links()
            if len(found) != count:
                # Another read rarely misses the same link
                _add_missing(records, found)
                found = records
            if len(found) == count:
                for record in found:
                    yield record
                return
        for record in records:
            yield record
        raise asyncio.TimeoutError("the modem did not send all links")

    async def _async_read_links(self):
        """Read the links once.

        Returns the links that arrived and the number of links that the modem has, or
        `None` if that is not known.
        """
        self._clear_read_queue()
        records = []
        count = 0
        missed = 0
        handler = self._get_first_handler
        retries = RETRIES
        while retries:
            response = await handler.async_send()
            _LOGGER.debug("Get link response: %s", response)
            if response == ResponseStatus.DEVICE_UNRESPONSIVE:
                return records, None
            if response != ResponseStatus.SUCCESS:
                retries -= 1
                continue
            # The modem goes on to the next link also if this one arrives late or never
            count += 1
            handler = self._get_next_handler
            retries = RETRIES
            record = await self._async_next_queued()
            if record:
                records.append(record)
                missed = 0
                continue
            missed += 1
            if missed == RETRIES:
                return records, None

        while len(records) < count or not self._record_queue.empty():
            record = await self._async_next_queued()
            if not record:
                break
            records.append(record)
        return records, count

    async def _async_next_queued(self):
        """Return the next record or `None` if there is none in time."""
        try:
            async with async_timeout.timeout(TIMEOUT):
                return await self._record_queue.get()
        except asyncio.TimeoutError:
            return None

    async def async_get_first_all_link_record(self):
        """Get the first All-Link database record."""
        self._clear_read_queue()
        retries = 3
        response = None
        while retries and response != ResponseStatus.SUCCESS:
            response = await self._get_first_handler.async_send()
            _LOGGER.debug("Get First Response: %s", response)
            retries -= 1

        if response == ResponseStatus.SUCCESS:
            return await self._async_next_queued()
        return None

    async def async_find(self, target, group):
        """Find one or more ALDB records."""
        self._clear_read_queue()
        record = await self._find_first_record(target=target, group=group)
        if record:
            yield record
        else:
            return
        async for record in self._find_next_records(target=target, group=group):
            yield record

    async def async_read_record(self, mem_addr: int) -> ALDBRecord:
        """Read from EEPROM."""
        self._clear_read_queue()
        cmd = ReadEepromHandler()
        for attempt in range(RETRIES):
            response = await cmd.async_send(mem_addr=mem_addr)
            if response == ResponseStatus.SUCCESS:
                record = await self._async_next_record(mem_addr)
                if record:
                    return record
            if attempt < RETRIES - 1:
                await asyncio.sleep(RETRY_WAIT)
        return None

    async def _async_next_record(self, mem_addr: int) -> ALDBRecord:
        """Return the queued record for mem_addr, discarding any other."""
        try:
            async with async_timeout.timeout(TIMEOUT):
                while True:
                    record = await self._record_queue.get()
                    if record.mem_addr == mem_addr:
                        return record
                    _LOGGER.debug(
                        "Modem read of 0x%04x answered with 0x%04x",
                        mem_addr,
                        record.mem_addr,
                    )
        except asyncio.TimeoutError:
            return None

    async def async_confirm_eeprom_read(self) -> int:
        """Confirm the first memory address is readable with an EEPROM read.

        Utilizes "get first aldb record" and "read eeprom" read methods to confirm
        the EEPROM method returns the same record as the standard modem read method.

        """
        mem_addrs = [0x1FFF, 0x3FFF]
        if self._aldb.first_mem_addr in mem_addrs:
            mem_addrs.remove(self._aldb.first_mem_addr)
        # Make the default memory address the first one we check
        mem_addrs.insert(0, self._aldb.first_mem_addr)

        self._clear_read_queue()
        async with self._load_lock:
            first_record = await self.async_get_first_all_link_record()
            eeprom_record = None
            for mem_addr in mem_addrs:
                eeprom_record = await self.async_read_record(mem_addr)
                if eeprom_record:
                    break

            if eeprom_record is None:
                return 0

            if first_record is None:
                # A high water mark with no first record means the ALDB is empty
                return eeprom_record.mem_addr if eeprom_record.is_high_water_mark else 0

            if first_record.is_exact_match(eeprom_record):
                return eeprom_record.mem_addr

            return 0

    async def _find_first_record(self, target, group):
        """Find the records in the background."""
        retries = 3
        response = None
        while retries and response != ResponseStatus.SUCCESS:
            response = await self._find_cmd.async_send(
                action=ManageAllLinkRecordAction.FIND_FIRST,
                controller=False,
                group=group,
                target=Address(target),
                data1=0,
                data2=0,
                data3=0,
                in_use=True,
                high_water_mark=False,
                bit5=0,
                bit4=0,
            )
            if response == ResponseStatus.SUCCESS:
                try:
                    async with async_timeout.timeout(TIMEOUT):
                        return await self._record_queue.get()
                except asyncio.TimeoutError:
                    pass
            retries -= 1

    def _receive_record(
        self,
        in_use: bool,
        high_water_mark: bool,
        controller: bool,
        group: int,
        target: Address,
        data1: int,
        data2: int,
        data3: int,
        bit5: bool,
        bit4: bool,
    ):
        """Receive a record and load into the ALDB."""
        record = ALDBRecord(
            memory=0,
            controller=controller,
            group=group,
            target=target,
            data1=data1,
            data2=data2,
            data3=data3,
            in_use=in_use,
            high_water_mark=high_water_mark,
            bit5=bit5,
            bit4=bit4,
        )
        self._record_queue.put_nowait(record)

    def _receive_eeprom_record(
        self,
        mem_addr: int,
        in_use: bool,
        high_water_mark: bool,
        controller: bool,
        group: int,
        target: Address,
        data1: int,
        data2: int,
        data3: int,
        bit5: bool,
        bit4: bool,
    ):
        """Receive an ALDB record from an EEPROM read."""
        record = ALDBRecord(
            memory=mem_addr,
            controller=controller,
            group=group,
            target=target,
            data1=data1,
            data2=data2,
            data3=data3,
            in_use=in_use,
            high_water_mark=high_water_mark,
            bit5=bit5,
            bit4=bit4,
        )
        self._record_queue.put_nowait(record)

    async def _find_next_records(self, target, group):
        """Find the next ALDB records."""
        response = ResponseStatus.FAILURE
        retries = 3
        unsent = 50
        while retries and unsent:
            response = await self._find_cmd.async_send(
                action=ManageAllLinkRecordAction.FIND_NEXT,
                controller=False,
                group=group,
                target=Address(target),
                data1=0,
                data2=0,
                data3=0,
                in_use=True,
                high_water_mark=False,
                bit5=0,
                bit4=0,
            )
            if response == ResponseStatus.SUCCESS:
                try:
                    async with async_timeout.timeout(TIMEOUT):
                        yield await self._record_queue.get()
                except asyncio.TimeoutError:
                    retries -= 1
                else:
                    retries = 3
                    unsent = 50
            elif response == ResponseStatus.UNSENT:
                unsent -= 1
            else:
                retries -= 1

        yield None

    def _clear_read_queue(self):
        """Clear the read queue of old records."""

        while not self._record_queue.empty():
            self._record_queue.get_nowait()
