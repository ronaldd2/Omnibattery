"""Zinvolt cloud config flow."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import voluptuous as vol
from homeassistant.const import CONF_NAME, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .setup import DriverSetup, FlowKind, SetupContext

_LOGGER = logging.getLogger(__name__)

STEP_CONNECTION = "battery_connection_zinvolt"
STEP_RECONFIGURE = "reconfigure_battery_zinvolt"

_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def repair_missing_cloud_ports(batteries: list[dict]) -> list[dict]:
    """Restore the device-key field omitted by early Zinvolt discovery builds."""
    return [
        {**battery, CONF_PORT: 0}
        if battery.get("brand") == "zinvolt" and CONF_PORT not in battery
        else battery
        for battery in batteries
    ]


async def _probe(email: str, password: str) -> list[dict[str, str]] | None:
    from .zinvolt import ZinvoltCloudDriver

    return await ZinvoltCloudDriver.probe(email, password)


async def _connection(flow, user_input: dict[str, Any] | None, ctx: SetupContext) -> FlowResult | dict:
    errors: dict[str, str] = {}
    battery_num = flow.battery_index + 1

    if user_input is not None:
        batteries = await _probe(user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
        if batteries:
            current = ctx.battery if ctx.battery and ctx.battery.get("brand") == "zinvolt" else None
            stored_id = current.get("zinvolt_battery_id") if current else None
            retained = (ctx.entry.data.get("batteries", []) if ctx.entry else [])[
                :flow.config_data["num_batteries"]
            ]
            used = {
                battery.get("zinvolt_battery_id")
                for index, battery in enumerate(retained)
                if index > flow.battery_index and battery.get("brand") == "zinvolt"
            }
            used.update(battery.get("zinvolt_battery_id") for battery in flow.battery_configs)
            pending = getattr(flow, "_discovered_batteries", [])
            if stored_id:
                selected = next((battery for battery in batteries if battery["battery_id"] == stored_id), None)
                if selected is None:
                    errors["base"] = "zinvolt_battery_missing"
                elif stored_id in used:
                    errors["base"] = "zinvolt_duplicate_battery"
            else:
                selected = next((battery for battery in batteries if battery["battery_id"] not in used), None)
                if selected is None:
                    errors["base"] = "zinvolt_no_unused_battery"

            if selected is not None and not errors:
                pending = [battery for battery in pending if battery["zinvolt_battery_id"] != selected["battery_id"]]
                reserved = used | {selected["battery_id"]} | {
                    battery["zinvolt_battery_id"] for battery in pending
                }
                additional = []
                for battery in batteries:
                    if battery["battery_id"] in reserved:
                        continue
                    reserved.add(battery["battery_id"])
                    additional.append({
                        CONF_NAME: battery["name"] or f"Zinvolt {battery['serial_number']}",
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        "brand": "zinvolt",
                        "zinvolt_battery_id": battery["battery_id"],
                        "zinvolt_serial_number": battery["serial_number"],
                        "host": uuid.uuid4().hex,
                        CONF_PORT: 0,
                    })
                flow._discovered_batteries = pending + additional
                return {
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    "brand": "zinvolt",
                    "zinvolt_battery_id": selected["battery_id"],
                    "zinvolt_serial_number": selected["serial_number"],
                    "host": current.get("host") if current else uuid.uuid4().hex,
                    CONF_PORT: current.get(CONF_PORT, 0) if current else 0,
                }
        else:
            errors["base"] = "cannot_connect"

    defaults = ctx.battery or {}
    if ctx.kind is FlowKind.OPTIONS:
        schema = {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, f"Zinvolt {battery_num}")): str,
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
            vol.Required(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): _PASSWORD,
        }
    else:
        schema = {
            vol.Required(CONF_NAME, default=f"Zinvolt {battery_num}"): str,
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): _PASSWORD,
        }
    return flow.async_show_form(
        step_id=STEP_CONNECTION,
        data_schema=vol.Schema(schema),
        errors=errors,
        description_placeholders={"battery_num": str(battery_num)},
    )


async def _reconfigure(flow, user_input: dict[str, Any] | None, ctx: SetupContext) -> FlowResult | dict:
    errors: dict[str, str] = {}
    current = ctx.battery or {}
    battery_num = flow.battery_index + 1

    if user_input is not None:
        batteries = await _probe(user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
        if batteries:
            account = next(
                (battery for battery in batteries if battery["battery_id"] == current.get("zinvolt_battery_id")),
                None,
            )
        else:
            account = None
        if account:
            return {
                CONF_NAME: user_input[CONF_NAME],
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                "brand": "zinvolt",
                "zinvolt_battery_id": account["battery_id"],
                "zinvolt_serial_number": account["serial_number"],
                "host": current.get("host", uuid.uuid4().hex),
                CONF_PORT: current.get(CONF_PORT, 0),
            }
        errors["base"] = "zinvolt_battery_missing" if batteries else "cannot_connect"

    schema = {
        vol.Required(CONF_NAME, default=current.get(CONF_NAME, f"Zinvolt {battery_num}")): str,
        vol.Required(CONF_USERNAME, default=current.get(CONF_USERNAME, "")): str,
        vol.Required(CONF_PASSWORD, default=current.get(CONF_PASSWORD, "")): _PASSWORD,
    }
    return flow.async_show_form(
        step_id=STEP_RECONFIGURE,
        data_schema=vol.Schema(schema),
        errors=errors,
        description_placeholders={"battery_num": str(battery_num)},
    )


class _ZinvoltSetup(DriverSetup):
    def power_ceilings(self, battery_data: dict) -> tuple[int, int]:
        return 2000, 2000


ZINVOLT_SETUP = _ZinvoltSetup(
    steps={STEP_CONNECTION: _connection, STEP_RECONFIGURE: _reconfigure},
    entry_step=STEP_CONNECTION,
    reconfigure_entry_step=STEP_RECONFIGURE,
)
