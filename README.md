# SolarBalance

> Home Energy Management System (HEMS) for Home Assistant — vendor-agnostic, configurable, and ready to grow with your setup.

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.13+](https://img.shields.io/badge/python-3.13+-blue.svg)](https://www.python.org/downloads/)

SolarBalance orchestrates photovoltaic production, battery storage, and electrical loads in your home to meet one or several energy goals (self-consumption, cost minimization, autonomy, hardware longevity), while adapting to dynamic context (tariffs, weather, grid alerts).

> **Status**: stable **v2.0.7**; pre-release **v2.0.8-beta100** (enable beta versions in HACS) brings a **redesigned panel and Lovelace card** in the Signature design (four tabs, state by colour + shape + label, light / dark / high-contrast themes) on top of **Wave 4 — predictive**: a learned hour-of-day **consumption forecast** now feeds the planner, and **anticipatory PV curtailment** pre-brakes the array from the forecast before the batteries fill. Core engine, all strategies, **active hardware control** (incl. mode-switch batteries like the EcoFlow STREAM), a **device-preset add wizard** (auto-detects matching entities), zero-injection (auto-tuned, AC-output-aware), the **SoC equaliser** (PV-gated), watchdog, services and Lovelace examples are functional. The consumption profile is **recorder-seeded** (accurate from day one) and refined online. Next in Wave 4: real-time PV-drop detection, battery-health throttling.

## Highlights

- **Signature interface** — the sidebar panel has four tabs (**Maintenant**, **Pilotage**, **Batteries**, **Santé**) under a live-measures strip, and the Lovelace card shares the same drawing. Every state is told by colour, a shape of its own and a label; every chart series by stroke and marker as well as hue. Light, dark and high-contrast (AAA) themes, self-hosted fonts, nothing loaded from the Internet.
- **Vendor-agnostic** — declare any inverter, battery or charger via Home Assistant entity mapping. Tested with Ecoflow, Jackery; works with Victron, Deye, etc.
- **No-YAML configuration** — add batteries, inverters, meters and loads from the UI (integration → **Add**), each as an editable sub-entry. Existing YAML is migrated automatically on first start.
- **Multi-strategy arbitration** — order strategies by priority (self-consumption, cost-min, backup, longevity, peak-shaving, revenue-max) and let the arbiter combine them.
- **Zero-injection regulation** — software PI controller targeting your grid meter (Shelly 3EM or any signed-power sensor at the PDL), with an anti-yoyo settle window when a big load drops. Optional **balance-point hysteresis** gives the loop two thresholds instead of one, sized from the actuator's own lag, so an error hovering at the deadband stops flipping it between regulating and idle every tick — widened on the import side only, never on export. Optional **actuator-lag loop tuning** derives the proportional gain from the same lag, so a slow box (STREAM ~30 s over BLE) starts calm instead of overshooting while commands are still in flight.
- **Active control (v2)** — optionally write charge/discharge/mode setpoints to your batteries and curtail a micro-inverter, through the single `ActiveControlPublisher` (off by default, per-device opt-in).
- **SoC equaliser** — indirectly steer a non-controllable (e.g. cloud) battery toward the controllable fleet's mean SoC via the zero-injection setpoint; proportional, slow, dead-time-aware (no pumping).
- **Anticipatory curtailment** — reactive curtailment can only trim PV *after* an export is measured, so a fast solar rise into a full fleet spills a transient. SolarBalance projects a **sink budget** (all batteries — cloud ones included — plus the commandable loads) against the PV+consumption forecast and pre-brakes the inverter *before* the surplus lands. It never throws away solar while a sink still has room, and only ever lowers the PV limit (opt-in).
- **Battery mapping flexibility** — declare battery power as a single signed sensor *or* a separate charge + discharge pair; capacity-weighted (energy-true) average SoC, plus remaining/usable energy sensors (kWh).
- **Per-load controls** — each load gets switches: **Charge now** (grid-backed force charge, battery spared), **Keep running** (exempt from shedding), **Off-peak only** (run only in cheap/HC/non-red windows). Reachable from the panel too.
- **Tariffs** — flat / HC-HP / EDF Tempo / spot (Nordpool/EPEX), in YAML or UI; cost & savings tracking with month/year cumulative sensors wired to the HA Energy dashboard.
- **Storm mode** — automatic SoC ramp-up on Météo-France weather warnings.
- **Forecast-aware** — integrates with existing Solcast / Forecast.Solar / OpenMeteo PV forecasts.
- **Link health** — every entity the loop depends on is scored over a rolling 24 h: availability, median age, longest gap, dropout count. The score weighs the *longest gap* on top of the rate, because 3 % of readings lost in one 40-minute hole stops the house regulating while the same 3 % scattered costs nothing. Surfaces the weakest link, not an average.
- **Orchestration gain** — a shadow controller with the same hardware limits runs plain self-consumption against the same house and the same production, priced at the same tariff. The gap between the two bills (with each side's remaining charge settled) is what the orchestration is actually worth — a stricter question than "what do the panels save?".
- **Installation health score** — one 0-100 number aggregating link health, the plausibility guard, config issues, meter source and degraded mode, with the reasons for any shortfall — so "should I be worried?" is one glance.
- **Anomaly timeline** — a short, de-duplicated log of the notable incidents (meter lost/recovered, impossible reading rejected, link down, unusual appliance cycle) in one place, instead of scrolling the logbook.
- **Diagnostics** — `config_health` binary sensor + persistent notifications for config mistakes (zero battery capacity, missing `min_charge_w`…), plus a downloadable HA diagnostics export.
- **Appliance cycle learning** — declare washing-machine / dishwasher power sensors and SolarBalance learns each program's power curve, energy and duration, then advises when running one would be covered by the sun, **and what it costs** (euros now vs euros saved by waiting for the sun, at your tariff). On a smart-plug setup (no program signal) cycles all start as `unknown`; **label them with the `solarbalance.label_last_cycle` service** (name just the last wash you ran so a 40° and a 20° separate one cycle at a time) or `solarbalance.rename_appliance_program` (rename a whole bucket). The panel no longer lists appliances; the advice stays in `sensor.solarbalance_appliance_advice`.
- **Battery health from real throughput** — measured **round-trip efficiency** (energy out / energy in, corrected for the charge still stored) and **equivalent full cycles**, giving a State-of-Health estimate even for packs that expose no vendor cycle count.
- **HA services** — `pause`, `resume`, `force_charge`, `force_discharge`, `force_charge_load`, `cancel_force_charge_load`, `set_mode`, `activate_storm_mode`, `rename_appliance_program`, `label_last_cycle` callable from automations or the dashboard.

## Installation

### HACS (recommended once published)

1. HACS → Integrations → Custom repositories → add `https://github.com/lachand/ha-solarbalance` (Integration).
2. Install **SolarBalance**.
3. Restart Home Assistant.
4. Settings → Devices & Services → Add Integration → search "SolarBalance".

### Manual

Copy `custom_components/solarbalance/` into your HA `custom_components/` folder and restart.

## Quick start

Minimal `configuration.yaml` snippet declaring one Ecoflow station as a battery+MPPT+inverter device, and a Shelly 3EM as the grid meter:

```yaml
solarbalance:
  devices:
    - name: ecoflow_living_room
      roles:
        battery:
          capacity_kwh: 3.6
          max_charge_power_w: 1800
          max_discharge_power_w: 1800
          soc_entity: sensor.ecoflow_living_room_soc
          power_entity: sensor.ecoflow_living_room_battery_power
          power_sign_convention: charge_positive
        mppt:
          peak_power_w: 1000
          power_entity: sensor.ecoflow_living_room_solar_input
        inverter:
          nominal_power_w: 2400
          ac_output_power_entity: sensor.ecoflow_living_room_ac_output
  meters:
    - name: pdl
      kind: pdl
      power_entity: sensor.shelly_3em_total_power
```

YAML is optional: you can instead add every device/meter/load from the UI
(integration → **Add a battery / inverter / load / meter**) and edit them later
with the ✏️ button. Global parameters live in the integration's **Configure**
options, split into **Regulation & behaviours / PV forecast / Tariff & prices**.

Full guide: [`docs/getting-started.md`](docs/getting-started.md).

## Documentation

- [Specifications](docs/SPECIFICATIONS.md) — full design document
- [Configuration reference](docs/configuration-reference.md) — every option (UI + YAML)
- [Getting started](docs/getting-started.md) — first setup in 15 minutes
- [Device mapping](docs/device-mapping.md) — guide per equipment type
- [Strategies](docs/strategies.md) — algorithm details
- [API reference](docs/api.md) — services and exposed entities
- [Troubleshooting](docs/troubleshooting.md)
- [Backlog & roadmap](docs/BACKLOG.md) — planned features and implementation order

## Contributing

Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Please read the [Code of Conduct](CODE_OF_CONDUCT.md) first.

## License

Apache 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
