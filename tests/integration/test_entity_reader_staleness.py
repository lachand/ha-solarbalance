"""Battery staleness detection in EntityReader (SoC and power sources)."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solarbalance.adapters.entity_reader import EntityReader
from custom_components.solarbalance.core.models import BatteryRole, Device


def _cloud_device() -> Device:
    return Device(
        name="cloud",
        battery=BatteryRole(
            capacity_kwh=2.0,
            max_charge_power_w=1000,
            max_discharge_power_w=1000,
            soc_entity="sensor.soc",
            power_entity="sensor.pow",
            soc_min_pct=10,
            controllable=False,
        ),
    )


def _state(value: object, age_s: float, reported_age_s: float | None = None) -> SimpleNamespace:
    now = dt_util.utcnow()
    return SimpleNamespace(
        state=str(value),
        attributes={},
        last_updated=now - timedelta(seconds=age_s),
        last_reported=now - timedelta(seconds=age_s if reported_age_s is None else reported_age_s),
    )


def _reader(states: dict[str, SimpleNamespace]) -> EntityReader:
    return EntityReader(
        MagicMock(),
        [_cloud_device()],
        [],
        state_getter=lambda eid: states.get(eid),
    )


def test_stale_soc_flags_battery_even_when_power_is_fresh() -> None:
    # The user's Jackery case: SoC entity timed out (age > 300 s) while power kept
    # updating. The equaliser steers on SoC, so this must be flagged stale.
    reader = _reader({"sensor.soc": _state(34, 400), "sensor.pow": _state(-100, 5)})
    batt = reader._read_batteries()[0]
    assert batt.available is True  # SoC still reports a (frozen) value
    assert batt.stale is True


def test_fresh_battery_is_not_stale() -> None:
    reader = _reader({"sensor.soc": _state(34, 10), "sensor.pow": _state(-100, 5)})
    batt = reader._read_batteries()[0]
    assert batt.stale is False


def test_stale_power_still_flags_when_soc_fresh() -> None:
    # Original behaviour preserved: an old power source alone marks stale.
    reader = _reader({"sensor.soc": _state(34, 10), "sensor.pow": _state(-100, 400)})
    batt = reader._read_batteries()[0]
    assert batt.stale is True


def _stream_pair() -> list[Device]:
    # Two STREAM batteries whose *system* power hops between two sensors: both list the
    # same candidate set, so the reader follows whichever is live and the ÷2 dedup keeps
    # the fleet sum counting it once.
    def _dev(name: str, soc: str) -> Device:
        return Device(
            name=name,
            battery=BatteryRole(
                capacity_kwh=1.9,
                max_charge_power_w=1050,
                max_discharge_power_w=2300,
                soc_entity=soc,
                power_entity="sensor.sys_a",
                extra_power_entities=("sensor.sys_b",),
                soc_min_pct=10,
                controllable=True,
            ),
        )

    return [_dev("s1", "sensor.soc1"), _dev("s2", "sensor.soc2")]


def test_battery_power_follows_live_candidate_and_dedups() -> None:
    devs = _stream_pair()
    fresh = {"sensor.soc1": _state(50, 5), "sensor.soc2": _state(50, 5)}
    # System power currently lives on sensor.sys_b (=1000); sys_a is unavailable.
    states = {**fresh, "sensor.sys_b": _state(1000, 5)}
    reader = EntityReader(MagicMock(), devs, [], state_getter=lambda eid: states.get(eid))
    batts = reader._read_batteries()
    # Each device reads the live candidate /2 → fleet sum == system total (1000), once.
    assert batts[0].power_w == 500.0
    assert batts[1].power_w == 500.0
    assert not batts[0].stale and not batts[1].stale

    # It hops to sensor.sys_a (=800); sys_b now gone. Still followed, still ÷2.
    states = {**fresh, "sensor.sys_a": _state(800, 5)}
    reader = EntityReader(MagicMock(), devs, [], state_getter=lambda eid: states.get(eid))
    batts = reader._read_batteries()
    assert batts[0].power_w == 400.0
    assert batts[1].power_w == 400.0


@pytest.mark.parametrize(
    ("sys_a", "sys_b", "expected_w"),
    [
        (_state(0, 5), _state(-900, 5), -450.0),
        (_state(0, 5), _state(-900, 3600), 0.0),
        (_state(-600, 5), _state(0, 5), -300.0),
        (_state(0, 5), _state(0, 5), 0.0),
    ],
)
def test_a_silent_twin_at_zero_does_not_hide_the_live_system_power(
    sys_a: SimpleNamespace, sys_b: SimpleNamespace, expected_w: float
) -> None:
    devs = _stream_pair()
    states = {
        "sensor.soc1": _state(50, 5),
        "sensor.soc2": _state(50, 5),
        "sensor.sys_a": sys_a,
        "sensor.sys_b": sys_b,
    }
    reader = EntityReader(MagicMock(), devs, [], state_getter=lambda eid: states.get(eid))
    assert reader._read_batteries()[0].power_w == expected_w


def test_battery_staleness_still_reads_last_updated() -> None:
    # An unchanged cloud SoC that keeps being rewritten is exactly the frozen reading the
    # staleness check exists to catch, so only the link-health score uses last_reported.
    reader = _reader(
        {"sensor.soc": _state(34, 400, reported_age_s=5), "sensor.pow": _state(-100, 5)}
    )
    assert reader._read_batteries()[0].stale is True


def _ble_device() -> Device:
    return Device(
        name="ble",
        battery=BatteryRole(
            capacity_kwh=2.0,
            max_charge_power_w=1000,
            max_discharge_power_w=1000,
            soc_entity="sensor.soc",
            power_entity="sensor.pow",
            soc_min_pct=10,
            controllable=True,
        ),
    )


def test_controllable_battery_soc_parked_between_1_percent_steps_is_not_stale() -> None:
    # A STREAM over BLE moves its SoC in 1 % steps: unchanged for 10 min, still reported.
    states = {"sensor.soc": _state(34, 600, reported_age_s=5), "sensor.pow": _state(-100, 5)}
    reader = EntityReader(
        MagicMock(), [_ble_device()], [], state_getter=lambda eid: states.get(eid)
    )
    assert reader._read_batteries()[0].stale is False


def test_controllable_battery_soc_no_longer_reported_is_stale() -> None:
    states = {"sensor.soc": _state(34, 600), "sensor.pow": _state(-100, 5)}
    reader = EntityReader(
        MagicMock(), [_ble_device()], [], state_getter=lambda eid: states.get(eid)
    )
    assert reader._read_batteries()[0].stale is True
