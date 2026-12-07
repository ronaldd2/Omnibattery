"""Zinvolt cloud battery driver.

The public Zinvolt API provides socket power rather than battery-cell power.
Its socket reading is used as the battery's AC power estimate.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Literal, Optional

from aiohttp import ClientSession
from homeassistant.core import HomeAssistant

from zinvolt import ZinvoltClient
from zinvolt.exceptions import ZinvoltAuthenticationError, ZinvoltError
from zinvolt.models import GlobalSettings, SmartMode

from .base import (
    BatteryDriver,
    DriverCapabilities,
    DriverContext,
    DriverTraits,
    InverterStatus,
    ReadGroup,
    ReconcileState,
    SetpointResult,
    TelemetrySnapshot,
)
from .zinvolt_flow import ZINVOLT_SETUP

_LOGGER = logging.getLogger(__name__)

_MAX_CHARGE_POWER_W = 2000
_MAX_DISCHARGE_POWER_W = 2000
_AUTO_MODE = 5
_IDLE_DELAY_S = 60.0
_MODE_STABILITY_S = 90.0
_WAKE_POWER_W = 30

_SELECT_MODES = {
    0: SmartMode.DYNAMIC,
    1: SmartMode.SELF_USE,
    2: SmartMode.PERFORMANCE,
    3: SmartMode.CHARGED,
    4: SmartMode.FEED,
}
SELECT_DEFINITIONS = [
    {"key": "zinvolt_mode", "name": "Zinvolt Mode", "options": {
        "dynamic": 0,
        "self_use": 1,
        "fast_discharge": 2,
        "fast_charge": 3,
        "connected_solar_panels": 4,
        "automatic": _AUTO_MODE,
    }, "scan_interval": "medium", "enabled_by_default": True},
]

SENSOR_DEFINITIONS = [
    {"key": "battery_soc", "name": "Battery SOC", "unit": "%", "device_class": "battery", "state_class": "measurement", "scale": 1, "precision": 1, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "battery_power", "name": "Battery Power", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "inverter_state", "name": "Inverter State", "unit": None, "device_class": None, "state_class": None, "scale": 1, "precision": 0, "icon": "mdi:state-machine", "scan_interval": "medium", "enabled_by_default": True, "states": {1: "Standby", 2: "Charge", 3: "Discharge"}},
    {"key": "pv_power", "name": "PV Power", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "power_setpoint", "name": "Power Setpoint", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "smart_mode", "name": "Smart Mode", "data_type": "char", "category": "diagnostic", "scan_interval": "low", "enabled_by_default": True},
    {"key": "max_charge_power", "name": "Max Charge Power", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "max_output", "name": "Max Output", "unit": "W", "device_class": "power", "state_class": "measurement", "scale": 1, "precision": 0, "scan_interval": "medium", "enabled_by_default": True},
    {"key": "on_grid", "name": "On Grid", "unit": None, "data_type": "char", "category": "diagnostic", "scan_interval": "medium", "enabled_by_default": False},
    {"key": "is_dormant", "name": "Dormant", "unit": None, "data_type": "char", "category": "diagnostic", "scan_interval": "medium", "enabled_by_default": False},
]


class ZinvoltCloudDriver(BatteryDriver):
    """Cloud API driver for one Zinvolt battery."""

    BRAND = "zinvolt"
    SETUP = ZINVOLT_SETUP
    TRAITS = DriverTraits(
        supports_voltage_taper=False,
        keeps_stored_taper_flag=True,
        fixed_power_envelope=True,
        ip_addressed=False,
        capacity_field="none",
        min_soc_range=(0, 30, 5),
    )
    LABEL = "Zinvolt Power"
    MANUFACTURER = "Zinvolt"
    DEFAULT_MODEL = "Zinvolt Power"
    REDACT_KEYS = frozenset({"username", "password", "zinvolt_token"})

    def __init__(
        self,
        email: str,
        password: str,
        battery_id: str,
        serial_number: str = "",
        *,
        hass: Optional[HomeAssistant] = None,
        session: Optional[ClientSession] = None,
        max_charge_power_w: int = _MAX_CHARGE_POWER_W,
        max_discharge_power_w: int = _MAX_DISCHARGE_POWER_W,
        automatic_mode: bool = True,
        persist: Optional[Callable[[str, object], None]] = None,
    ) -> None:
        self._email = email
        self._password = password
        self._battery_id = battery_id
        self._serial_number = serial_number
        if session is None and hass is not None:
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(hass)
        self._client = ZinvoltClient(session=session)
        self._lock = asyncio.Lock()
        self._connected = False
        self._auth_failure_logged = False
        self._shutting_down = False
        self._output_limit: Optional[int] = None
        self._last_control: Optional[tuple[int, int]] = None
        self._automatic_mode = automatic_mode
        self._persist = persist
        self._last_request: Optional[int] = None
        self._idle_since: Optional[float] = None
        self._clock = time.monotonic
        self._observed_mode: Optional[SmartMode] = None
        self._target_mode: Optional[SmartMode] = None
        self._pending_mode: Optional[SmartMode] = None
        self._pending_mode_since: Optional[float] = None
        self._mode_written_at: Optional[float] = None
        max_charge_power_w = max(0, min(int(max_charge_power_w), _MAX_CHARGE_POWER_W))
        max_discharge_power_w = max(0, min(int(max_discharge_power_w), _MAX_DISCHARGE_POWER_W))
        self._charge_threshold = max_charge_power_w
        self._discharge_threshold = max_discharge_power_w
        self._capabilities = DriverCapabilities(
            False,
            False,
            False,
            _MAX_CHARGE_POWER_W,
            _MAX_DISCHARGE_POWER_W,
            False,
            False,
            False,
            has_energy_counters=False,
            has_nominal_capacity=False,
            has_daily_energy_counters=False,
            has_solar_telemetry=True,
            setpoint_confirm_reliable=False,
            delivered_power_reliable=False,
            independent_power_planes=False,
            lifetime_counters_ac=False,
            actuator_latency_s=5.0,
            readback_latency_s=10.0,
        )
        self._read_groups = [
            ReadGroup("medium", (
                "battery_soc",
                "battery_power",
                "inverter_state",
                "pv_power",
                "power_setpoint",
                "max_charge_power",
                "max_output",
                "zinvolt_mode",
                "on_grid",
                "is_dormant",
            )),
            ReadGroup("low", ("smart_mode",)),
        ]

    @classmethod
    def from_config(cls, battery_config, context: DriverContext) -> "ZinvoltCloudDriver":
        return cls(
            battery_config.get("username", ""),
            battery_config.get("password", ""),
            battery_config["zinvolt_battery_id"],
            battery_config.get("zinvolt_serial_number", ""),
            hass=context.hass,
            max_charge_power_w=context.max_charge_power_w,
            max_discharge_power_w=context.max_discharge_power_w,
            automatic_mode=battery_config.get("zinvolt_automatic_mode", True),
            persist=context.persist,
        )

    def reconcile(
        self,
        data: dict,
        *,
        reason: Literal["init", "connect", "read_group", "poll"],
        state: Optional[ReconcileState] = None,
    ) -> None:
        if state is not None:
            self._charge_threshold = state.configured_max_charge_power
            self._discharge_threshold = state.configured_max_discharge_power

    @classmethod
    async def probe(cls, email: str, password: str) -> Optional[list[dict[str, str]]]:
        client = ZinvoltClient()
        try:
            await client.login(email, password)
            batteries = await client.get_batteries()
            return [
                {
                    "battery_id": battery.identifier,
                    "serial_number": battery.serial_number,
                    "name": battery.name,
                }
                for battery in batteries
            ]
        except (ZinvoltAuthenticationError, ZinvoltError) as err:
            _LOGGER.warning("Unable to discover Zinvolt batteries: %s", err)
            return None
        finally:
            await client.close()

    @property
    def capabilities(self) -> DriverCapabilities:
        return self._capabilities

    @property
    def model_label(self) -> Optional[str]:
        return self._serial_number or "Zinvolt Power"

    @property
    def configuration_url(self) -> Optional[str]:
        return None

    def software_version(self, data: dict) -> Optional[str]:
        return None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def read_groups(self) -> list[ReadGroup]:
        return self._read_groups

    @property
    def sensor_definitions(self) -> list[dict]:
        return SENSOR_DEFINITIONS

    @property
    def number_definitions(self) -> list[dict]:
        return []

    @property
    def select_definitions(self) -> list[dict]:
        return SELECT_DEFINITIONS

    @property
    def switch_definitions(self) -> list[dict]:
        return []

    @property
    def binary_sensor_definitions(self) -> list[dict]:
        return []

    @property
    def button_definitions(self) -> list[dict]:
        return []

    @property
    def all_definitions(self) -> list[dict]:
        return SENSOR_DEFINITIONS + SELECT_DEFINITIONS

    async def connect(self) -> bool:
        try:
            await self._client.login(self._email, self._password)
            status = await self._client.get_battery_status(self._battery_id)
            self._connected = status is not None
            if status is not None:
                self._remember_state(status.smart_mode, status.global_settings)
            return self._connected
        except (ZinvoltAuthenticationError, ZinvoltError) as err:
            self._connected = False
            if not self._auth_failure_logged and not self._shutting_down:
                self._auth_failure_logged = True
                _LOGGER.warning("Unable to connect Zinvolt account: %s", err)
            return False

    async def close(self) -> None:
        self._connected = False
        self._output_limit = None
        self._last_control = None
        self._last_request = None
        self._idle_since = None
        self._observed_mode = None
        self._target_mode = None
        self._pending_mode = None
        self._pending_mode_since = None
        self._mode_written_at = None
        await self._client.close()

    def set_shutting_down(self, value: bool) -> None:
        self._shutting_down = value

    def _remember_state(self, mode: SmartMode, settings: GlobalSettings) -> None:
        self._observed_mode = mode
        if mode == self._target_mode:
            self._mode_written_at = None
        self._output_limit = (
            _MAX_DISCHARGE_POWER_W
            if settings.max_output_unlocked
            else max(0, min(settings.max_output_limit, _MAX_DISCHARGE_POWER_W))
        )
        self._last_control = (settings.maximum_charge_power, settings.max_output)

    def _automatic_target(self, request: int) -> Optional[SmartMode]:
        mode = self._target_mode or self._observed_mode
        if request == 0:
            if self._idle_since is not None and self._clock() - self._idle_since >= _IDLE_DELAY_S:
                return SmartMode.FEED
            if mode in (SmartMode.CHARGED, SmartMode.PERFORMANCE):
                return SmartMode.SELF_USE
            return mode

        magnitude = abs(request)
        threshold = self._charge_threshold if request > 0 else self._discharge_threshold
        forced = SmartMode.CHARGED if request > 0 else SmartMode.PERFORMANCE
        if threshold > 0 and magnitude >= threshold:
            return forced
        if mode in (SmartMode.CHARGED, SmartMode.PERFORMANCE):
            if mode != forced or threshold <= 0 or magnitude * 10 < threshold * 9:
                return SmartMode.SELF_USE
            return mode
        if magnitude > _WAKE_POWER_W:
            return SmartMode.SELF_USE
        return mode

    def _stable_automatic_target(self, request: int) -> Optional[SmartMode]:
        target = self._automatic_target(request)
        current = self._target_mode or self._observed_mode
        if request == 0 or target == current:
            self._pending_mode = None
            self._pending_mode_since = None
            return target
        if target != self._pending_mode:
            self._pending_mode = target
            self._pending_mode_since = self._clock()
        if self._pending_mode_since is not None and (
            self._clock() - self._pending_mode_since >= _MODE_STABILITY_S
        ):
            return target
        return current

    async def read_telemetry(self, keys: Optional[list[str]] = None) -> TelemetrySnapshot:
        try:
            async with self._lock:
                state = await self._client.get_battery_status(self._battery_id)
                self._remember_state(state.smart_mode, state.global_settings)
                if (
                    self._automatic_mode
                    and not self._shutting_down
                    and self._last_request == 0
                    and self._idle_since is not None
                    and self._clock() - self._idle_since >= _IDLE_DELAY_S
                ):
                    await self._apply_setpoint_locked(0, read_back=False)
                elif (
                    self._automatic_mode
                    and not self._shutting_down
                    and self._pending_mode is not None
                    and self._last_request
                ):
                    await self._apply_setpoint_locked(self._last_request, read_back=False)
        except (ZinvoltAuthenticationError, ZinvoltError) as err:
            self._connected = False
            _LOGGER.warning("Unable to refresh Zinvolt battery status: %s", err)
            return {}

        self._connected = True
        cp = state.current_power
        settings = state.global_settings
        max_output = settings.max_output
        if not settings.max_output_unlocked:
            max_output = min(settings.max_output, settings.max_output_limit)

        smart_mode = str(state.smart_mode)
        try:
            mode = state.smart_mode
        except AttributeError:
            mode = smart_mode

        if mode == SmartMode.CHARGED:
            power_setpoint = settings.maximum_charge_power
        elif mode in (SmartMode.PERFORMANCE, SmartMode.SELF_USE):
            power_setpoint = -max_output
        else:
            power_setpoint = 0

        socket_power = cp.power_socket_output
        battery_power = -socket_power if socket_power is not None else None
        inverter_state = None
        if battery_power is not None:
            if battery_power > 0:
                inverter_state = InverterStatus.CHARGE.value
            elif battery_power < 0:
                inverter_state = InverterStatus.DISCHARGE.value
            else:
                inverter_state = InverterStatus.STANDBY.value

        snapshot: TelemetrySnapshot = {
            "battery_soc": cp.state_of_charge,
            "battery_power": battery_power,
            "inverter_state": inverter_state,
            "pv_power": cp.photovoltaic_power,
            "power_setpoint": power_setpoint,
            "smart_mode": smart_mode,
            "max_charge_power": settings.maximum_charge_power,
            "max_output": max_output,
            "on_grid": cp.on_grid,
            "is_dormant": cp.is_dormant,
        }
        snapshot = {key: value for key, value in snapshot.items() if value is not None}
        snapshot["zinvolt_mode"] = (
            _AUTO_MODE
            if self._automatic_mode
            else next(
                (value for value, select_mode in _SELECT_MODES.items() if mode == select_mode),
                None,
            )
        )
        if keys is None:
            return snapshot
        wanted = set(keys)
        return {key: value for key, value in snapshot.items() if key in wanted}

    async def apply_setpoint(
        self,
        net_power_w: int,
        *,
        mode_hint: Optional[str] = None,
        read_back: bool = True,
    ) -> SetpointResult:
        if not self._connected:
            return SetpointResult(False, 0, False, failure_reason="not_connected")

        async with self._lock:
            return await self._apply_setpoint_locked(net_power_w, read_back=read_back)

    async def _apply_setpoint_locked(
        self, net_power_w: int, *, read_back: bool, immediate_stop: bool = False
    ) -> SetpointResult:
        if net_power_w != 0 or self._last_request != 0:
            self._idle_since = None
        self._last_request = net_power_w
        try:
            if net_power_w == 0 and self._automatic_mode:
                if self._idle_since is None:
                    self._idle_since = self._clock()
                self._pending_mode = None
                self._pending_mode_since = None
                if not immediate_stop and self._clock() - self._idle_since < _IDLE_DELAY_S:
                    if self._last_control is None:
                        state = await self._client.get_battery_status(self._battery_id)
                        self._remember_state(state.smart_mode, state.global_settings)
                    assert self._last_control is not None
                    charge, output = self._last_control
                    if charge and output:
                        _LOGGER.warning("Zinvolt idle is pending with both power limits active")
                        return SetpointResult(False, 0, False, failure_reason="idle_pending")
                    retained = charge if charge else -output
                    return SetpointResult(True, retained, False)
            if net_power_w < 0 and self._output_limit is None:
                state = await self._client.get_battery_status(self._battery_id)
                self._remember_state(state.smart_mode, state.global_settings)
            if net_power_w < 0 and not self._output_limit:
                _LOGGER.warning("Zinvolt discharge is unavailable: maximum output is zero")
                return SetpointResult(False, 0, False, failure_reason="discharge_unavailable")
            mode = (
                self._stable_automatic_target(net_power_w)
                if self._automatic_mode and not immediate_stop else None
            )
            if net_power_w == 0 or (
                self._automatic_mode and (
                    mode in (None, SmartMode.FEED)
                    or (mode == SmartMode.CHARGED and net_power_w < 0)
                    or (mode == SmartMode.PERFORMANCE and net_power_w > 0)
                )
            ):
                applied = 0
                desired = (0, 0)
            elif net_power_w > 0:
                applied = _MAX_CHARGE_POWER_W
                desired = (applied, 0)
            else:
                assert self._output_limit is not None
                applied = -self._output_limit
                desired = (0, -applied)

            retry_due = (
                self._mode_written_at is None
                or self._clock() - self._mode_written_at >= _MODE_STABILITY_S
            )
            if (
                self._automatic_mode and mode is not None
                and mode != self._observed_mode
                and (mode != self._target_mode or retry_due)
            ):
                if self._last_control != (0, 0):
                    self._last_control = None
                    await self._client.set_max_charge_power(self._battery_id, 0)
                    await self._client.set_max_output(self._battery_id, 0)
                    self._last_control = (0, 0)
                await self._client.set_smart_mode(self._battery_id, mode)
                self._observed_mode = mode
                self._target_mode = mode
                self._mode_written_at = self._clock()
            if desired != self._last_control:
                self._last_control = None
                if applied > 0:
                    await self._client.set_max_output(self._battery_id, 0)
                    await self._client.set_max_charge_power(self._battery_id, applied)
                else:
                    await self._client.set_max_charge_power(self._battery_id, 0)
                    await self._client.set_max_output(self._battery_id, -applied)
                self._last_control = desired
            if net_power_w == 0 and self._idle_since is None:
                self._idle_since = self._clock()
            if self._automatic_mode and not immediate_stop:
                self._target_mode = mode
                if mode == self._pending_mode:
                    self._pending_mode = None
                    self._pending_mode_since = None
            confirmed = False
            if read_back:
                try:
                    state = await self._client.get_battery_status(self._battery_id)
                    self._remember_state(state.smart_mode, state.global_settings)
                    confirmed = self._last_control == desired and (
                        not self._automatic_mode or mode is None or state.smart_mode == mode
                    )
                except (ZinvoltAuthenticationError, ZinvoltError) as err:
                    self._last_control = None
                    _LOGGER.warning("Unable to confirm Zinvolt power command: %s", err)
        except (ZinvoltAuthenticationError, ZinvoltError) as err:
            self._last_control = None
            _LOGGER.warning("Unable to apply Zinvolt power command: %s", err)
            return SetpointResult(False, 0, False, failure_reason="write_failed")

        return SetpointResult(
            True,
            applied,
            confirmed,
            applied={"power_setpoint": applied},
        )

    async def write_control(self, key: str, value: int) -> bool:
        if not self._connected:
            return False
        try:
            async with self._lock:
                if key == "zinvolt_mode":
                    if value == _AUTO_MODE:
                        previous_mode = self._automatic_mode
                        previous_target = self._target_mode
                        previous_idle = self._idle_since
                        previous_pending = self._pending_mode, self._pending_mode_since
                        previous_written_at = self._mode_written_at
                        self._automatic_mode = True
                        self._target_mode = None
                        self._idle_since = None
                        self._pending_mode = None
                        self._pending_mode_since = None
                        self._mode_written_at = None
                        if self._last_request is not None:
                            result = await self._apply_setpoint_locked(self._last_request, read_back=False)
                            if not result.ok:
                                self._automatic_mode = previous_mode
                                self._target_mode = previous_target
                                self._idle_since = previous_idle
                                self._pending_mode, self._pending_mode_since = previous_pending
                                self._mode_written_at = previous_written_at
                                return False
                        if self._persist is not None:
                            self._persist("zinvolt_automatic_mode", True)
                        return True
                    mode = _SELECT_MODES.get(value)
                    if mode is None:
                        _LOGGER.warning("Invalid Zinvolt mode selection: %s", value)
                        return False
                    if self._automatic_mode and self._last_request == 0 and self._idle_since is not None:
                        result = await self._apply_setpoint_locked(
                            0, read_back=False, immediate_stop=True
                        )
                        if not result.ok:
                            return False
                    self._last_control = None
                    await self._client.set_smart_mode(self._battery_id, mode)
                    self._automatic_mode = False
                    self._target_mode = None
                    self._idle_since = None
                    self._pending_mode = None
                    self._pending_mode_since = None
                    self._mode_written_at = None
                    self._observed_mode = mode
                    if self._persist is not None:
                        self._persist("zinvolt_automatic_mode", False)
                    return True
                if key == "max_charge_power":
                    self._last_control = None
                    await self._client.set_max_charge_power(
                        self._battery_id, max(0, min(int(value), self._capabilities.max_charge_power_w))
                    )
                    return True
                if key == "max_output":
                    self._last_control = None
                    await self._client.set_max_output(
                        self._battery_id, max(0, min(int(value), self._capabilities.max_discharge_power_w))
                    )
                    return True
        except (ZinvoltAuthenticationError, ZinvoltError) as err:
            _LOGGER.warning("Unable to write Zinvolt control %s: %s", key, err)
            return False
        return False

    def net_power_from_data(self, data: dict) -> Optional[int]:
        if self._last_control is None:
            return None
        charge, output = self._last_control
        if charge and output:
            return None
        current = charge if charge else -output
        if self._automatic_mode and (
            self._last_request != current
            or self._pending_mode is not None
            or (
                self._last_request is not None
                and self._automatic_target(self._last_request) != self._observed_mode
            )
            or (
                self._target_mode is not None
                and self._observed_mode != self._target_mode
            )
        ):
            return None
        return current

    @property
    def control_dependency_keys(self) -> frozenset:
        return frozenset({"power_setpoint", "max_charge_power", "max_output", "smart_mode"})

    async def apply_config(self, **kwargs) -> bool:
        return True

    async def set_charge_cutoff(self, soc_pct: float) -> bool:
        return False

    async def standby(self) -> bool:
        if not self._connected:
            return False
        async with self._lock:
            return (await self._apply_setpoint_locked(
                0, read_back=False, immediate_stop=True
            )).ok

    async def set_rs485_control(self, enable: bool) -> bool:
        return False
