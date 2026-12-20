"""Dead-time compensation of the velocity-form zero-injection loop."""

from collections import deque

import pytest

from custom_components.solarbalance.core.controllers.dead_time import PendingEffect
from custom_components.solarbalance.core.controllers.zero_injection import (
    ZeroInjectionController,
    ZeroInjectionState,
)

_MAX_DISCHARGE_W = 2300.0
_ACTUATOR_DELAY_TICKS = 4


def _simulate(*, compensate: bool, load_w: float = 860.0, ticks: int = 40) -> list[float]:
    """Grid power per tick for a load step answered by a delayed battery."""
    controller = ZeroInjectionController(kp=0.6, ki=0.0, hysteresis_w=50.0)
    state = ZeroInjectionState()
    pending = PendingEffect(_ACTUATOR_DELAY_TICKS)
    in_flight: deque[float] = deque([0.0] * _ACTUATOR_DELAY_TICKS, maxlen=_ACTUATOR_DELAY_TICKS)
    command_w = 0.0
    delivered_w = 0.0
    grid: list[float] = []
    for _ in range(ticks):
        grid_w = load_w + delivered_w
        grid.append(grid_w)
        predicted_w = grid_w + (pending.pending_w if compensate else 0.0)
        result = controller.step(grid_power_w=predicted_w, setpoint_w=0.0, dt_s=5.0, state=state)
        state = result.new_state
        new_command_w = max(-_MAX_DISCHARGE_W, min(0.0, command_w + result.correction_w))
        pending.record(new_command_w - command_w)
        command_w = new_command_w
        delivered_w = in_flight[0]
        in_flight.append(command_w)
    return grid


def test_without_compensation_a_load_step_overshoots_into_real_export() -> None:
    assert min(_simulate(compensate=False)) < -300.0


def test_with_compensation_the_same_step_stays_close_to_zero() -> None:
    assert min(_simulate(compensate=True)) > -150.0


@pytest.mark.parametrize("load_w", [400.0, 860.0, 1500.0])
def test_compensated_loop_settles_near_zero(load_w: float) -> None:
    assert abs(_simulate(compensate=True, load_w=load_w, ticks=60)[-1]) <= 60.0


@pytest.mark.parametrize(
    ("deltas", "pending_w"),
    [
        ([], 0.0),
        ([-350.0], -350.0),
        ([-350.0, -350.0, 0.0], -700.0),
        ([-350.0, 0.0, 0.0, 0.0, 0.0], 0.0),
    ],
)
def test_pending_effect_sums_deltas_inside_the_window(
    deltas: list[float], pending_w: float
) -> None:
    tracker = PendingEffect(4)
    for delta in deltas:
        tracker.record(delta)
    assert tracker.pending_w == pending_w


def test_reset_forgets_the_commands_in_flight() -> None:
    tracker = PendingEffect(4)
    tracker.record(-500.0)
    tracker.reset()
    assert tracker.pending_w == 0.0


def test_window_must_be_positive() -> None:
    with pytest.raises(ValueError, match="window_ticks"):
        PendingEffect(0)
