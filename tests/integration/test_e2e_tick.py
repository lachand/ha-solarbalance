"""End-to-end test: one real coordinator tick drives the full control chain.

Configures a PDL meter, a controllable battery (active control) and a PV
inverter + an on/off load, seeds entity states for an export situation, runs a
tick and asserts the chain produced the expected writes: the battery is told to
charge (zero-injection soaks up the export) and the surplus turns the load on.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.solarbalance import COORDINATOR_KEY, YAML_CONFIG_KEY
from custom_components.solarbalance.const import (
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_LOAD_CONTROL_ENABLED,
    CONF_MAX_RAMP_W,
    CONF_PV_DROP_COMPENSATION_ENABLED,
    CONF_SOC_EQUALISER_ENABLED,
    CONF_ZERO_INJECTION_ENABLED,
    CONF_ZERO_INJECTION_SETPOINT_W,
    DOMAIN,
)
from custom_components.solarbalance.coordinator import SolarBalanceCoordinator
from custom_components.solarbalance.core.models import (
    BatteryRole,
    BatteryState,
    Device,
    Load,
    LoadControlType,
    Meter,
    MeterKind,
    MpptRole,
    MpptState,
    Snapshot,
)

_ENTRY_DATA: dict[str, Any] = {
    CONF_ZERO_INJECTION_ENABLED: True,
    CONF_ZERO_INJECTION_SETPOINT_W: 0,
    CONF_ACTIVE_CONTROL_ENABLED: True,
    CONF_LOAD_CONTROL_ENABLED: True,
    CONF_MAX_RAMP_W: 0,  # disable slew so the first tick reaches the full target
}


def _config() -> tuple[list[Device], list[Meter], list[Load]]:
    devices = [
        Device(
            name="batt",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=3000,
                max_discharge_power_w=3000,
                soc_entity="sensor.batt_soc",
                power_entity="sensor.batt_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.batt_charge",
                discharge_power_setpoint_entity="number.batt_discharge",
            ),
        ),
        Device(name="pv", mppt=MpptRole(peak_power_w=3000, power_entity="sensor.pv_power")),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    loads = [
        Load(
            name="wh",
            control_type=LoadControlType.ON_OFF,
            priority=1,
            nominal_power_w=500,
            switch_entity="switch.water_heater",
            actual_power_entity="sensor.wh_power",
        )
    ]
    return devices, meters, loads


@pytest.mark.asyncio
async def test_full_tick_charges_battery_and_runs_load_on_export(hass: HomeAssistant) -> None:
    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    # Export situation: PV 2000 W, grid -1500 W (exporting), battery idle at 50%.
    hass.states.async_set("sensor.grid_power", "-1500")
    hass.states.async_set("sensor.pv_power", "2000")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "0")
    hass.states.async_set("switch.water_heater", "off")

    number_calls = async_mock_service(hass, "number", "set_value")
    turn_on_calls = async_mock_service(hass, "homeassistant", "turn_on")

    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    snap = coordinator.data
    assert snap is not None
    assert snap.grid_power_w == -1500
    assert snap.pv_total_w == 2000

    # Zero-injection soaks up the export → fleet target is a positive (charge) power.
    assert coordinator.diagnostics.fleet_target_w > 0

    # The battery charge setpoint was written (> 0 W) to its number entity.
    charge_writes = [
        c.data["value"] for c in number_calls if c.data.get("entity_id") == "number.batt_charge"
    ]
    assert charge_writes and charge_writes[-1] > 0

    # The remaining surplus turned the load on.
    assert any("switch.water_heater" in (c.data.get("entity_id") or "") for c in turn_on_calls)


@pytest.mark.asyncio
async def test_curtails_inverter_when_fleet_near_full_and_exporting(hass: HomeAssistant) -> None:
    """A near-full controllable fleet that keeps exporting must curtail the inverter.

    At 94 % (soc_max 95 %) the balancer still "allocates" the surplus, so the
    unallocated residual is ~0. Curtailment must engage on the near-full signal,
    otherwise the export persists forever (the bug this guards against).
    """
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=3000,
                max_discharge_power_w=3000,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                soc_max_pct=95,
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
            mppt=MpptRole(
                peak_power_w=3000,
                power_entity="sensor.stream_pv",
                active_control_enabled=True,
                power_limit_setpoint_entity="number.stream_pv_limit",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)

    # Near-full (94% is within 2% of the 95% ceiling) and exporting 500 W, PV 1500 W.
    hass.states.async_set("sensor.grid_power", "-500")
    hass.states.async_set("sensor.stream_pv", "1500")
    hass.states.async_set("sensor.stream_soc", "94")
    hass.states.async_set("sensor.stream_power", "0")

    number_calls = async_mock_service(hass, "number", "set_value")

    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    # The inverter output limit was lowered below its 3000 W peak.
    assert coordinator.diagnostics.pv_limit_w < 3000
    limit_writes = [
        c.data["value"] for c in number_calls if c.data.get("entity_id") == "number.stream_pv_limit"
    ]
    assert limit_writes and limit_writes[-1] < 3000


@pytest.mark.asyncio
async def test_full_battery_pv_estimated_from_peer_inverter(hass: HomeAssistant) -> None:
    """A full STREAM curtails its own array (reads 0 W solar); the equaliser estimates
    that invisible PV from the peer inverter (same install) so it can still route it."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=2000,
                max_discharge_power_w=2000,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                soc_max_pct=95,
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
            mppt=MpptRole(peak_power_w=1000, power_entity="sensor.stream_pv"),
        ),
        Device(
            name="bk",
            mppt=MpptRole(
                peak_power_w=1000,
                power_entity="sensor.bk_pv",
                active_control_enabled=True,
                power_limit_setpoint_entity="number.bk_limit",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    for eid, val in (
        ("sensor.grid_power", "0"),
        ("sensor.stream_pv", "0"),
        ("sensor.bk_pv", "700"),
        ("sensor.stream_soc", "94"),
        ("sensor.stream_power", "0"),
    ):
        hass.states.async_set(eid, val)
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]

    def _snap(stream_soc: float) -> Snapshot:
        return Snapshot(
            timestamp=datetime.now(UTC),
            grid_power_w=0.0,
            batteries=(BatteryState("stream", soc_pct=stream_soc, power_w=0.0),),
            mppts=(MpptState("stream", power_w=0.0), MpptState("bk", power_w=700.0)),
            inverters=(),
            loads=(),
        )

    # Full STREAM (94% within the 2% near-full margin of 95): its 0 W solar is estimated
    # from the BK's 700 W (equal installed peak) -> ~700 W of routable, invisible PV.
    assert coordinator._estimated_suppressed_pv_w(_snap(94.0)) == pytest.approx(700.0, abs=1.0)
    # Not near full: the STREAM array isn't suppressed → nothing to estimate.
    assert coordinator._estimated_suppressed_pv_w(_snap(50.0)) == 0.0


@pytest.mark.asyncio
async def test_meter_invert_sign_and_multi_mppt_sum(hass: HomeAssistant) -> None:
    """A Huawei-style meter (export positive, import negative) is negated to SB's
    convention, and an inverter with several per-string sensors is summed into one."""
    devices = [
        Device(
            name="indevolt",
            mppt=MpptRole(
                peak_power_w=2000,
                power_entity="sensor.mppt1",
                extra_power_entities=("sensor.mppt2",),
            ),
        ),
    ]
    meters = [
        Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid", invert_sign=True),
    ]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid", "500")  # Huawei: +500 = exporting 500
    hass.states.async_set("sensor.mppt1", "300")
    hass.states.async_set("sensor.mppt2", "450")
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    snap = coordinator.data
    assert snap is not None
    assert snap.grid_power_w == -500  # negated to SB convention (export is negative)
    assert snap.pv_total_w == 750  # 300 + 450 summed across the two strings


@pytest.mark.asyncio
async def test_cloud_charging_latch_has_hysteresis(hass: HomeAssistant) -> None:
    """The 'cloud is charging' state latches: a brief dip between charge bursts holds it
    (so no_charge_floor/no_feed don't flap), and it releases only after a sustained drop."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=2000,
                max_discharge_power_w=2000,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
            ),
        ),
        Device(
            name="jackery",
            battery=BatteryRole(
                capacity_kwh=1.0,
                max_charge_power_w=1000,
                max_discharge_power_w=1000,
                soc_entity="sensor.jackery_soc",
                power_entity="sensor.jackery_power",
                controllable=False,
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    for eid, val in (
        ("sensor.grid_power", "0"),
        ("sensor.stream_soc", "60"),
        ("sensor.stream_power", "0"),
        ("sensor.jackery_soc", "90"),
        ("sensor.jackery_power", "200"),  # cloud charging (> 50 W hysteresis)
    ):
        hass.states.async_set(eid, val)
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    assert coordinator._nc_charging_latch is True

    # Cloud stops; force the smoothed value below the release threshold to simulate a
    # decayed burst. One tick must still hold the latch (dwell), not flap.
    hass.states.async_set("sensor.jackery_power", "0")
    coordinator._nc_charge_smoothed_w = 10.0  # < zi_hysteresis * 0.5 (25)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator._nc_charging_latch is True  # held through the brief dip

    for _ in range(3):  # sustained below threshold past the dwell → release
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator._nc_charging_latch is False


@pytest.mark.asyncio
async def test_cloud_relief_covers_home_when_fleet_higher_at_night(hass: HomeAssistant) -> None:
    """Night anti-round-trip: no PV + a higher-SoC fleet → discharge it to cover the home
    (so the lower cloud battery stops draining into it), capped at the home load."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=2000,
                max_discharge_power_w=2000,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
        ),
        Device(
            name="jackery",
            battery=BatteryRole(
                capacity_kwh=1.0,
                max_charge_power_w=1000,
                max_discharge_power_w=1000,
                soc_entity="sensor.jackery_soc",
                power_entity="sensor.jackery_power",
                controllable=False,  # cloud / non-controllable
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    for eid, val in (
        ("sensor.grid_power", "0"),
        ("sensor.stream_soc", "79"),
        ("sensor.stream_power", "400"),
        ("sensor.jackery_soc", "28"),
        ("sensor.jackery_power", "-650"),
    ):
        hass.states.async_set(eid, val)
    entry = MockConfigEntry(domain=DOMAIN, data={**_ENTRY_DATA, CONF_SOC_EQUALISER_ENABLED: True})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]

    def _snap(stream_soc: float) -> Snapshot:
        return Snapshot(
            timestamp=datetime.now(UTC),
            grid_power_w=0.0,
            batteries=(
                BatteryState("stream", soc_pct=stream_soc, power_w=400.0),  # charging (round-trip)
                BatteryState("jackery", soc_pct=28.0, power_w=-650.0),  # cloud discharging
            ),
            mppts=(),
            inverters=(),
            loads=(),
        )

    # No PV, fleet 79% well above cloud 28%: cover the home = 0 + 0 - (400 - 650) = 250 W.
    assert coordinator._cloud_relief_w(_snap(79.0), controllable_mppt_w=0.0) == pytest.approx(
        250.0, abs=1.0
    )
    # Daytime (PV present) → handled by PV-routing, not cloud-relief.
    assert coordinator._cloud_relief_w(_snap(79.0), controllable_mppt_w=500.0) == 0.0
    # Fleet not higher than the cloud → never drain it into the cloud.
    assert coordinator._cloud_relief_w(_snap(20.0), controllable_mppt_w=0.0) == 0.0


@pytest.mark.asyncio
async def test_time_remaining_estimates(hass: HomeAssistant) -> None:
    """time_to_full is a positive estimate while charging; time_to_empty is None then."""
    devices = [
        Device(
            name="batt",
            battery=BatteryRole(
                capacity_kwh=10.0,
                max_charge_power_w=3000,
                max_discharge_power_w=3000,
                soc_entity="sensor.batt_soc",
                power_entity="sensor.batt_power",
                soc_max_pct=100,
                soc_min_pct=10,
                controllable=True,
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    # 50 % of a 10 kWh (0.95 usable ratio) pack, charging at 1000 W.
    hass.states.async_set("sensor.grid_power", "-1000")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "1000")  # + = charging
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    # ~4.75 kWh to full / 1 kW ≈ 4.75 h; not discharging → empty estimate is N/A.
    assert coordinator.time_to_full_h is not None and coordinator.time_to_full_h > 0.0
    assert coordinator.time_to_empty_h is None


@pytest.mark.asyncio
async def test_velocity_form_loop_does_not_wind_up_past_charge_rate(hass: HomeAssistant) -> None:
    """Anti-windup: a surplus beyond the battery's charge *rate* (not its SoC) must not
    wind the velocity-form loop up. The loop base stays bounded near max_charge_power
    instead of running away (which reported the fleet saturated and curtailed PV far
    from full)."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=500,  # small charge *rate*
                max_discharge_power_w=500,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                soc_max_pct=95,
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
                mode_setpoint_entity="select.stream_mode",  # → velocity-form ZI
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    # Far from full (50 %) but a big, persistent 2500 W export — far beyond the 500 W
    # charge rate. The harness doesn't move the grid in response, so the loop keeps
    # being asked to charge more; anti-windup must cap the loop base at the rate.
    hass.states.async_set("sensor.grid_power", "-2500")
    hass.states.async_set("sensor.stream_soc", "50")
    hass.states.async_set("sensor.stream_power", "0")
    hass.states.async_set("select.stream_mode", "self_powered")
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    for _ in range(12):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    # Bounded at the physical charge rate (500 W), not wound up into the thousands.
    assert 0.0 < coordinator._last_total_power_w <= 510.0


@pytest.mark.asyncio
async def test_near_full_has_release_hysteresis(hass: HomeAssistant) -> None:
    """Once near-full engages, a SoC dipping just under the margin must not release it
    (which would flip the PV limit / no-charge floor and hunt). It stays latched until
    the SoC drops a further hysteresis band."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=3000,
                max_discharge_power_w=3000,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                soc_max_pct=95,
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
            mppt=MpptRole(
                peak_power_w=3000,
                power_entity="sensor.stream_pv",
                active_control_enabled=True,
                power_limit_setpoint_entity="number.stream_pv_limit",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid_power", "-500")  # exporting
    hass.states.async_set("sensor.stream_pv", "1500")
    hass.states.async_set("sensor.stream_soc", "94")  # within 2% of 95 → engage
    hass.states.async_set("sensor.stream_power", "0")
    async_mock_service(hass, "number", "set_value")
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    assert coordinator._curtail_near_full is True

    # SoC dips to 92% — below the 2% engage margin (93) but within the 3% release
    # hysteresis (90): the latch must hold (no flip → no hunting).
    hass.states.async_set("sensor.stream_soc", "92")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator._curtail_near_full is True


@pytest.mark.asyncio
async def test_cloud_charge_signal_is_smoothed_across_ticks(hass: HomeAssistant) -> None:
    """A cloud battery's charge bursts are EMA-smoothed before the cloud guards.

    A single burst tick must move the smoothed signal by only ~alpha (≈0.2), not the
    full value, so a 30 s Jackery blip cannot chop the fleet (the morning-yoyo fix).
    """
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=2300,
                max_discharge_power_w=2300,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
        ),
        Device(
            name="jackery",
            battery=BatteryRole(
                capacity_kwh=2.0,
                max_charge_power_w=1000,
                max_discharge_power_w=1000,
                soc_entity="sensor.jackery_soc",
                power_entity="sensor.jackery_power",
                controllable=False,
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid_power", "0")
    hass.states.async_set("sensor.stream_soc", "50")
    hass.states.async_set("sensor.stream_power", "0")
    hass.states.async_set("sensor.jackery_soc", "60")
    hass.states.async_set("sensor.jackery_power", "0")  # not charging at setup

    async_mock_service(hass, "number", "set_value")
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    assert coordinator._nc_charge_smoothed_w == pytest.approx(0.0, abs=1.0)

    # One burst tick: the EMA must damp 600 W down to ~0.2*600, not jump to 600.
    hass.states.async_set("sensor.jackery_power", "600")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert 0.0 < coordinator._nc_charge_smoothed_w < 600.0
    assert coordinator._nc_charge_smoothed_w == pytest.approx(120.0, abs=25.0)


@pytest.mark.asyncio
async def test_pv_drop_detected_and_compensated(hass: HomeAssistant) -> None:
    """A sudden PV drop sets the diagnostic and (opt-in) makes the fleet discharge."""
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=5.0,
                max_charge_power_w=2300,
                max_discharge_power_w=2300,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
            ),
            mppt=MpptRole(peak_power_w=3000, power_entity="sensor.stream_pv"),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    # PV covering the house: grid ~0, fleet idle.
    hass.states.async_set("sensor.grid_power", "0")
    hass.states.async_set("sensor.stream_pv", "2000")
    hass.states.async_set("sensor.stream_soc", "50")
    hass.states.async_set("sensor.stream_power", "0")

    async_mock_service(hass, "number", "set_value")
    entry = MockConfigEntry(
        domain=DOMAIN, data={**_ENTRY_DATA, CONF_PV_DROP_COMPENSATION_ENABLED: True}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    assert coordinator.diagnostics.pv_drop_w == 0.0  # steady → no drop

    # Cloud: PV collapses, the house now imports.
    hass.states.async_set("sensor.stream_pv", "200")
    hass.states.async_set("sensor.grid_power", "1800")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.diagnostics.pv_drop_w > 0.0  # drop detected
    assert coordinator.diagnostics.fleet_target_w < 0.0  # fleet told to discharge


@pytest.mark.asyncio
async def test_dry_run_computes_but_never_writes(hass: HomeAssistant) -> None:
    """In dry-run the engine decides (fleet target set) but writes nothing."""
    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    hass.states.async_set("sensor.grid_power", "-1500")  # export → would charge + run load
    hass.states.async_set("sensor.pv_power", "2000")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "0")
    hass.states.async_set("switch.water_heater", "off")

    number_calls = async_mock_service(hass, "number", "set_value")
    turn_on_calls = async_mock_service(hass, "homeassistant", "turn_on")

    entry = MockConfigEntry(domain=DOMAIN, data={**_ENTRY_DATA, "dry_run": True})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    # The decision is still computed (battery would charge on the export)...
    assert coordinator.diagnostics.fleet_target_w > 0
    # ...but nothing was written to hardware.
    assert not number_calls
    assert not turn_on_calls


@pytest.mark.asyncio
async def test_full_tick_force_charge_is_grid_backed(hass: HomeAssistant) -> None:
    """A forced load draws from the grid; the battery is not discharged to feed it."""
    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    # Night, no PV: the load (wh) already draws its 500 W, so the grid carries
    # house + load. Battery idle at 50 %.
    hass.states.async_set("sensor.grid_power", "800")  # 300 house + 500 load
    hass.states.async_set("sensor.pv_power", "0")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "500")
    hass.states.async_set("switch.water_heater", "on")

    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "homeassistant", "turn_on")

    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    coordinator.request_force_charge_load("wh")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    # Grid-only feed-forward cancels the load's 500 W: the battery still discharges
    # to cover the ~300 W house, but NOT the load — so the target is well above the
    # -480 W (0.6 * 800) it would be if the loop tried to zero the full grid import.
    target = coordinator.diagnostics.fleet_target_w
    assert -300.0 < target <= 0.0


@pytest.mark.asyncio
async def test_full_tick_off_peak_load_not_turned_on(hass: HomeAssistant) -> None:
    """An off-peak-only load is not switched on outside a cheap window, even on surplus."""
    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    # Big export → dispatch would normally turn the load on.
    hass.states.async_set("sensor.grid_power", "-1500")
    hass.states.async_set("sensor.pv_power", "2000")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "0")
    hass.states.async_set("switch.water_heater", "off")

    async_mock_service(hass, "number", "set_value")
    turn_on_calls = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")

    # Flat tariff above the cheap threshold (0.15) → never a cheap window.
    entry = MockConfigEntry(domain=DOMAIN, data={**_ENTRY_DATA, "import_price": 0.30})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    turn_on_calls.clear()  # ignore the initial setup tick
    coordinator.set_off_peak_only("wh", True)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    # Despite the surplus, the off-peak guard keeps the load off.
    assert not any("switch.water_heater" in (c.data.get("entity_id") or "") for c in turn_on_calls)
    assert coordinator.load_status("wh") == "off_peak_wait"


@pytest.mark.asyncio
async def test_full_tick_force_charge_turns_switch_on(hass: HomeAssistant) -> None:
    """Force-charge turns the load on even with no surplus."""
    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    hass.states.async_set("sensor.grid_power", "300")  # importing, no surplus
    hass.states.async_set("sensor.pv_power", "0")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "0")
    hass.states.async_set("switch.water_heater", "off")

    async_mock_service(hass, "number", "set_value")
    turn_on_calls = async_mock_service(hass, "homeassistant", "turn_on")

    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    coordinator.request_force_charge_load("wh")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert any("switch.water_heater" in (c.data.get("entity_id") or "") for c in turn_on_calls)
    assert coordinator.load_status("wh") == "force_charge"


@pytest.mark.asyncio
async def test_anti_yoyo_freezes_zi_over_consecutive_ticks(hass: HomeAssistant) -> None:
    """While settling, the ZI loop is frozen: the one-shot feed-forward then 0."""
    from custom_components.solarbalance.core.controllers.load_settle import SettleState

    devices, meters, loads = _config()
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, loads, None, None)

    hass.states.async_set("sensor.grid_power", "1000")  # importing → PI would react
    hass.states.async_set("sensor.pv_power", "0")
    hass.states.async_set("sensor.batt_soc", "50")
    hass.states.async_set("sensor.batt_power", "0")
    hass.states.async_set("sensor.wh_power", "0")
    hass.states.async_set("switch.water_heater", "off")
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")

    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]
    coordinator._settle_state = SettleState(ticks_remaining=2, feedforward_w=500.0)

    # Tick 1: ZI frozen, correction = the one-shot feed-forward (not the PI value).
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.diagnostics.zero_injection_correction_w == pytest.approx(500.0)
    assert coordinator._settle_state.ticks_remaining == 1

    # Tick 2: still frozen, feed-forward exhausted (0), window about to close.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.diagnostics.zero_injection_correction_w == pytest.approx(0.0)
    assert coordinator._settle_state.ticks_remaining == 0


@pytest.mark.asyncio
async def test_load_step_with_a_delayed_actuator_does_not_export(hass: HomeAssistant) -> None:
    """Replay of the 2026-12-20 15:09 episode: an ~860 W load appears, the STREAM answers
    one 10 s tick late (about what a BLE write takes) and the meter only sees it then.
    The velocity-form loop used to ramp +350 W/tick to the 2300 W cap and export
    0.9-1.4 kW; it must now stay near zero."""
    delay_ticks = 1
    house_w = 860.0
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=2.0,
                max_charge_power_w=1050,
                max_discharge_power_w=2300,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
                mode_setpoint_entity="select.stream_mode",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid_power", str(house_w))
    hass.states.async_set("sensor.stream_soc", "60")
    hass.states.async_set("sensor.stream_power", "0")
    hass.states.async_set("select.stream_mode", "self_powered")
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    entry = MockConfigEntry(domain=DOMAIN, data={**_ENTRY_DATA, CONF_MAX_RAMP_W: 800})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]

    commands: list[float] = []
    grid_history: list[float] = []
    for _ in range(40):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        commands.append(max(0.0, -(coordinator._last_total_power_w or 0.0)))
        delivered_w = commands[-1 - delay_ticks] if len(commands) > delay_ticks else 0.0
        grid_w = house_w - delivered_w
        grid_history.append(grid_w)
        hass.states.async_set("sensor.grid_power", f"{grid_w:.1f}")
        hass.states.async_set("sensor.stream_power", f"{-delivered_w:.1f}")

    print("GRID", [round(g) for g in grid_history[:14]])
    assert min(grid_history) > -300.0, f"exported {min(grid_history):.0f} W"
    assert abs(grid_history[-1]) < 150.0


@pytest.mark.asyncio
async def test_load_switching_off_is_answered_without_a_long_export(hass: HomeAssistant) -> None:
    """A ~1 kW radiator cycling off (2026-12-20 16:11: -785 W, cut over ~40 s because the
    volatility damper smoothed the real step away). The export must be short."""
    delay_ticks = 1
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=2.0,
                max_charge_power_w=1050,
                max_discharge_power_w=2300,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
                mode_setpoint_entity="select.stream_mode",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid_power", "1000")
    hass.states.async_set("sensor.stream_soc", "60")
    hass.states.async_set("sensor.stream_power", "0")
    hass.states.async_set("select.stream_mode", "self_powered")
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    entry = MockConfigEntry(domain=DOMAIN, data={**_ENTRY_DATA, CONF_MAX_RAMP_W: 800})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]

    commands: list[float] = []
    exported_wh = 0.0
    for tick in range(60):
        house_w = 1000.0 if tick < 25 else 0.0
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        commands.append(max(0.0, -(coordinator._last_total_power_w or 0.0)))
        delivered_w = commands[-1 - delay_ticks] if len(commands) > delay_ticks else 0.0
        grid_w = house_w - delivered_w
        if tick >= 25:
            exported_wh += max(0.0, -grid_w) * 10.0 / 3600.0
        hass.states.async_set("sensor.grid_power", f"{grid_w:.1f}")
        hass.states.async_set("sensor.stream_power", f"{-delivered_w:.1f}")

    # The step is seen at tick 26: the discharge must be cut at once (more than halved),
    # not after the damper and the median have smoothed the step away.
    assert commands[26] < 0.5 * commands[25]
    assert exported_wh < 14.0, f"exported {exported_wh:.1f} Wh after the load stopped"


@pytest.mark.asyncio
async def test_load_switching_off_with_a_slow_ramping_actuator(hass: HomeAssistant) -> None:
    """The 2026-12-20 16:40 OFF: the STREAM took ~35 s to ramp down, the command was capped
    by kp and max_ramp and the in-flight prediction then held the correction at zero, so a
    ~450 W export lasted 30 s. An export is answered in full, and not overshot into import."""
    delay_ticks = 1
    ramp_w_per_tick = 150.0
    devices = [
        Device(
            name="stream",
            battery=BatteryRole(
                capacity_kwh=2.0,
                max_charge_power_w=1050,
                max_discharge_power_w=2300,
                soc_entity="sensor.stream_soc",
                power_entity="sensor.stream_power",
                controllable=True,
                active_control_enabled=True,
                charge_power_setpoint_entity="number.stream_charge",
                discharge_power_setpoint_entity="number.stream_discharge",
                mode_setpoint_entity="select.stream_mode",
            ),
        ),
    ]
    meters = [Meter(name="pdl", kind=MeterKind.PDL, power_entity="sensor.grid_power")]
    hass.data.setdefault(DOMAIN, {})[YAML_CONFIG_KEY] = (devices, meters, [], None, None)
    hass.states.async_set("sensor.grid_power", "1000")
    hass.states.async_set("sensor.stream_soc", "60")
    hass.states.async_set("sensor.stream_power", "0")
    hass.states.async_set("select.stream_mode", "self_powered")
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: SolarBalanceCoordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR_KEY]

    commands: list[float] = []
    delivered_w = 0.0
    exported_wh = 0.0
    imported_wh = 0.0
    for tick in range(70):
        house_w = 1000.0 if tick < 30 else 0.0
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        commands.append(max(0.0, -(coordinator._last_total_power_w or 0.0)))
        wanted_w = commands[-1 - delay_ticks] if len(commands) > delay_ticks else 0.0
        delivered_w += max(-ramp_w_per_tick, min(ramp_w_per_tick, wanted_w - delivered_w))
        grid_w = house_w - delivered_w
        if tick >= 30:
            exported_wh += max(0.0, -grid_w) * 10.0 / 3600.0
            imported_wh += max(0.0, grid_w) * 10.0 / 3600.0
        hass.states.async_set("sensor.grid_power", f"{grid_w:.1f}")
        hass.states.async_set("sensor.stream_power", f"{-delivered_w:.1f}")

    assert exported_wh < 12.0, f"exported {exported_wh:.1f} Wh after the load stopped"
    assert imported_wh < 8.0, f"imported {imported_wh:.1f} Wh: the answer overshot"
