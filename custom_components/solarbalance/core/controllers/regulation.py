"""Aggregate fleet-power target resolution and slew limiting.

These helpers decide the single aggregate charge/discharge target (W, positive =
charge) handed to the BalancingController, and bound how fast it may change.

Background: zero-injection is a PI controller that returns a *delta* on the
current aggregate battery power (see ``zero_injection``). Earlier the coordinator
summed that delta with ``self_consumption``'s *absolute* ``-net_grid`` target —
two corrections of the same grid error, an effective proportional gain > 1 with a
one-tick actuation lag → a limit cycle at the tick frequency. The fix is to pick a
single regulator: when zero-injection is active it owns regulation (target =
current fleet power + correction); otherwise the strategies' absolute target is
used. A slew-rate limit then caps the per-tick change as a hard safety belt.

Pure module — no Home Assistant imports.
"""

from dataclasses import dataclass

# A clamp claims the ``binding`` label only when it moves the target by more than
# this (W). A discharge sitting exactly on the ``-controllable_mppt`` no-charge floor
# lands within a watt or two of the base target, so ``min()`` would otherwise flip the
# binding base<->no_charge_floor every tick on sub-watt noise — spamming the logbook
# and masking the real binding — with zero effect on the command actually written.
# Below this the clamp is still *applied*; it just does not rename the binding.
_BINDING_DEADBAND_W = 10.0


def resolve_fleet_target_w(
    *,
    zi_regulating: bool,
    current_fleet_w: float,
    zi_correction_w: float,
    absolute_target_w: float,
    steering_w: float,
    loop_base_w: float | None = None,
) -> float:
    """Return the aggregate fleet power target (W, positive = charge).

    Args:
        zi_regulating: True when zero-injection owns grid regulation this tick.
        current_fleet_w: Current aggregate *measured* power of the controllable fleet
            (positive = charging). Used only as the bootstrap base when there is no
            prior command yet.
        zi_correction_w: Zero-injection PI delta to add to the base.
        absolute_target_w: Strategies' absolute target, used when zero-injection
            is not regulating (e.g. storm, override, or ZI disabled).
        steering_w: Indirect SoC-equaliser bias (0 when inactive).
        loop_base_w: Velocity-form base for the ZI integrator -- the last *commanded*
            fleet target. The loop nudges the previous command by the PI delta and
            re-reads it next tick, so it integrates on the actuator (model-free): it
            self-discovers the right setpoint and self-corrects when the setpoint's
            physical effect is decoupled from the measured fleet power (a STREAM
            charging its own PV on the DC side) or scaled (several batteries sharing
            one setpoint). Falls back to ``current_fleet_w`` when ``None`` (first tick).
    """
    zi_base = current_fleet_w if loop_base_w is None else loop_base_w
    base = zi_base + zi_correction_w if zi_regulating else absolute_target_w
    return base + steering_w


def apply_equaliser_offer(target_w: float, offer_w: float) -> float:
    """Force the fleet at least ``offer_w`` toward charging the automatic battery.

    The SoC equaliser offer is applied as a **direct floor** on the fleet target,
    not as a zero-injection setpoint bias: a positive offer (charge the automatic
    battery) forces **at least that much fleet discharge** (``target <= -offer``),
    a negative offer forces at least that much charge. This lets the offer push a
    discharge even while the controllable fleet is charging from its own PV (where
    the net-grid ZI loop alone keeps the target positive).

    It is **absolute** (clamps, does not add to the measured fleet power), so it
    does not integrate/run away; the offer is itself proportional and bounded, and
    the equaliser backs it off if the surplus reaches the grid.
    """
    if offer_w > 0.0:
        return min(target_w, -offer_w)
    if offer_w < 0.0:
        return max(target_w, -offer_w)
    return target_w


def clamp_discharge_no_export(
    target_w: float,
    current_fleet_w: float,
    grid_w: float,
    extra_floor_w: float | None = None,
) -> float:
    """Cap a discharge so the controllable fleet never pushes the grid into export.

    There is no reason to discharge a battery while already injecting into the
    grid. Under zero-injection the PI loop targets grid = 0, but because it tracks
    ``current_fleet + correction`` and the hardware ramps slowly, a large
    over-discharge can take minutes to wind down -- dumping stored energy to the
    grid the whole time. This enforces the same goal in a single tick by direct
    projection: ``projected_grid = grid + (target - current_fleet) >= 0`` gives
    ``target >= current_fleet - grid``.

    Only ever *reduces a discharge* (``target_w < 0``); the floor is capped at 0 so
    it never forces a charge, leaving a genuine PV surplus free to export. When the
    grid is importing it does nothing (the discharge is legitimately covering load).

    ``extra_floor_w`` (negative, e.g. ``-controllable_mppt``) lowers the floor so the
    fleet may output AC past the grid=0 point **down to that value** — used by the SoC
    equaliser to route the fleet's own PV out (battery never drained: output ≤ solar
    input) toward a lower-SoC cloud battery, even if it briefly exports that PV.
    """
    if target_w >= 0.0:
        return target_w
    floor = min(0.0, current_fleet_w - grid_w)
    if extra_floor_w is not None:
        floor = min(floor, extra_floor_w)
    return max(target_w, floor)


def noncontrollable_charge_offset_w(
    charge_w: float, natural_grid_w: float, force_offset_w: float = 0.0
) -> float:
    """Zero-injection setpoint offset that spares the fleet a cloud battery's charge.

    A non-controllable (e.g. cloud) battery may charge on its own; that power flows
    through the grid meter, so the zero-injection loop would discharge the
    controllable fleet to cover it -- a lossy battery-to-battery transfer (worst at
    night with no PV). Raising the ZI setpoint by ``charge_w`` makes the loop
    tolerate that import instead, so the cloud battery draws from the grid.

    ``charge_w`` is the cloud battery's charge power (>= 0). ``natural_grid_w`` is
    the grid power *without* the controllable fleet's contribution
    (``grid_filtered - current_fleet``): the raw grid cannot be used because once
    the fleet already discharges to cover the cloud charge, the raw grid reads ~0
    and the offset would collapse to 0 (the loop would keep draining the fleet).
    The offset is capped at that natural import (after the force-charge
    feed-forward) so it never makes the fleet charge from the grid during a PV
    surplus (when the natural grid is exporting, the cap is 0).
    """
    if charge_w <= 0.0:
        return 0.0
    return min(charge_w, max(0.0, natural_grid_w - force_offset_w))


def predictive_steering_w(
    *,
    base_target_w: float,
    planner_w: float,
    is_cheap: bool,
    is_expensive: bool,
) -> float:
    """Bias toward the planner setpoint, but only in the tariff-beneficial direction.

    Returns the bias to add to the fleet target so it moves toward ``planner_w``:

    - in a cheap window, only *more charge* (import to store cheap energy);
    - in an expensive window, only *more discharge* (avoid buying at peak).

    Otherwise 0 — zero-injection keeps full control. With a flat tariff (no cheap
    nor expensive window) this is always 0, so active control is inert until a
    time-of-use tariff is configured. The result is still slew- and
    grid-constraint-limited by the caller.
    """
    if is_cheap and planner_w > base_target_w:
        return planner_w - base_target_w
    if is_expensive and planner_w < base_target_w:
        return planner_w - base_target_w
    return 0.0


@dataclass(frozen=True, slots=True)
class RegulationInputs:
    """All inputs to the aggregate-target clamp pipeline (see resolve_total_power)."""

    zi_regulating: bool
    current_fleet_w: float
    zi_correction_w: float
    absolute_target_w: float
    steering_w: float
    eq_bias_w: float
    grid_filtered_w: float
    controllable_mppt_w: float
    nc_charge_offset_w: float
    noncontrollable_charging: bool
    zi_hysteresis_w: float
    no_battery_export: bool
    max_import_w: float | None
    max_export_w: float | None
    loop_base_w: float | None = None
    fleet_near_full: bool = False
    """True when the controllable fleet is near its SoC ceiling. Disables the
    no-charge floor so the battery keeps charging its own PV gently toward 100 %
    (tapering naturally) instead of being forced to output it; the inverter
    curtailment trims the genuine excess to the consumption baseline."""
    eq_discharge_floor_w: float | None = None
    """Most-negative discharge the SoC equaliser may command (negative, ~``-mppt``
    scaled by a back-off). When set, the no-export / grid-export floors are lowered to
    it so the fleet can output its PV toward a lower-SoC cloud battery (the battery is
    never drained). ``None`` → strict anti-export (no equaliser PV-routing)."""
    charge_priority_pull_w: float = 0.0
    """Positive W the fleet must charge to fill a low charge-priority battery (River 2)
    from the available PV surplus. Forces the target to charge (overriding an equaliser
    discharge or a stale loop base) so the balancer routes the surplus to the priority
    battery first — and the rest of the fleet switches to a bounded charge instead of
    soaking it. 0 when no priority battery is below target or there is no surplus."""


@dataclass(frozen=True, slots=True)
class RegulationResult:
    """Outcome of the clamp pipeline + which step set the final value (observability).

    ``binding`` names the last clamp that moved the target -- the one that decides
    the command this tick (``base`` when nothing clamped). Exposed as a diagnostic
    so a surprising target is self-explanatory ("no_feed is capping the discharge")
    instead of guessed from graphs.
    """

    total_w: float
    binding: str
    base_w: float
    natural_grid_w: float


def resolve_total_power(inp: RegulationInputs) -> RegulationResult:
    """Aggregate fleet target after the full clamp pipeline (positive = charge).

    Single pure place for the sequence the coordinator used to inline: base target
    → equaliser offer → no-export → no-charge floor → no-feed / stop-cloud → grid
    constraints. Mode caps (vacation) and the slew limit stay in the caller.
    Behaviour-preserving extraction — see tests/integration/
    test_regulation_combinations.py and tests/core/controllers/test_regulation.py.
    """
    base_w = resolve_fleet_target_w(
        zi_regulating=inp.zi_regulating,
        current_fleet_w=inp.current_fleet_w,
        zi_correction_w=inp.zi_correction_w,
        absolute_target_w=inp.absolute_target_w,
        steering_w=inp.steering_w,
        loop_base_w=inp.loop_base_w,
    )
    natural_grid_w = inp.grid_filtered_w - inp.current_fleet_w
    total_w = base_w
    binding = "base"

    def pin(value: float, name: str) -> None:
        nonlocal total_w, binding
        if abs(value - total_w) <= 1e-6:
            return
        # Always apply the clamp; only rename the binding when it *materially* moves
        # the target (see _BINDING_DEADBAND_W) so a clamp grazing the current value
        # doesn't thrash the label with no control effect.
        if abs(value - total_w) > _BINDING_DEADBAND_W:
            binding = name
        total_w = value

    if inp.zi_regulating:
        # SoC-equaliser offer as a direct floor/ceiling on the fleet target.
        pin(apply_equaliser_offer(total_w, inp.eq_bias_w), "equaliser")
        # Strict self-consumption: never discharge the fleet into the grid — except,
        # when the SoC equaliser is routing PV (eq_discharge_floor_w), down to that
        # floor (PV output, battery not drained).
        if inp.no_battery_export:
            pin(
                clamp_discharge_no_export(
                    total_w, inp.current_fleet_w, inp.grid_filtered_w, inp.eq_discharge_floor_w
                ),
                "no_export",
            )
        # No-charge floor: when the grid isn't exporting, don't charge from the grid / a
        # discharging cloud battery — floor the output at the fleet's own solar. Exception:
        # a fleet already charging a real PV surplus holds the raw grid at ~0; testing only
        # the raw grid then wrongly forced it to output its PV (a charge↔output morning
        # oscillation). So also skip the floor when the *natural* grid (grid - fleet) is
        # exporting AND there is real controllable PV -- i.e. the fleet is absorbing its own
        # solar. The PV requirement keeps a cloud battery *discharging* at night (no PV)
        # triggering the floor — no round-trip. Near full, the floor relaxes from -mppt
        # (output ALL the PV) to 0 (charge up to the PV, never from grid/cloud).
        natural_grid_w = inp.grid_filtered_w - inp.current_fleet_w
        fleet_absorbing_pv_surplus = (
            natural_grid_w < -inp.zi_hysteresis_w and inp.controllable_mppt_w > inp.zi_hysteresis_w
        )
        if (
            inp.grid_filtered_w >= -inp.zi_hysteresis_w
            and not fleet_absorbing_pv_surplus
            and inp.eq_bias_w >= 0.0
            and not inp.noncontrollable_charging
        ):
            floor_w = 0.0 if inp.fleet_near_full else -inp.controllable_mppt_w
            pin(min(total_w, floor_w), "no_charge_floor")
        # No-feed: don't *drain the battery* to feed a self-charging cloud battery
        # (it draws from the grid instead -- a single conversion, not a round trip).
        # Exception: when the SoC equaliser is routing PV (eq_discharge_floor_w), let
        # the fleet output its PV down to that floor to charge the lower-SoC cloud
        # battery -- that is PV (not battery drain), and exactly the intent here.
        if inp.nc_charge_offset_w > 0.0:
            no_feed_floor = inp.nc_charge_offset_w - inp.grid_filtered_w + inp.current_fleet_w
            if inp.eq_discharge_floor_w is not None:
                no_feed_floor = min(no_feed_floor, inp.eq_discharge_floor_w)
            pin(max(total_w, no_feed_floor), "no_feed")
        # Charge-priority pull (last word in the ZI block): a low charge-priority battery
        # (River 2) claims the PV surplus first. Force the fleet to charge it — overriding
        # an equaliser discharge / a stale loop base / the no-charge floor — so the balancer
        # routes it to the priority battery and the rest of the fleet takes a *bounded*
        # charge (scheduled) instead of soaking the surplus in self-powered mode.
        if inp.charge_priority_pull_w > 0.0:
            pin(max(total_w, inp.charge_priority_pull_w), "charge_priority")
    # Grid constraints (honour the breaker/contract regardless of the regulator).
    if inp.max_import_w is not None:
        pin(
            min(total_w, inp.max_import_w - inp.grid_filtered_w + inp.current_fleet_w),
            "grid_import",
        )
    if inp.max_export_w is not None:
        export_floor = -inp.max_export_w - inp.grid_filtered_w + inp.current_fleet_w
        if inp.eq_discharge_floor_w is not None:
            # SoC equaliser routing PV out: allow export down to the PV-output floor.
            export_floor = min(export_floor, inp.eq_discharge_floor_w)
        pin(
            max(total_w, export_floor),
            "grid_export",
        )
    # When an anti-export clamp's floor is the SoC-equaliser PV-routing floor, the
    # fleet is *routing its PV to the cloud battery*, not being blocked -- relabel so
    # the diagnostic reads "eq_pv_route" instead of a misleading "no_feed"/export.
    if (
        inp.eq_discharge_floor_w is not None
        and binding in ("no_export", "no_feed", "grid_export")
        and abs(total_w - inp.eq_discharge_floor_w) < 1e-6
    ):
        # PV-routing (daytime, outputs solar) vs cloud-relief (night, covers the home
        # from stored energy so a lower cloud battery stops discharging into the fleet).
        binding = "cloud_relief" if inp.controllable_mppt_w < 1.0 else "eq_pv_route"
    return RegulationResult(
        total_w=total_w, binding=binding, base_w=base_w, natural_grid_w=natural_grid_w
    )


def apply_slew_limit(
    target_w: float,
    last_target_w: float | None,
    max_ramp_w: float,
    *,
    unlimited_up: bool = False,
) -> float:
    """Clamp ``target_w`` to within ``max_ramp_w`` of the previous command.

    Returns ``target_w`` unchanged when the limit is disabled (``max_ramp_w <=
    0``) or there is no previous command yet (``last_target_w is None``).
    ``unlimited_up`` lifts the ceiling only (towards charge / less discharge), used to
    answer a grid export at once while still limiting how fast discharge may grow.
    """
    if max_ramp_w <= 0 or last_target_w is None:
        return target_w
    lo = last_target_w - max_ramp_w
    hi = float("inf") if unlimited_up else last_target_w + max_ramp_w
    return max(lo, min(hi, target_w))


@dataclass(slots=True, frozen=True)
class DischargeCapInput:
    """One controllable battery's contribution to the fleet discharge ceiling."""

    max_w: float
    """What this battery can discharge: its rating, capped by its setpoint entity ``max``."""

    mirror_group: str | None = None
    """Batteries sharing a group are driven by ONE system value (see the publisher's
    discharge mirror), so the group delivers ``max`` once, not once per member."""


def fleet_discharge_cap_w(batteries: list[DischargeCapInput]) -> float:
    """Largest total discharge (W, ≥ 0) the fleet can actually deliver.

    Without this, two mirrored 2300 W batteries look like 4600 W of capacity to the
    balancer, while the shared setpoint is clamped to 2300 W on write. The un-deliverable
    excess is then never reported as ``unallocated``, so the velocity-form anti-windup
    stores it and the loop target runs away (observed 2026-12-20: -4950 W commanded while
    nothing came out).
    """
    ungrouped = sum(b.max_w for b in batteries if b.mirror_group is None)
    group_caps: dict[str, float] = {}
    for b in batteries:
        if b.mirror_group is not None:
            group_caps[b.mirror_group] = max(group_caps.get(b.mirror_group, 0.0), b.max_w)
    return ungrouped + sum(group_caps.values())
