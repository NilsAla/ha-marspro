"""Fan platform for Mars Pro integration."""
import logging
from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .const import DOMAIN, ACTUATORS_IHUB10, ACTUATORS_CB43, DEVICE_IHUB10, DEVICE_CB43
import math

from .actuators import async_set_config_field, async_update_config_object, is_auto
from .climate_config import MODE_NAMES, config_file

# The vendor app limits the inline blower's speed range in environmental mode
# to 25-100 % (iClint/MarsHydroAPIDocs).
BLOWER_MIN_AUTO = 25

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro fans."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        ptype = dev["productType"]
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        actuators = ACTUATORS_IHUB10 if ptype == DEVICE_IHUB10 else ACTUATORS_CB43
        for act_name, (domain, label) in actuators.items():
            if domain == "fan":
                entities.append(MarsProFan(state, dev, act_name, label))

    async_add_entities(entities)


class MarsProFan(FanEntity):
    """Fan (inline blower, oscillating)."""

    # TURN_ON / TURN_OFF are advertised because the service calls are refused
    # by Home Assistant otherwise, even though the methods below exist: a
    # `fan.turn_on` on this entity used to raise "does not support action
    # fan.turn_on" and aborted the calling automation mid-way (any post-outage
    # resync sequence died there, leaving lights and blower unrestored).
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._actuator = actuator
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_fan"
        self._attr_name = f"{device_info['name']} {label}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        return bool(act.get("on", 0))

    @property
    def _levels(self) -> int:
        """The oscillating fan has 10 speed steps; the inline blower runs 0-100 %."""
        return 10 if self._actuator == "fan" else 100

    @property
    def percentage(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        level = int(act.get("level", 0))
        # Steps 1-10 are shown as 10-100 % (step 5 = 50 %), not as "5 %".
        return level * 100 // self._levels

    @property
    def speed_count(self):
        return self._levels

    @property
    def extra_state_attributes(self):
        obj = (config_file(self._state, self._serial).get("device") or {}).get(self._actuator) or {}
        attrs = {"mode": MODE_NAMES.get(obj.get("modeType"), "manual" if obj else None)}
        if self._actuator == "fan":
            attrs["level"] = self.percentage // 10 if self.percentage is not None else None
        if "maxSpeed" in obj:
            attrs["max_speed"] = obj["maxSpeed"]
        if "minSpeed" in obj:
            attrs["min_speed"] = obj["minSpeed"]
        return attrs

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    def _to_level(self, percentage: int) -> int:
        if self._levels == 10:
            return max(1, min(10, math.ceil(percentage / 10)))
        return max(0, min(100, int(round(percentage))))

    async def _async_write_speed(self, level: int) -> None:
        """Write the speed into the field the active mode actually uses.

        In a program (timer/cycle/environment) the device runs at ``maxSpeed`` —
        that is what the controller's own speed setting changes while the
        program keeps running. In manual mode it runs at ``mLevel``.
        """
        def mutate(obj: dict):
            if is_auto(obj):
                if self._actuator == "blower":
                    level_auto = max(BLOWER_MIN_AUTO, level)
                    if obj.get("minSpeed") is not None and obj["minSpeed"] > level_auto:
                        obj["minSpeed"] = level_auto
                    obj["maxSpeed"] = level_auto
                else:
                    obj["maxSpeed"] = level
            else:
                obj["mOnOff"] = 1
                obj["mLevel"] = level
            return True

        await async_update_config_object(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator], mutate,
        )

    async def async_turn_on(self, percentage=None, preset_mode=None, **kwargs):
        """Switch on and, when given, apply the speed.

        ``preset_mode`` is accepted but ignored (no preset is advertised). The
        signature MUST take ``(percentage, preset_mode)`` **positionally**: that
        is how Home Assistant's ``fan.turn_on`` service calls the entity.
        """
        if percentage is not None:
            await self._async_write_speed(self._to_level(percentage))
            return

        def mutate(obj: dict):
            if is_auto(obj):
                return False  # a running program decides when it is on
            obj["mOnOff"] = 1
            obj["mLevel"] = obj.get("mLevel") or (5 if self._levels == 10 else 50)
            return True

        await async_update_config_object(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator], mutate,
        )

    async def async_turn_off(self, **kwargs):
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mLevel": 0},
            drop=("mOnOff",),
        )

    async def async_set_percentage(self, percentage: int):
        if percentage == 0:
            await self.async_turn_off()
            return
        await self._async_write_speed(self._to_level(percentage))
