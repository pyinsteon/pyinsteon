"""Test changes to links while the links of a device are loading."""

import asyncio

import async_timeout
import pytest

from pyinsteon.constants import ALDBStatus, ReadWriteMode, ResponseStatus
from pyinsteon.managers import scene_manager as scenes
from pyinsteon.managers.link_manager import async_unlink_devices
from pyinsteon.managers.scene_controller_manager import SceneControllerError

from tests.test_managers import test_scene_controllers
from tests.test_managers.test_scene_controllers import (
    CONTROLLERS,
    KEYPAD,
    LIGHT,
    LINKS,
    MODEM,
    OTHER,
    REMOTE,
    active,
    hand_link,
)
from tests.utils import async_case

# Share the scene controller tests' isolated devices fixture.
scene_devices = test_scene_controllers.scene_devices
OTHER_LINK = {"address": OTHER, "data1": 255, "data2": 28, "data3": 1}


class Load:
    """A refresh which has emptied the list and reads it when it is told to."""

    def __init__(self, device, fails=False):
        """Prepare the answers of the device."""
        self.aldb = device.aldb
        self.answer = asyncio.Event()
        self.records = sorted(
            self.aldb._records.values(), key=lambda rec: rec.mem_addr, reverse=True
        )
        if fails:
            self.records = []
            self.aldb.load_saved_records(ALDBStatus.EMPTY, {})
        self.aldb._read_write_mode = ReadWriteMode.STANDARD
        self.aldb._read_manager.async_read = self._async_read
        self.aldb._read_manager.async_load_standard = self._async_read

    async def _async_read(self, *args, **kwargs):
        await self.answer.wait()
        for rec in self.records:
            yield rec

    async def async_start(self):
        """Start the load and return when the list is empty."""
        # Battery devices load when they wake up
        load = getattr(self.aldb, "async_load_on_wake", self.aldb.async_load)
        self.task = asyncio.create_task(load(refresh=True))
        while self.aldb.status != ALDBStatus.LOADING:
            await asyncio.sleep(0)


async def async_change_during_load(change, *loads):
    """Run a change which starts while the loads are running."""
    for load in loads:
        await load.async_start()
    task = asyncio.create_task(change)
    await asyncio.sleep(0.05)
    for load in loads:
        load.answer.set()
    async with async_timeout.timeout(10):
        await asyncio.gather(*(load.task for load in loads))
        return await task


@async_case
async def test_unlink(scene_devices):
    """Unlinking removes the links of both devices."""
    devices = scene_devices()
    await hand_link(devices, KEYPAD, 3, LIGHT, 255, 28, 1)
    keypad, light = devices[KEYPAD], devices[LIGHT]
    result = await async_change_during_load(
        async_unlink_devices(keypad, light), Load(keypad), Load(light)
    )
    assert result == ResponseStatus.SUCCESS
    assert not active(keypad, target=LIGHT)
    assert not active(light, target=KEYPAD)


@async_case
async def test_unlink_second_device_starts_later(scene_devices):
    """A load of the second device can start while the first one is written."""
    devices = scene_devices()
    await hand_link(devices, KEYPAD, 3, LIGHT, 255, 28, 1)
    keypad, light = devices[KEYPAD], devices[LIGHT]
    load = Load(light)

    async def async_write(*args, **kwargs):
        await load.async_start()
        asyncio.get_running_loop().call_later(0.05, load.answer.set)
        return ResponseStatus.SUCCESS

    keypad.aldb._write_manager.async_write = async_write
    async with async_timeout.timeout(10):
        result = await async_unlink_devices(keypad, light)
        await load.task
    assert result == ResponseStatus.SUCCESS
    assert not active(light, target=KEYPAD)


@async_case
async def test_remove_device(scene_devices):
    """Removing a device removes the links of the device and of the modem."""
    devices = scene_devices()
    await scenes.async_add_or_update_scene(20, LINKS)
    light, modem = devices[LIGHT], devices.modem
    assert active(light, target=MODEM) and active(modem, target=LIGHT)
    await async_change_during_load(
        devices.async_remove_device(LIGHT), Load(light), Load(modem)
    )
    assert not active(light, target=MODEM)
    assert not active(modem, target=LIGHT)


@async_case
async def test_remove_all_references(scene_devices):
    """Removing a device removes its links from the other devices."""
    devices = scene_devices()
    await hand_link(devices, KEYPAD, 3, LIGHT, 255, 28, 1)
    await async_change_during_load(
        devices.async_remove_device(LIGHT, remove_all_refs=True), Load(devices[KEYPAD])
    )
    assert not active(devices[KEYPAD], target=LIGHT)


@async_case
async def test_change_scene(scene_devices):
    """A device which is no longer in the scene loses its link."""
    devices = scene_devices()
    await scenes.async_add_or_update_scene(20, LINKS)
    _, result = await async_change_during_load(
        scenes.async_add_or_update_scene(20, [OTHER_LINK]), Load(devices[LIGHT])
    )
    assert result == ResponseStatus.SUCCESS
    assert not active(devices[LIGHT], group=20)
    assert not active(devices.modem, group=20, target=LIGHT)
    assert len(active(devices[OTHER], group=20)) == 1


@async_case
async def test_delete_scene(scene_devices):
    """Deleting a scene removes the links of a device which is loading."""
    devices = scene_devices()
    await scenes.async_add_or_update_scene(20, LINKS)
    result = await async_change_during_load(
        scenes.async_delete_scene(20, None), Load(devices[LIGHT]), Load(devices.modem)
    )
    assert result == ResponseStatus.SUCCESS
    assert not active(devices[LIGHT], group=20)
    assert not active(devices.modem, group=20)


@async_case
async def test_remove_battery_device_from_scene(scene_devices):
    """The link of a battery device is marked for removal."""
    devices = scene_devices()
    remote = devices[REMOTE]
    await scenes.async_add_device_to_scene(REMOTE, 20, delay_write=True)
    await remote.aldb.async_write_on_wake()
    await devices.modem.aldb.async_write()
    await async_change_during_load(
        scenes.async_remove_device_from_scene(REMOTE, 20, delay_write=True),
        Load(remote),
        Load(devices.modem),
    )
    for device in (remote, devices.modem):
        assert [rec.is_in_use for rec in device.aldb.pending_changes.values()] == [
            False
        ]


@pytest.mark.parametrize("remove", (False, True))
@async_case
async def test_other_responders_stay(scene_devices, tmp_path, remove):
    """Changing one device of a device-controlled scene keeps the others."""
    devices = scene_devices()
    work_dir = str(tmp_path)
    links = [*LINKS, OTHER_LINK] if remove else LINKS
    await scenes.async_add_or_update_scene(20, links, "Test", work_dir, CONTROLLERS)
    if remove:
        change = scenes.async_remove_device_from_scene(OTHER, 20, work_dir=work_dir)
    else:
        change = scenes.async_add_device_to_scene(OTHER, 20, work_dir=work_dir)
    _, result = await async_change_during_load(change, Load(devices[LIGHT]))
    assert result == ResponseStatus.SUCCESS
    assert len(active(devices[LIGHT], group=20)) == 1
    assert len(active(devices[OTHER], group=20)) == (0 if remove else 1)


@async_case
async def test_import_scene(scene_devices, tmp_path):
    """Importing a scene finds all of its responders."""
    devices = scene_devices()
    for address in (LIGHT, OTHER):
        await hand_link(devices, KEYPAD, 3, address, 255, 28, 1)
    scene_num, result = await async_change_during_load(
        scenes.async_import_device_scene(
            [{"address": KEYPAD, "group": 3}], "Test", str(tmp_path)
        ),
        Load(devices[LIGHT]),
    )
    assert result == ResponseStatus.SUCCESS
    scene = await scenes.async_get_scene(scene_num, str(tmp_path))
    assert {LIGHT, OTHER} <= {address.id for address in scene["devices"]}


@async_case
async def test_failed_load_is_no_success(scene_devices):
    """A change does not report a success if links can be missing."""
    devices = scene_devices()
    keypad, light = devices[KEYPAD], devices[LIGHT]
    for change in (
        async_unlink_devices(light, keypad),
        async_unlink_devices(keypad, light),
        scenes.async_delete_scene(20, None),
    ):
        result = await async_change_during_load(change, Load(light, fails=True))
        assert result == ResponseStatus.FAILURE
    _, result = await async_change_during_load(
        scenes.async_add_or_update_scene(20, [OTHER_LINK]), Load(light, fails=True)
    )
    assert result == ResponseStatus.FAILURE


@async_case
async def test_failed_load_stops_device_controlled_scene(scene_devices, tmp_path):
    """A device-controlled scene is not saved without some of its links."""
    devices = scene_devices()
    with pytest.raises(SceneControllerError, match="Wait until"):
        await async_change_during_load(
            scenes.async_add_or_update_scene(
                20, LINKS, "Test", str(tmp_path), CONTROLLERS
            ),
            Load(devices[OTHER], fails=True),
        )
    assert not active(devices[LIGHT], group=20)


@async_case
async def test_next_load_is_no_success(scene_devices):
    """Loading all devices in turn empties the next list after the wait."""
    devices = scene_devices()
    await scenes.async_add_or_update_scene(20, [*LINKS, OTHER_LINK])
    first, second = Load(devices[LIGHT]), Load(devices[OTHER])

    async def async_load_all():
        await first.aldb.async_load(refresh=True)
        await second.aldb.async_load(refresh=True)

    load_all = asyncio.create_task(async_load_all())
    await asyncio.sleep(0.05)
    task = asyncio.create_task(scenes.async_delete_scene(20, None))
    await asyncio.sleep(0.05)
    first.answer.set()
    while second.aldb.status != ALDBStatus.LOADING:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    second.answer.set()
    async with async_timeout.timeout(10):
        assert await task == ResponseStatus.FAILURE
        await load_all


@async_case
async def test_only_running_loads_matter(scene_devices):
    """Other devices, cancelled loads and incomplete lists change nothing."""
    devices = scene_devices()
    await hand_link(devices, KEYPAD, 3, LIGHT, 255, 28, 1)
    silent, cancelled = Load(devices[OTHER]), Load(devices[REMOTE])
    await silent.async_start()
    await cancelled.async_start()
    cancelled.task.cancel()
    await asyncio.gather(cancelled.task, return_exceptions=True)
    async with async_timeout.timeout(1):
        for address, target in ((KEYPAD, LIGHT), (REMOTE, KEYPAD)):
            result = await async_unlink_devices(devices[address], devices[target])
            assert result == ResponseStatus.SUCCESS
    silent.answer.set()
    await silent.task
