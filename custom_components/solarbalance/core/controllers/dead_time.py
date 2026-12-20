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


class EffectGuard:
    """Refuse to keep commanding discharge the fleet is not actually delivering.

    Observed 2026-12-20 14:48-14:58: ``base_load_power`` sat at 2300 W for ten minutes
    while the batteries were *charging* (the box ignored the order), the loop target
    wound up to -4950 W, and when the box finally obeyed the 2.2 kW released at once
    exported 2.3 kW. A command nobody honours is a loaded gun, not a regulation.

    The guard compares the discharge being asked for with the discharge measured at the
    fleet. When the gap stays larger than ``margin_w`` for ``patience_ticks`` it engages
    and caps the command at ``observed + margin_w``: the loop may only run ahead of what
    the hardware demonstrably does by one margin, and the cap follows the hardware up as
    it responds. It releases once the wanted discharge fits under that cap.

    Without a trustworthy measurement (``observed_discharge_w is None``) it stays out of
    the way — it must never invent a limit from a frozen sensor.
    """

    def __init__(self, *, patience_ticks: int = 6, margin_w: float = 300.0) -> None:
        """Create a guard.

        Args:
            patience_ticks: Ticks the gap must persist before engaging (covers the
                actuator's normal dead time).
            margin_w: Discharge the command may exceed the measurement by.
        """
        self._patience = patience_ticks
        self._margin = margin_w
        self._gap_ticks = 0
        self._engaged = False

    @property
    def engaged(self) -> bool:
        """Whether the cap is currently applied."""
        return self._engaged

    def update(
        self, *, wanted_discharge_w: float, observed_discharge_w: float | None
    ) -> float | None:
        """Return the discharge ceiling (W) to apply this tick, or ``None`` for no limit."""
        if observed_discharge_w is None:
            self._gap_ticks = 0
            self._engaged = False
            return None
        ceiling_w = max(0.0, observed_discharge_w) + self._margin
        if self._engaged:
            if wanted_discharge_w <= ceiling_w:
                self._engaged = False
                self._gap_ticks = 0
        else:
            self._gap_ticks = self._gap_ticks + 1 if wanted_discharge_w > ceiling_w else 0
            if self._gap_ticks >= self._patience:
                self._engaged = True
        return ceiling_w if self._engaged else None
