"""Twin setpoint entities: write the Wi-Fi number when the BLE one is down."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solarbalance.adapters.active_control_publisher import (
    ActiveControlPublisher,
)
from custom_components.solarbalance.core.models import BatteryRole, Device, MpptRole


def _hass(states: dict[str, str]) -> MagicMock:
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states.get = lambda eid: (
        SimpleNamespace(state=states[eid], attributes={}) if eid in states else None
    )
    return hass


def _battery() -> Device:
    return Device(
        name="stream",
        battery=BatteryRole(
            capacity_kwh=1.9,
            max_charge_power_w=1000,
            max_discharge_power_w=1000,
            soc_entity="sensor.soc",
            power_entity="sensor.p",
            active_control_enabled=True,
            charge_power_setpoint_entity="number.chg_ble",
            fallback_charge_power_setpoint_entities=("number.chg_wifi",),
            discharge_power_setpoint_entity="number.dis_ble",
            fallback_discharge_power_setpoint_entities=("number.dis_wifi",),
        ),
    )


def _targets(hass: MagicMock) -> list[str]:
    return [c.args[2]["entity_id"] for c in hass.services.async_call.call_args_list]


_UP = {"number.chg_ble": "0", "number.chg_wifi": "0", "number.dis_ble": "0", "number.dis_wifi": "0"}


@pytest.mark.parametrize(
    ("down", "alloc_w", "expected"),
    [
        ((), 500.0, "number.chg_ble"),
        (("number.chg_ble",), 500.0, "number.chg_wifi"),
        (("number.dis_ble",), -300.0, "number.dis_wifi"),
    ],
)
def test_write_goes_to_first_available_twin(
    down: tuple[str, ...], alloc_w: float, expected: str
) -> None:
    states = {eid: ("unavailable" if eid in down else v) for eid, v in _UP.items()}
    hass = _hass(states)
    publisher = ActiveControlPublisher(hass, [_battery()])
    asyncio.run(publisher.apply({"stream": alloc_w}, {"stream": 50.0}))
    assert expected in _targets(hass)


def test_never_writes_both_twins_in_one_tick() -> None:
    hass = _hass(dict(_UP))
    publisher = ActiveControlPublisher(hass, [_battery()])
    asyncio.run(publisher.apply({"stream": 500.0}, {"stream": 50.0}))
    assert "number.chg_wifi" not in _targets(hass)


def test_returns_to_primary_and_rewrites_it_when_it_comes_back() -> None:
    states = {**_UP, "number.chg_ble": "unavailable"}
    hass = _hass(states)
    publisher = ActiveControlPublisher(hass, [_battery()])
    asyncio.run(publisher.apply({"stream": 500.0}, {"stream": 50.0}))
    states["number.chg_ble"] = "0"
    hass.services.async_call.reset_mock()
    asyncio.run(publisher.apply({"stream": 500.0}, {"stream": 50.0}))
    assert "number.chg_ble" in _targets(hass)


def test_pv_limit_goes_to_twin_when_primary_unavailable() -> None:
    device = Device(
        name="micro",
        mppt=MpptRole(
            peak_power_w=800,
            power_entity="sensor.pv",
            active_control_enabled=True,
            power_limit_setpoint_entity="number.lim_ble",
            fallback_power_limit_setpoint_entities=("number.lim_wifi",),
        ),
    )
    hass = _hass({"number.lim_ble": "unavailable", "number.lim_wifi": "800"})
    publisher = ActiveControlPublisher(hass, [device])
    asyncio.run(publisher.apply_pv_limits({"micro": 400.0}))
    assert _targets(hass) == ["number.lim_wifi"]


def test_failover_forgets_the_latch_of_the_twin_it_stops_driving() -> None:
    states = dict(_UP)
    hass = _hass(states)
    pub = ActiveControlPublisher(hass, [_battery()])
    asyncio.run(pub.apply({"stream": 500.0}, {"stream": 50.0}))
    assert "number.chg_ble" in pub._last_power

    states["number.chg_ble"] = "unavailable"
    asyncio.run(pub.apply({"stream": 600.0}, {"stream": 50.0}))
    assert "number.chg_ble" not in pub._last_power
    assert "number.chg_wifi" in pub._last_power
