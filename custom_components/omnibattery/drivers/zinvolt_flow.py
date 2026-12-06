"""Zinvolt cloud config flow."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import voluptuous as vol
from homeassistant.const import CONF_NAME, CONF_PASSWORD, CONF_USERNAME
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


async def _probe(email: str, password: str) -> dict[str, str] | None:
    from .zinvolt import ZinvoltCloudDriver

    return await ZinvoltCloudDriver.probe(email, password)


async def _connection(flow, user_input: dict[str, Any] | None, ctx: SetupContext) -> FlowResult | dict:
    errors: dict[str, str] = {}
    battery_num = flow.battery_index + 1

    if user_input is not None:
        account = await _probe(user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
        if account:
            return {
                CONF_NAME: user_input[CONF_NAME],
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                "brand": "zinvolt",
                "zinvolt_battery_id": account["battery_id"],
                "zinvolt_serial_number": account["serial_number"],
                "host": ctx.battery.get("host") if ctx.battery else uuid.uuid4().hex,
            }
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
        account = await _probe(user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
        if account:
            return {
                CONF_NAME: user_input[CONF_NAME],
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                "brand": "zinvolt",
                "zinvolt_battery_id": account["battery_id"],
                "zinvolt_serial_number": account["serial_number"],
                "host": current.get("host", uuid.uuid4().hex),
            }
        errors["base"] = "cannot_connect"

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
