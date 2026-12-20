"""Dead-time compensation for the velocity-form zero-injection loop.

The loop nudges the *last commanded* fleet power by ``kp x error`` every tick. The
error is read on the grid meter, which only reacts several ticks after the command is
written (BLE write, inverter ramp, meter refresh, median + damper). Until then the same
error keeps being integrated, so a ~860 W step is answered by +350 W/tick for six ticks
(observed 2026-12-20 15:09: 350 → 700 → ... → 2300 W) and the fleet overshoots into a
real export of -870 .. -1400 W.

A Smith-style fix needs no actuator model beyond the dead time: what the loop has
already ordered but the meter cannot show yet is the sum of the recent command changes.
Adding it to the grid reading gives the *predicted* grid the loop should regulate on:

    grid_predicted = grid_measured + sum(recent command deltas)

A discharge increment (negative delta) lowers the prediction, so the loop stops asking
for more as soon as it has ordered enough, and resumes once the orders age out of the
window and the meter has caught up.

Pure module — no Home Assistant imports.
"""

from collections import deque


class PendingEffect:
    """Sum of the command changes still inside the actuator's dead time."""

    def __init__(self, window_ticks: int) -> None:
        """Create a tracker.

        Args:
            window_ticks: How many ticks a command change stays "in flight" (≥ 1).

        Raises:
            ValueError: If ``window_ticks`` is below 1.
        """
        if window_ticks < 1:
            raise ValueError("window_ticks must be at least 1")
        self._deltas: deque[float] = deque(maxlen=window_ticks)

    @property
    def pending_w(self) -> float:
        """Net command change (W, charge-positive) the meter has not shown yet."""
        return sum(self._deltas)

    def record(self, delta_w: float) -> None:
        """Register this tick's command change (0 when nothing was ordered)."""
        self._deltas.append(delta_w)

    def reset(self) -> None:
        """Forget everything in flight (after an external reset or a mode change)."""
        self._deltas.clear()
