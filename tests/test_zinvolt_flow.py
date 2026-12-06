"""Tests for Zinvolt account discovery in battery setup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.omnibattery.drivers import zinvolt_flow
from custom_components.omnibattery.drivers.setup import (
    FlowKind,
    SetupContext,
    discovered_batteries_exceed_limit,
    next_discovered_battery,
)


BATTERIES = [
    {"battery_id": "id-1", "serial_number": "serial-1", "name": "First"},
    {"battery_id": "id-2", "serial_number": "serial-2", "name": "Second"},
]
USER_INPUT = {"name": "Zinvolt", "username": "test@example.com", "password": "test"}


def _flow(count=1, index=0, configured=None):
    return SimpleNamespace(
        config_data={"num_batteries": count},
        battery_configs=configured or [],
        battery_index=index,
        async_show_form=Mock(side_effect=lambda **kwargs: kwargs),
    )


def _context(kind=FlowKind.CONFIG, battery=None, batteries=None):
    entry = SimpleNamespace(data={"batteries": batteries}) if batteries is not None else None
    return SetupContext(kind=kind, battery=battery, entry=entry, coordinator=None)


@pytest.mark.asyncio
async def test_discovers_all_and_queues_separate_battery_limits(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    flow = _flow()

    first = await zinvolt_flow._connection(flow, USER_INPUT, _context())
    assert first["zinvolt_battery_id"] == "id-1"
    assert first["port"] == 0
    assert len(flow._discovered_batteries) == 1
    flow.battery_configs.append(first)
    flow.battery_index = 1

    assert next_discovered_battery(flow)
    second = flow._current_battery_data
    assert second["zinvolt_battery_id"] == "id-2"
    assert second["zinvolt_serial_number"] == "serial-2"
    assert second["host"] != first["host"]
    assert second["port"] == 0
    assert flow.config_data["num_batteries"] == 2
    assert not next_discovered_battery(flow)


def test_repairs_saved_zinvolt_ports_without_changing_identity_or_other_brands():
    batteries = [
        {"brand": "zinvolt", "host": "host-1", "zinvolt_battery_id": "id-1"},
        {"brand": "zinvolt", "host": "host-2", "port": 502},
        {"brand": "zendure", "host": "host-3"},
    ]

    repaired = zinvolt_flow.repair_missing_cloud_ports(batteries)

    assert repaired[0] == {**batteries[0], "port": 0}
    assert repaired[1:] == batteries[1:]
    assert "port" not in batteries[0]
    assert zinvolt_flow.repair_missing_cloud_ports(repaired) == repaired


@pytest.mark.asyncio
async def test_existing_batteries_keep_identity_when_cloud_order_changes(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=list(reversed(BATTERIES))))
    existing = [
        {"brand": "zinvolt", "zinvolt_battery_id": "id-1", "host": "host-1"},
        {"brand": "zinvolt", "zinvolt_battery_id": "id-2", "host": "host-2"},
    ]
    flow = _flow(count=2)

    first = await zinvolt_flow._connection(
        flow, USER_INPUT, _context(FlowKind.OPTIONS, existing[0], existing),
    )
    assert first["zinvolt_battery_id"] == "id-1"
    assert first["host"] == "host-1"
    assert flow._discovered_batteries == []
    flow.battery_configs.append(first)
    flow.battery_index = 1
    second = await zinvolt_flow._connection(
        flow, USER_INPUT, _context(FlowKind.OPTIONS, existing[1], existing),
    )
    assert second["zinvolt_battery_id"] == "id-2"
    assert second["host"] == "host-2"


@pytest.mark.asyncio
async def test_existing_battery_queues_other_unconfigured_devices(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    existing = {"brand": "zinvolt", "zinvolt_battery_id": "id-2", "host": "host-2"}
    flow = _flow()

    selected = await zinvolt_flow._connection(
        flow, USER_INPUT, _context(FlowKind.OPTIONS, existing, [existing]),
    )

    assert selected["zinvolt_battery_id"] == "id-2"
    assert [item["zinvolt_battery_id"] for item in flow._discovered_batteries] == ["id-1"]


@pytest.mark.asyncio
async def test_selected_slot_consumes_queued_battery_without_duplicate(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    flow = _flow(count=2)
    first = await zinvolt_flow._connection(flow, USER_INPUT, _context())
    flow.battery_configs.append(first)
    flow.battery_index = 1

    second = await zinvolt_flow._connection(flow, USER_INPUT, _context())

    assert second["zinvolt_battery_id"] == "id-2"
    assert flow._discovered_batteries == []


@pytest.mark.asyncio
async def test_new_slot_rejects_already_configured_devices(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    configured = [
        {"brand": "zinvolt", "zinvolt_battery_id": "id-1"},
        {"brand": "zinvolt", "zinvolt_battery_id": "id-2"},
    ]
    flow = _flow(count=3, index=2, configured=configured)

    result = await zinvolt_flow._connection(flow, USER_INPUT, _context())

    assert result["errors"]["base"] == "zinvolt_no_unused_battery"


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [zinvolt_flow._connection, zinvolt_flow._reconfigure])
async def test_missing_existing_battery_is_not_replaced(monkeypatch, handler):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    existing = {"brand": "zinvolt", "zinvolt_battery_id": "missing", "host": "old"}
    flow = _flow()
    ctx = _context(FlowKind.OPTIONS, existing, [existing])

    result = await handler(flow, USER_INPUT, ctx)

    assert result["errors"]["base"] == "zinvolt_battery_missing"


@pytest.mark.asyncio
async def test_discovery_does_not_exceed_battery_limit(monkeypatch):
    monkeypatch.setattr(zinvolt_flow, "_probe", AsyncMock(return_value=BATTERIES))
    flow = _flow(count=10)

    first = await zinvolt_flow._connection(flow, USER_INPUT, _context())
    assert discovered_batteries_exceed_limit(flow)
    flow.battery_configs.append(first)
    flow.battery_index = 1
    await zinvolt_flow._connection(flow, USER_INPUT, _context())

    assert not discovered_batteries_exceed_limit(flow)


@pytest.mark.asyncio
async def test_probe_returns_all_devices_and_closes_client(monkeypatch):
    from custom_components.omnibattery.drivers import zinvolt

    client = SimpleNamespace(
        login=AsyncMock(),
        get_batteries=AsyncMock(return_value=[
            SimpleNamespace(identifier="id-1", serial_number="serial-1", name="First"),
            SimpleNamespace(identifier="id-2", serial_number="serial-2", name="Second"),
        ]),
        close=AsyncMock(),
    )
    monkeypatch.setattr(zinvolt, "ZinvoltClient", lambda: client)

    assert await zinvolt.ZinvoltCloudDriver.probe("test@example.com", "test") == BATTERIES
    client.close.assert_awaited_once()
