"""EffectGuard: do not keep commanding discharge the batteries are not delivering."""

import pytest

from custom_components.solarbalance.core.controllers.dead_time import EffectGuard


def _run(guard: EffectGuard, steps: list[tuple[float, float | None]]) -> list[float | None]:
    return [guard.update(wanted_discharge_w=w, observed_discharge_w=o) for w, o in steps]


def test_a_command_nobody_honours_is_capped_after_the_patience() -> None:
    # 2026-12-20: 2300 W ordered, batteries charging (observed 0).
    out = _run(EffectGuard(patience_ticks=3, margin_w=300.0), [(2300.0, 0.0)] * 5)
    assert out == [None, None, 300.0, 300.0, 300.0]


def test_the_cap_follows_the_hardware_up_as_it_responds() -> None:
    guard = EffectGuard(patience_ticks=2, margin_w=300.0)
    out = _run(guard, [(2300.0, 0.0), (2300.0, 0.0), (2300.0, 500.0), (2300.0, 1200.0)])
    assert out == [None, 300.0, 800.0, 1500.0]


def test_a_delivered_command_is_never_capped() -> None:
    out = _run(EffectGuard(patience_ticks=2), [(1500.0, 1450.0)] * 6)
    assert out == [None] * 6


def test_the_cap_releases_once_the_wanted_discharge_fits_under_it() -> None:
    guard = EffectGuard(patience_ticks=2, margin_w=300.0)
    out = _run(guard, [(2300.0, 0.0), (2300.0, 0.0), (250.0, 0.0), (250.0, 0.0)])
    assert out == [None, 300.0, None, None]
    assert guard.engaged is False


def test_a_short_gap_is_the_actuator_dead_time_not_a_fault() -> None:
    out = _run(EffectGuard(patience_ticks=4), [(2000.0, 0.0)] * 3 + [(2000.0, 1900.0)])
    assert out == [None] * 4


@pytest.mark.parametrize("wanted_w", [0.0, 500.0, 2300.0])
def test_without_a_trusted_measurement_the_guard_stays_out_of_the_way(wanted_w: float) -> None:
    guard = EffectGuard(patience_ticks=1)
    assert _run(guard, [(wanted_w, None)] * 3) == [None] * 3
