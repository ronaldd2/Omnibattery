"""Tests for the Zinvolt cloud battery driver."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from zinvolt.exceptions import ZinvoltError
from zinvolt.models import SmartMode

from custom_components.omnibattery.drivers.base import ReconcileState
from custom_components.omnibattery.drivers.registry import is_registered
from custom_components.omnibattery.drivers.zinvolt import ZinvoltCloudDriver


def _state(
    mode=SmartMode.FEED, soc=48.0, pv=700, max_charge=0, max_output=0,
    socket_power=123, output_limit=2000, output_unlocked=True,
):
    return SimpleNamespace(
        smart_mode=mode,
        current_power=SimpleNamespace(
            state_of_charge=soc,
            photovoltaic_power=pv,
            power_socket_output=socket_power,
            on_grid=True,
            is_dormant=False,
        ),
        global_settings=SimpleNamespace(
            maximum_charge_power=max_charge,
            max_output=max_output,
            max_output_limit=output_limit,
            max_output_unlocked=output_unlocked,
        ),
    )


def test_zinvolt_is_registered():
    assert is_registered("zinvolt")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("socket_power", "battery_power", "inverter_state"),
    [(123, -123, 3), (-456, 456, 2), (0, 0, 1)],
)
async def test_telemetry_maps_socket_power_and_status(socket_power, battery_power, inverter_state):
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(socket_power=socket_power))
    )

    snapshot = await driver.read_telemetry()

    assert snapshot["battery_soc"] == 48.0
    assert snapshot["pv_power"] == 700
    assert snapshot["power_setpoint"] == 0
    assert snapshot["battery_power"] == battery_power
    assert snapshot["inverter_state"] == inverter_state
    assert "ac_delivered_power" not in snapshot
    assert "power_socket_output" not in snapshot


@pytest.mark.asyncio
async def test_missing_socket_power_does_not_fabricate_power_or_status():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(socket_power=None))
    )

    snapshot = await driver.read_telemetry()

    assert "battery_power" not in snapshot
    assert "inverter_state" not in snapshot


@pytest.mark.asyncio
async def test_nonzero_limits_do_not_appear_stopped_in_feed_mode():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(max_charge=2000))
    )

    snapshot = await driver.read_telemetry()

    assert snapshot["power_setpoint"] == 0
    assert driver.net_power_from_data(snapshot) == 2000


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [1, 1200, 2000])
async def test_charge_setpoint_uses_api_maximum(requested):
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=500,
        automatic_mode=False,
    )
    driver._connected = True
    driver._client = SimpleNamespace(
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    result = await driver.apply_setpoint(requested, read_back=False)

    assert result.ok
    assert result.net_power_w == 2000
    assert result.applied["power_setpoint"] == 2000
    assert result.confirmed is False
    driver._client.set_max_output.assert_awaited_once_with("battery-id", 0)
    driver._client.set_max_charge_power.assert_awaited_once_with("battery-id", 2000)
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unlocked", "limit", "expected"), [(True, 800, 2000), (False, 800, 800)]
)
async def test_discharge_setpoint_uses_device_maximum(unlocked, limit, expected):
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_discharge_power_w=500,
        automatic_mode=False,
    )
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(
            return_value=_state(output_unlocked=unlocked, output_limit=limit)
        ),
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    result = await driver.apply_setpoint(-900, read_back=False)

    assert result.ok
    assert result.net_power_w == -expected
    assert result.applied["power_setpoint"] == -expected
    driver._client.set_max_charge_power.assert_awaited_once_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_once_with("battery-id", expected)
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_clears_limits_without_changing_mode():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._connected = True
    driver._client = SimpleNamespace(
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    result = await driver.apply_setpoint(0, read_back=False)

    assert result.ok
    assert result.net_power_w == 0
    driver._client.set_max_charge_power.assert_awaited_once_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_once_with("battery-id", 0)
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_requests_do_not_repeat_writes_and_poll_detects_external_change():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state()),
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    await driver.apply_setpoint(200, read_back=False)
    await driver.apply_setpoint(900, read_back=False)
    assert driver._client.set_max_charge_power.await_count == 1

    await driver.read_telemetry()
    await driver.apply_setpoint(900, read_back=False)
    assert driver._client.set_max_charge_power.await_count == 2
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_write_is_retried_and_zero_stops_after_charge():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._connected = True
    driver._client = SimpleNamespace(
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(side_effect=[ZinvoltError("failed"), None, None]),
        set_smart_mode=AsyncMock(),
    )

    failed = await driver.apply_setpoint(200, read_back=False)
    retried = await driver.apply_setpoint(200, read_back=False)
    stopped = await driver.apply_setpoint(0, read_back=False)

    assert not failed.ok
    assert retried.ok and stopped.ok
    assert stopped.net_power_w == 0
    assert driver._client.set_max_charge_power.await_args_list[-1].args == ("battery-id", 0)
    assert driver._client.set_max_output.await_args_list[-1].args == ("battery-id", 0)
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_device_output_limit_refuses_discharge():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(
            return_value=_state(output_unlocked=False, output_limit=0)
        ),
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    result = await driver.apply_setpoint(-100, read_back=False)

    assert not result.ok
    assert result.failure_reason == "discharge_unavailable"
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_readback_confirms_actual_maximum_not_requested_power():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(
            return_value=_state(mode=SmartMode.CHARGED, max_charge=2000)
        ),
        set_max_output=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_smart_mode=AsyncMock(),
    )

    result = await driver.apply_setpoint(300)

    assert result.ok
    assert result.confirmed
    assert result.net_power_w == 2000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option", "mode"),
    [
        ("dynamic", SmartMode.DYNAMIC),
        ("self_use", SmartMode.SELF_USE),
        ("fast_discharge", SmartMode.PERFORMANCE),
        ("fast_charge", SmartMode.CHARGED),
        ("connected_solar_panels", SmartMode.FEED),
    ],
)
async def test_mode_selector_reads_and_writes_native_mode(option, mode):
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=mode)),
        set_smart_mode=AsyncMock(),
    )
    definition = driver.select_definitions[0]
    value = definition["options"][option]

    assert await driver.write_control("zinvolt_mode", value)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", mode)
    snapshot = await driver.read_telemetry(["zinvolt_mode"])
    assert snapshot == {"zinvolt_mode": value}


@pytest.mark.asyncio
async def test_selected_mode_is_not_replaced_by_power_or_stop_commands():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state()),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )

    assert await driver.write_control("zinvolt_mode", 1)
    assert (await driver.apply_setpoint(500, read_back=False)).ok
    assert (await driver.apply_setpoint(-500, read_back=False)).ok
    assert (await driver.apply_setpoint(0, read_back=False)).ok

    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.SELF_USE)
    assert driver._client.set_max_charge_power.await_args_list[-1].args == ("battery-id", 0)
    assert driver._client.set_max_output.await_args_list[-1].args == ("battery-id", 0)


@pytest.mark.asyncio
async def test_unsupported_mode_clears_selector_state():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id", automatic_mode=False)
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.CUSTOM)),
    )

    assert await driver.read_telemetry(["zinvolt_mode"]) == {"zinvolt_mode": None}


@pytest.mark.asyncio
async def test_mode_selector_failure_is_not_reported_as_success():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(side_effect=ZinvoltError("failed")),
    )

    assert not await driver.write_control("zinvolt_mode", 1)
    assert not await driver.write_control("zinvolt_mode", 999)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.SELF_USE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sign", "forced", "limit_method"),
    [(1, SmartMode.CHARGED, "set_max_charge_power"),
     (-1, SmartMode.PERFORMANCE, "set_max_output")],
)
async def test_automatic_force_threshold_and_hysteresis(sign, forced, limit_method):
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id",
        max_charge_power_w=1000, max_discharge_power_w=1000,
    )
    driver._connected = True
    driver._clock = lambda: now[0]
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.SELF_USE)),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    limit = getattr(driver._client, limit_method)

    await driver.apply_setpoint(sign * 999, read_back=False)
    limit.assert_awaited_with("battery-id", 2000)
    driver._client.set_smart_mode.assert_not_awaited()

    await driver.apply_setpoint(sign * 1000, read_back=False)
    driver._client.set_smart_mode.assert_not_awaited()
    now[0] = 90
    await driver.apply_setpoint(sign * 1000, read_back=False)
    limit.assert_awaited_with("battery-id", 2000)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", forced)

    await driver.apply_setpoint(sign * 900, read_back=False)
    limit.assert_awaited_with("battery-id", 2000)
    assert driver._client.set_smart_mode.await_count == 1

    await driver.apply_setpoint(sign * 899, read_back=False)
    now[0] = 180
    await driver.apply_setpoint(sign * 899, read_back=False)
    limit.assert_awaited_with("battery-id", 2000)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.SELF_USE)


@pytest.mark.asyncio
async def test_auto_idle_poll_and_wake_threshold():
    now = [0.0]
    state = _state(mode=SmartMode.SELF_USE)
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=state),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    await driver.apply_setpoint(500, read_back=False)
    state.global_settings.maximum_charge_power = 2000
    driver._client.set_max_charge_power.reset_mock()
    driver._client.set_max_output.reset_mock()
    await driver.apply_setpoint(0, read_back=False)
    driver._client.set_max_charge_power.assert_not_awaited()
    driver._client.set_max_output.assert_not_awaited()

    now[0] = 59.0
    await driver.apply_setpoint(0, read_back=False)
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()
    driver._client.set_max_charge_power.assert_not_awaited()
    driver._client.set_max_output.assert_not_awaited()
    now[0] = 60.0
    await driver.read_telemetry()
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_with("battery-id", 0)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.FEED)

    state.smart_mode = SmartMode.FEED
    state.global_settings.maximum_charge_power = 0
    await driver.apply_setpoint(30, read_back=False)
    assert driver._client.set_smart_mode.await_count == 1
    assert driver._last_control == (0, 0)
    await driver.apply_setpoint(31, read_back=False)
    assert driver._client.set_smart_mode.await_count == 1
    now[0] = 150.0
    await driver.apply_setpoint(31, read_back=False)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.SELF_USE)
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 2000)


@pytest.mark.asyncio
async def test_mode_stability_tracks_target_and_poll_completes_transition():
    now = [0.0]
    state = _state(mode=SmartMode.FEED)
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=1000,
    )
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=state),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    await driver.apply_setpoint(1000, read_back=False)
    now[0] = 89
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()
    assert driver._last_control == (0, 0)

    now[0] = 90
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.CHARGED)
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 2000)

    now[0] = 95
    await driver.read_telemetry()
    await driver.apply_setpoint(1000, read_back=False)
    driver._client.set_smart_mode.assert_awaited_once()


@pytest.mark.asyncio
async def test_zero_cancels_pending_mode_without_clearing_limits():
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=1000,
    )
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._observed_mode = SmartMode.SELF_USE
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.SELF_USE)),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.apply_setpoint(1000, read_back=False)
    driver._client.set_max_charge_power.reset_mock()
    driver._client.set_max_output.reset_mock()
    now[0] = 30
    await driver.apply_setpoint(0, read_back=False)
    assert driver._pending_mode is None
    driver._client.set_max_charge_power.assert_not_awaited()
    driver._client.set_max_output.assert_not_awaited()
    now[0] = 89
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "charge", "output", "expected"),
    [(SmartMode.CHARGED, 2000, 0, 2000),
     (SmartMode.PERFORMANCE, 0, 800, -800)],
)
async def test_zero_waits_in_forced_mode_and_reports_retained_limit(mode, charge, output, expected):
    now = [0.0]
    state = _state(mode=mode, max_charge=charge, max_output=output)
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=state),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    result = await driver.apply_setpoint(0, read_back=False)
    assert result.ok and result.net_power_w == expected
    now[0] = 59
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()
    driver._client.set_max_charge_power.assert_not_awaited()
    driver._client.set_max_output.assert_not_awaited()
    now[0] = 60
    await driver.read_telemetry()
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_with("battery-id", 0)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.FEED)


@pytest.mark.asyncio
async def test_explicit_standby_clears_limits_immediately():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._observed_mode = SmartMode.SELF_USE
    driver._last_control = (2000, 0)
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    assert await driver.standby()
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_with("battery-id", 0)


@pytest.mark.asyncio
async def test_changed_target_restarts_stability_timer():
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=1000,
    )
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._observed_mode = SmartMode.SELF_USE
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.apply_setpoint(1000, read_back=False)
    now[0] = 60
    await driver.apply_setpoint(500, read_back=False)
    now[0] = 61
    await driver.apply_setpoint(1000, read_back=False)
    now[0] = 150
    await driver.apply_setpoint(1000, read_back=False)
    driver._client.set_smart_mode.assert_not_awaited()
    now[0] = 151
    await driver.apply_setpoint(1000, read_back=False)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.CHARGED)


@pytest.mark.asyncio
async def test_nonzero_request_cancels_idle_countdown():
    now = [0.0]
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.SELF_USE)),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    await driver.apply_setpoint(0, read_back=False)
    now[0] = 59.0
    await driver.apply_setpoint(100, read_back=False)
    now[0] = 61.0
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()
    await driver.apply_setpoint(0, read_back=False)
    now[0] = 120.0
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_not_awaited()
    now[0] = 121.0
    await driver.read_telemetry()
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.FEED)


@pytest.mark.asyncio
async def test_manual_selection_stops_pending_automatic_idle():
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._connected = True
    driver._observed_mode = SmartMode.SELF_USE
    driver._last_control = (2000, 0)
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.apply_setpoint(0, read_back=False)
    assert await driver.write_control("zinvolt_mode", 1)
    driver._client.set_max_charge_power.assert_awaited_with("battery-id", 0)
    driver._client.set_max_output.assert_awaited_with("battery-id", 0)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.SELF_USE)
    assert not driver._automatic_mode


@pytest.mark.asyncio
async def test_manual_override_and_automatic_selector_persist():
    persisted = []
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id",
        max_charge_power_w=1000, persist=lambda key, value: persisted.append((key, value)),
    )
    driver._connected = True
    driver._clock = lambda: now[0]
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.PERFORMANCE)),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    assert await driver.write_control("zinvolt_mode", 2)
    await driver.apply_setpoint(500, read_back=False)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.PERFORMANCE)
    assert await driver.write_control("zinvolt_mode", 5)
    now[0] = 90
    await driver.apply_setpoint(500, read_back=False)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.SELF_USE)
    assert persisted == [("zinvolt_automatic_mode", False), ("zinvolt_automatic_mode", True)]
    assert (await driver.read_telemetry(["zinvolt_mode"]))["zinvolt_mode"] == 5


@pytest.mark.asyncio
async def test_live_configured_maximum_sets_force_threshold():
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=800,
    )
    assert driver.capabilities.max_charge_power_w == 2000
    driver._connected = True
    driver._clock = lambda: now[0]
    driver._observed_mode = SmartMode.SELF_USE
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    driver.reconcile(
        {}, reason="poll",
        state=ReconcileState(2000, 2000, 800, 900),
    )

    result = await driver.apply_setpoint(800, read_back=False)

    assert result.net_power_w == 2000
    now[0] = 90
    await driver.apply_setpoint(800, read_back=False)
    driver._client.set_smart_mode.assert_awaited_once_with("battery-id", SmartMode.CHARGED)
    assert driver.net_power_from_data({}) is None
    driver.reconcile({}, reason="poll", state=ReconcileState(2000, 2000, 1000, 900))
    assert driver.net_power_from_data({}) is None
    await driver.apply_setpoint(800, read_back=False)
    now[0] = 180
    await driver.apply_setpoint(800, read_back=False)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.SELF_USE)


@pytest.mark.asyncio
async def test_auto_direction_reversal_respects_locked_output():
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id",
        max_charge_power_w=1000, max_discharge_power_w=1000,
    )
    driver._connected = True
    driver._clock = lambda: now[0]
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(output_unlocked=False, output_limit=600)),
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    await driver.apply_setpoint(1000, read_back=False)
    now[0] = 90
    await driver.apply_setpoint(1000, read_back=False)
    await driver.apply_setpoint(-950, read_back=False)
    assert driver._last_control == (0, 0)
    now[0] = 180
    await driver.apply_setpoint(-950, read_back=False)

    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.SELF_USE)
    driver._client.set_max_output.assert_awaited_with("battery-id", 600)
    result = await driver.apply_setpoint(-1000, read_back=False)
    assert result.net_power_w == -600
    now[0] = 270
    await driver.apply_setpoint(-1000, read_back=False)
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.PERFORMANCE)
    driver._client.set_max_output.assert_awaited_with("battery-id", 600)


@pytest.mark.asyncio
async def test_automatic_selection_failure_preserves_manual_ownership():
    persisted = []
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", automatic_mode=False,
        persist=lambda key, value: persisted.append((key, value)),
    )
    driver._connected = True
    driver._observed_mode = SmartMode.PERFORMANCE
    driver._last_request = 500
    driver._last_control = (100, 0)
    driver._client = SimpleNamespace(
        set_smart_mode=AsyncMock(),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(side_effect=ZinvoltError("failed")),
    )

    assert not await driver.write_control("zinvolt_mode", 5)
    assert not driver._automatic_mode
    assert persisted == []


@pytest.mark.asyncio
async def test_mode_change_clears_limits_before_switch():
    operations = []
    now = [0.0]
    driver = ZinvoltCloudDriver(
        "a@example.com", "secret", "battery-id", max_charge_power_w=1000,
    )
    driver._connected = True
    driver._clock = lambda: now[0]
    driver._observed_mode = SmartMode.CHARGED
    driver._target_mode = SmartMode.CHARGED
    driver._last_control = (1000, 0)

    async def charge(_, value):
        operations.append(("charge", value))

    async def output(_, value):
        operations.append(("output", value))

    async def mode(_, value):
        operations.append(("mode", value))

    driver._client = SimpleNamespace(
        set_max_charge_power=AsyncMock(side_effect=charge),
        set_max_output=AsyncMock(side_effect=output),
        set_smart_mode=AsyncMock(side_effect=mode),
    )
    await driver.apply_setpoint(899, read_back=False)
    operations.clear()
    now[0] = 90
    await driver.apply_setpoint(899, read_back=False)
    assert operations == [
        ("charge", 0), ("output", 0), ("mode", SmartMode.SELF_USE),
        ("output", 0), ("charge", 2000),
    ]


@pytest.mark.asyncio
async def test_idle_mode_write_failure_is_retried_on_next_poll():
    now = [0.0]
    driver = ZinvoltCloudDriver("a@example.com", "secret", "battery-id")
    driver._clock = lambda: now[0]
    driver._connected = True
    driver._client = SimpleNamespace(
        get_battery_status=AsyncMock(return_value=_state(mode=SmartMode.SELF_USE)),
        set_smart_mode=AsyncMock(side_effect=[ZinvoltError("failed"), None]),
        set_max_charge_power=AsyncMock(),
        set_max_output=AsyncMock(),
    )
    await driver.read_telemetry()
    await driver.apply_setpoint(0, read_back=False)
    now[0] = 60.0
    await driver.read_telemetry()
    await driver.read_telemetry()

    assert driver._client.set_smart_mode.await_count == 2
    driver._client.set_smart_mode.assert_awaited_with("battery-id", SmartMode.FEED)
