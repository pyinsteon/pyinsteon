"""Dimmable Lighting Control Devices (CATEGORY 0x01)."""

from ..config import ON_LEVEL, RESUME_DIM_ON
from ..constants import DeviceCategory
from ..default_link import DefaultLink
from ..events import OFF_EVENT, OFF_FAST_EVENT, ON_EVENT, ON_FAST_EVENT, Event
from ..groups import DIMMABLE_LIGHT
from ..groups.on_level import OnLevel
from ..managers.on_level_manager import OnLevelManager
from ..managers.status_manager import StatusManager
from .device_base import Device
from .device_commands import STATUS_COMMAND

ON_LEVEL_MANAGER = "on_level_manager"


class VariableControllerBase(Device):
    """Variable state value controller device."""

    def __init__(
        self,
        address,
        cat,
        subcat,
        firmware=0x00,
        description="",
        model="",
        buttons=None,
    ):
        """Init the VariableControllerBase class."""
        self._buttons = {1: (DIMMABLE_LIGHT, 0)} if buttons is None else buttons
        super().__init__(address, cat, subcat, firmware, description, model)

    def _register_default_links(self):
        """Register default links.

        Default links:
            is_controller group dev_data1 dev_data2 dev_data3 modem_data1 modem_data2 modem_data3

        """
        super()._register_default_links()
        for group in self._buttons:
            link = DefaultLink(
                is_controller=True,
                group=group,
                dev_data1=255,
                dev_data2=28,
                dev_data3=group,
                modem_data1=0,
                modem_data2=0,
                modem_data3=0,
            )
            self._default_links.append(link)

    def _register_handlers_and_managers(self):
        super()._register_handlers_and_managers()
        self._managers[STATUS_COMMAND] = StatusManager(self._address)
        for group in self._buttons:
            if self._managers.get(group) is None:
                self._managers[group] = {}
            is_load = (
                group == 1 and self.cat == DeviceCategory.DIMMABLE_LIGHTING_CONTROL
            )
            self._managers[group][ON_LEVEL_MANAGER] = OnLevelManager(
                self._address,
                group,
                get_local_level=self._local_on_level if is_load else None,
            )

    def _local_on_level(self):
        """Read the paddle preset at broadcast time, after settings may have loaded."""
        resume = self._operating_flags.get(RESUME_DIM_ON)
        if not self._groups[1].is_dimmable or (resume and resume.value):
            return None
        preset = self._properties.get(ON_LEVEL)
        if not preset or not preset.is_loaded:
            return None
        # Tapping on while already at the preset brightens to full, and the
        # dimmer sends the same ON without a level.
        if preset.value and self._groups[1].value == preset.value:
            return None
        return preset.value

    def _register_groups(self):
        super()._register_groups()
        for group in self._buttons:
            name = self._buttons[group][0]
            status_type = self._buttons[group][1]
            self._groups[group] = OnLevel(
                name=name, address=self._address, group=group, status_type=status_type
            )

    def _register_events(self):
        super()._register_events()
        for group in self._buttons:
            if self._events.get(group) is None:
                self._events[group] = {}
            button = self._buttons[group][0]
            self._events[group][ON_EVENT] = Event(
                ON_EVENT, self._address, group, button
            )
            self._events[group][OFF_EVENT] = Event(
                OFF_EVENT, self._address, group, button
            )
            self._events[group][ON_FAST_EVENT] = Event(
                ON_FAST_EVENT, self._address, group, button
            )
            self._events[group][OFF_FAST_EVENT] = Event(
                OFF_FAST_EVENT, self._address, group, button
            )

    def _subscribe_to_handelers_and_managers(self):
        super()._subscribe_to_handelers_and_managers()
        self._managers[STATUS_COMMAND].add_status_type(
            status_type=0, callback_function=self._handle_status
        )
        for group in self._buttons:
            state = self._groups[group]
            self._managers[group][ON_LEVEL_MANAGER].subscribe(state.set_value)

            event = self._events[group][ON_EVENT]
            self._managers[group][ON_LEVEL_MANAGER].subscribe_on(event.trigger)

            event = self._events[group][OFF_EVENT]
            self._managers[group][ON_LEVEL_MANAGER].subscribe_off(event.trigger)

            event = self._events[group][ON_FAST_EVENT]
            self._managers[group][ON_LEVEL_MANAGER].subscribe_on_fast(event.trigger)

            event = self._events[group][OFF_FAST_EVENT]
            self._managers[group][ON_LEVEL_MANAGER].subscribe_off_fast(event.trigger)

    def _handle_status(self, db_version, status):
        """Set the status of the dimmable_switch state."""
        self._groups[1].value = status
