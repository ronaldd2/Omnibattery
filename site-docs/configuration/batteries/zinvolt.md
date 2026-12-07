# Zinvolt Power

Zinvolt Power uses the Zinvolt cloud API to report battery state and apply charge/discharge limits.

## Before you start

- Keep the Zinvolt account credentials available.
- Use the same account that owns the Zinvolt battery.
- Allow the integration to poll every five seconds.

When adding or editing a Zinvolt battery in Omnibattery's battery options, all
other batteries on the account are discovered and added as separate battery
slots. You will be asked to confirm limits and, where required, a phase for each
one. Existing slots keep their Zinvolt battery ID and settings, regardless of
the order returned by the cloud. The integration supports at most ten batteries
in total. Credential reconfiguration alone does not add new slots; use the
battery options to discover additional devices.

Early discovery builds omitted an internal `port` field and could fail at
startup with `KeyError: 'port'`. Updated builds repair saved Zinvolt entries
automatically on reload, preserving battery identities and settings.

## What it reports

The driver reports state of charge, photovoltaic power and battery power estimated from the API's `power_socket_output`. Positive battery power means charging; negative means discharging. Inverter state is inferred from this power reading rather than reported by the device.

Socket power is an AC-side measurement, not a direct measurement of battery-cell power. With solar connected, it may include solar flowing through the socket and may not reflect the battery's actual charge or discharge. Verify the readings before relying on automatic control or energy estimates.

## Control behavior

Each battery has a **Zinvolt Mode** selector. The default `automatic` option lets Omnibattery select the native mode. The **Smart Mode** diagnostic sensor reports the cloud's actual mode.

Selecting `dynamic`, `self_use`, `fast_discharge`, `fast_charge`, or `connected_solar_panels` instead gives manual ownership to the user or an automation. The selector then reports the cloud mode; unsupported modes show as unknown. Select `automatic` to resume automatic control. This ownership choice is stored across restarts. Synthetic charge-only, discharge-only and inactive modes are not provided.

For example, replace the entity ID below with the selector for your battery:

```yaml
action: select.select_option
target:
  entity_id: select.your_battery_zinvolt_mode
data:
  option: self_use
```

In automatic mode, Omnibattery uses its requested charge/discharge watts and the battery's configured per-direction maximum:

- At 100% of the configured maximum, it selects `fast_charge` (CHARGED) or `fast_discharge` (PERFORMANCE). These modes use the device maximum as the active limit, just like self-use; the opposite limit is zero. Requested watts determine mode transitions, not the API power limits.
- Below 90% of the maximum, it returns to `self_use`. In self-use, the active limit is 2000 W for charging or the device's maximum output for discharge (at most 2000 W); the other limit is zero. A reversal below the opposite maximum also returns to self-use.
- After approximately 60 seconds continuously at zero, polling clears both limits and selects `connected_solar_panels` (FEED). Until then the previous limits and mode remain active, so the battery can continue charging or discharging. A nonzero request cancels the idle countdown.
- In FEED, requests up to and including 30 W keep both limits zero. A request above 30 W returns to self-use, or selects a forced mode if it reaches the configured maximum.

Nonzero automatic mode changes require the requested target mode to remain unchanged
for 90 seconds. Limits remain zero while FEED is active or while an opposite
forced mode is active. The transition happens on a subsequent poll; manual mode
selection and explicit standby are not delayed. Cloud mode readback can
lag, so a successful mode write is not retried for 90 seconds unless the target
changes. Mode changes made outside Omnibattery may be overridden in automatic mode.

The idle transition is performed on the next poll after the delay; it cannot run while Home Assistant or the cloud is unavailable. The device's locked output limit is respected. Clearing both limits does not guarantee that the device stops solar output in every mode.

In manual mode, Omnibattery does not change the selected mode. It sets the active limit to the device maximum on every nonzero request and clears both limits immediately at zero. Selecting a manual mode while an automatic zero request is pending also clears the limits immediately. Select a compatible mode: a limit does not force the device to charge or discharge in every mode. Mode and limits may also be changed outside Omnibattery and are refreshed from the cloud.

These rules apply to manual and scheduled commands as well as ordinary control. Requested watts remain visible in Omnibattery but can differ from the API limits. The device may move more power than requested or configured: Omnibattery's battery, system, grid-import and phase power limits cannot reliably constrain it. Fleet allocation may also cause cross-charging with another battery. Use only for supervised testing.

This is cloud control, not a local safety interlock. Omnibattery cannot stop or enforce limits when Home Assistant or Zinvolt Cloud is unavailable.
