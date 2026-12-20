"""Write computed setpoints to controllable battery entities (V2).

This is the active-control counterpart of the read-only ``DecisionPublisher``: it
is the **only** component that writes to user equipment. Gated behind the global
``active_control_enabled`` option and the per-device ``active_control_enabled``
flag.

It writes, per device, whichever setpoint entities are declared:

- ``discharge_power_setpoint_entity`` -- discharge power (W);
- ``charge_power_setpoint_entity`` -- charge power (W);
- ``mode_setpoint_entity`` -- a select/input_select set to ``charge`` / ``discharge``
  / ``idle`` (canonical strings; bridge to vendor labels with a template select).

Per-battery sign comes from the balancing allocation (positive = charge). A
battery at/below its SoC floor is never told to discharge; at/above its SoC
ceiling it is never told to charge.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from homeassistant.core import HomeAssistant

from ..core.models import Device

_LOGGER = logging.getLogger(__name__)

# Skip a service call when the setpoint barely moved -- reduces entity churn.
_WRITE_EPSILON_W = 5.0
# SoC margin around the floor/ceiling at which discharge/charge is cut, covering
# a one-tick SoC lag on cloud batteries.
_SOC_MARGIN_PCT = 0.5
# Quantise the charge setpoint to this step (W): a STREAM is slow over BLE and the
# fine PI ripple is meaningless to it, so round to 10 W and skip the in-between writes.
_CHARGE_STEP_W = 10.0
# A PV output-limit whose actual reading drifts from what we commanded by more than
# this (W) is re-written (verify+retry) — catches a write that silently didn't land
# (a wrong/intermittent entity, or an inverter that reverted it).
_WRITE_VERIFY_TOLERANCE_W = 20.0
# Below this a setpoint reads as "gone" rather than "eased down": a device-modulated
# setpoint that collapsed here is a lost/cancelled write and is re-asserted.
_WRITE_LOST_W = 10.0

# A blocking service call waits for the device to acknowledge. Over a flaky BLE link that
# can take arbitrarily long and the whole coordinator tick (grid regulation included) waits
# with it; bound it and retry next tick instead.
_BLOCKING_CALL_TIMEOUT_S = 8.0

# Mode-switch batteries: attempts to zero the opposite direction before carrying on, and
# the ticks to wait after giving up before trying to zero it again.
_MAX_ZEROING_ATTEMPTS = 3
_ZEROING_PAUSE_TICKS = 60
# Charge-gate hysteresis (for a charge-only station whose charge-power slider floors at
# 100 W): open the gate (allow charging) above _ON, close it (stop via the SoC limit)
# below _OFF, hold in between — so a charge target hovering near zero doesn't flap the
# slow BLE SoC-limit write.
_CHARGE_GATE_ON_W = 120.0
_CHARGE_GATE_OFF_W = 40.0


@dataclass(slots=True, frozen=True)
class _Managed:
    """Active-control setpoint entities and SoC bounds for one device."""

    charge_entity: str | None
    discharge_entity: str | None
    mode_entity: str | None
    charge_option: str
    discharge_option: str
    idle_option: str | None
    mode_zeroes_opposite: bool
    soc_floor: float
    soc_ceiling: float
    discharge_mirror_group: str | None
    # Charge-gate (charge-only station whose charge-power slider floors at 100 W and so
    # can't be commanded to 0): drop this max-charge-SoC limit to the current SoC to stop
    # charging, or raise it to ``charge_ceiling_pct`` to allow it. None = no gate.
    charge_limit_entity: str | None = None
    charge_ceiling_pct: float = 100.0
    # Twin entities (e.g. the Wi-Fi number of a BLE one): the first available among the
    # primary then these is the one written, resolved each tick by ``_resolve``.
    charge_twins: tuple[str, ...] = ()
    discharge_twins: tuple[str, ...] = ()
    mode_twins: tuple[str, ...] = ()


class ActiveControlPublisher:
    """Translate per-battery allocations into HA entity writes."""

    def __init__(self, hass: HomeAssistant, devices: Sequence[Device]) -> None:
        self._hass = hass
        managed: dict[str, _Managed] = {}
        for device in devices:
            battery = device.battery
            if battery is None or not battery.active_control_enabled:
                continue
            managed[device.name] = _Managed(
                charge_entity=battery.charge_power_setpoint_entity,
                discharge_entity=battery.discharge_power_setpoint_entity,
                mode_entity=battery.mode_setpoint_entity,
                charge_option=battery.charge_mode_option,
                discharge_option=battery.discharge_mode_option,
                idle_option=battery.idle_mode_option,
                mode_zeroes_opposite=battery.mode_switch_zeroes_opposite,
                soc_floor=float(battery.soc_min_pct) + _SOC_MARGIN_PCT,
                soc_ceiling=float(battery.soc_max_pct) - _SOC_MARGIN_PCT,
                discharge_mirror_group=battery.discharge_mirror_group or None,
                charge_limit_entity=battery.charge_limit_soc_setpoint_entity,
                charge_ceiling_pct=float(
                    battery.charge_ceiling_soc_pct
                    if battery.charge_ceiling_soc_pct is not None
                    else battery.soc_max_pct
                ),
                charge_twins=battery.fallback_charge_power_setpoint_entities,
                discharge_twins=battery.fallback_discharge_power_setpoint_entities,
                mode_twins=battery.fallback_mode_setpoint_entities,
            )
        self._managed = managed
        # Groups whose discharge is a shared total mirrored to each member (e.g. the two
        # EcoFlow STREAM base-loads: same value written to both = that value total).
        self._discharge_groups: dict[str, list[str]] = {}
        for name, m in managed.items():
            if m.discharge_mirror_group:
                self._discharge_groups.setdefault(m.discharge_mirror_group, []).append(name)
        # Slot ("<device>/charge"...) -> entity currently written, to log a switch and to
        # forget the write latch of the entity we switch to (its device may have reverted).
        self._active_entity: dict[str, str] = {}
        # device_name -> PV output-limit entity (curtailable micro-inverters)
        self._pv_limit_entities: dict[str, str] = {
            device.name: device.mppt.power_limit_setpoint_entity
            for device in devices
            if device.mppt is not None
            and device.mppt.active_control_enabled
            and device.mppt.power_limit_setpoint_entity is not None
        }
        self._pv_limit_twins: dict[str, tuple[str, ...]] = {
            device.name: device.mppt.fallback_power_limit_setpoint_entities
            for device in devices
            if device.mppt is not None and device.name in self._pv_limit_entities
        }
        # device_name -> backup-reserve / min-SoC setpoint entity (% number)
        self._reserve_entities: dict[str, str] = {
            device.name: device.battery.reserve_soc_setpoint_entity
            for device in devices
            if device.battery is not None and device.battery.reserve_soc_setpoint_entity is not None
        }
        # Setpoints the device itself legitimately modulates below what we asked, so a
        # downward drift is normal operation rather than a write that failed to stick.
        # A mode-switch (solar-first) battery in self_powered follows the real house load
        # with its base-load setpoint: re-asserting our value there fights its regulation.
        self._device_modulated: set[str] = {
            eid
            for m in managed.values()
            if m.mode_entity is not None and m.discharge_entity is not None
            for eid in (m.discharge_entity, *m.discharge_twins)
        }
        self._last_power: dict[str, float] = {}
        self._last_mode: dict[str, str] = {}
        self._last_reserve: dict[str, float] = {}
        self._last_charge_limit: dict[str, float] = {}
        self._charge_gate_on: dict[str, bool] = {}
        # Final (charge_w, discharge_w) actually commanded per device — post SoC-cut and
        # post discharge-mirror — so a diagnostic shows what was *written*, not the raw
        # balancer split (mirrored group members read the same discharge, e.g. STREAM).
        self._last_setpoints: dict[str, tuple[float, float]] = {}

        # Catch a common misconfiguration early: a setpoint entity_id without a
        # domain (e.g. "ef_xxxxxx_backup_reserve" instead of "number.ef_...").
        for name, m in managed.items():
            for label, eid in (
                ("charge", m.charge_entity),
                ("discharge", m.discharge_entity),
                ("mode", m.mode_entity),
            ):
                if eid is not None and "." not in eid:
                    _LOGGER.warning(
                        "Active control: %s %s_setpoint_entity %r has no domain "
                        "(expected e.g. number.%s) — writes will fail",
                        name,
                        label,
                        eid,
                        eid,
                    )
        for name, eid in {**self._pv_limit_entities, **self._reserve_entities}.items():
            if "." not in eid:
                _LOGGER.warning(
                    "Active control: %s setpoint entity %r has no domain "
                    "(expected e.g. number.%s) — writes will fail",
                    name,
                    eid,
                    eid,
                )
        # Catch two managed devices pointing at the SAME setpoint entity — a duplicate /
        # stale device (e.g. an old whole-STREAM device left beside the two per-battery
        # ones). Both would write the same number every tick, the last write winning, so
        # one allocation is silently discarded and the velocity-form loop winds up
        # commanding more than the fleet delivers. A discharge mirror group is *not* this
        # case: its members each own a distinct base-load entity (the group total is
        # mirrored across those separate entities).
        seen: dict[str, str] = {}
        # entity_id -> "deviceA & deviceB", surfaced on the dashboard health card.
        self._duplicate_entities: dict[str, str] = {}
        for name, m in managed.items():
            for eid in (m.charge_entity, m.discharge_entity, m.mode_entity):
                if eid is None:
                    continue
                if eid in seen:
                    _LOGGER.warning(
                        "Active control: devices %r and %r both write to %s — one is a "
                        "duplicate/stale device; its allocation is discarded (last write "
                        "wins) and the regulation loop winds up. Remove the extra device.",
                        seen[eid],
                        name,
                        eid,
                    )
                    self._duplicate_entities[eid] = f"{seen[eid]} & {name}"
                else:
                    seen[eid] = name
        # entity_id -> commanded W that the last verify pass found not applied (write
        # that didn't stick, e.g. a STREAM base_load the box reverts). For the health card.
        self._verify_failures: dict[str, float] = {}
        self._adopted_setpoints: dict[str, float] = {}
        self._zeroing_attempts: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        """True when at least one device has an active-control entity."""
        return bool(self._managed) or bool(self._pv_limit_entities) or bool(self._reserve_entities)

    def last_setpoint_w(self, device_name: str, *, charge: bool) -> float | None:
        """Last charge (or discharge) power actually commanded for a device, or None.

        Reflects what was *written* (after the SoC cut and the discharge mirror), so a
        diagnostic shows the real setpoint — for a mirrored group, members read the same
        discharge total, not the balancer's internal per-battery split.
        """
        pair = self._last_setpoints.get(device_name)
        if pair is None:
            return None
        return pair[0] if charge else pair[1]

    def written_setpoints(self) -> dict[str, tuple[float, float]]:
        """Every managed device's last written ``(charge_w, discharge_w)`` pair.

        Post SoC-cut and post discharge-mirror — i.e. what was actually commanded to
        the hardware, for the per-tick regulation debug line.
        """
        return dict(self._last_setpoints)

    def charge_limit_w(self, device_name: str) -> float | None:
        """The device's charge setpoint entity ``max`` (W), or None if unknown.

        Lets the balancer cap a charge allocation at what the hardware will actually
        accept (e.g. a STREAM ``charging_power_limit`` maxing at 1050 W): commanding more
        is silently clamped on write, so the velocity-form loop would wind up past the
        physical limit (``unalloc`` never reflecting the clamp). Reading it back into the
        allocation keeps ``unalloc`` — and the anti-windup — honest.
        """
        return self._setpoint_max_w(device_name, charge=True)

    def discharge_limit_w(self, device_name: str) -> float | None:
        """The device's discharge setpoint entity ``max`` (W), or None if unknown."""
        return self._setpoint_max_w(device_name, charge=False)

    def _setpoint_max_w(self, device_name: str, *, charge: bool) -> float | None:
        base = self._managed.get(device_name)
        if base is None:
            return None
        m = self._with_live_entities(device_name, base)
        entity = m.charge_entity if charge else m.discharge_entity
        if entity is None:
            return None
        state = self._hass.states.get(entity)
        attrs = getattr(state, "attributes", None)
        if not isinstance(attrs, Mapping):
            return None
        hi = attrs.get("max")
        try:
            return float(hi) if hi is not None else None
        except (TypeError, ValueError):
            return None

    async def apply_reserve(self, soc_by_device: Mapping[str, float]) -> None:
        """Write each battery's backup-reserve / min-SoC setpoint (%)."""
        for name, entity_id in self._reserve_entities.items():
            if name in soc_by_device:
                await self._write_reserve(entity_id, soc_by_device[name])

    async def _write_reserve(self, entity_id: str, value_pct: float) -> None:
        value_pct = self._clamp_to_entity_range(entity_id, value_pct)
        last = self._last_reserve.get(entity_id)
        if last is not None and abs(last - value_pct) < 0.5:
            return
        service_domain = "input_number" if entity_id.startswith("input_number.") else "number"
        try:
            await self._hass.services.async_call(
                service_domain,
                "set_value",
                {"entity_id": entity_id, "value": round(value_pct, 1)},
                blocking=False,
            )
        except Exception:
            _LOGGER.exception(
                "Active control: failed to set %s reserve = %.0f%%", entity_id, value_pct
            )
            return
        self._last_reserve[entity_id] = value_pct
        _LOGGER.debug("Active control: %s <- reserve %.0f%%", entity_id, value_pct)

    @property
    def pv_curtailment_enabled(self) -> bool:
        """True when at least one micro-inverter exposes a PV output limit."""
        return bool(self._pv_limit_entities)

    async def apply_pv_limits(self, limit_by_device: Mapping[str, float]) -> None:
        """Write per-inverter output-power limits (W) for PV curtailment."""
        for name, entity_id in self._pv_limit_entities.items():
            if name in limit_by_device:
                target = (
                    self._resolve(f"{name}/pv_limit", entity_id, self._pv_limit_twins[name])
                    or entity_id
                )
                await self._write_power(target, limit_by_device[name])

    async def verify_writes(self) -> None:
        """Re-assert any power setpoint whose actual reading drifted from what we sent.

        Covers every latched power write — PV output limits AND battery charge/discharge
        setpoints (e.g. a STREAM's charging_power_limit). The latch in ``_write_power``
        tracks what *we* last sent, so a call that silently didn't land — a wrong or
        intermittent entity, or a box that accepted it then reverted the value — is never
        retried on its own. This reads the actual back and re-writes the commanded value.

        Meant to be called *throttled* (every N ticks), not every tick: the box is slow
        over BLE so a just-sent value needs time to read back. Logs a warning so a
        setpoint that never sticks is visible, not silent.
        """
        failures: dict[str, float] = {}
        self._adopted_setpoints = {}
        for entity_id, commanded in list(self._last_power.items()):
            state = self._hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                continue  # can't verify now; retried when it returns
            try:
                actual = float(state.state)
            except (TypeError, ValueError):
                continue
            if abs(actual - commanded) <= _WRITE_VERIFY_TOLERANCE_W:
                continue
            # A device that modulates this setpoint *downward* is doing its job, not
            # dropping our write: re-asserting would fight it and produce a sawtooth on
            # the setpoint (observed on a STREAM in self_powered — it eased its base load
            # toward the real house load, we slammed it back every verify pass, ~190 W
            # every ~40 s). Leave it: the grid-facing loop already answers for the
            # shortfall. Still re-write when the value *collapsed*, which is what a lost
            # or cancelled write looks like, and always when it exceeds what we asked.
            if (
                entity_id in self._device_modulated
                and actual < commanded
                and actual > _WRITE_LOST_W
            ):
                # Adopt the lower value: the latch must follow what the box really
                # applies, and the loop must stop believing it still has ``commanded``
                # (observed 2026-12-20: a base load eased from 2300 W by the box/app left
                # the regulator assuming 2300 W of discharge for minutes).
                self._last_power[entity_id] = actual
                self._adopted_setpoints[entity_id] = actual
                continue
            _LOGGER.warning(
                "Active control: %s reads %.0f W but we commanded %.0f W — "
                "re-writing (is the entity correct and controllable?)",
                entity_id,
                actual,
                commanded,
            )
            failures[entity_id] = commanded
            await self._write_power(entity_id, commanded, force=True)
        self._verify_failures = failures

    def adopted_setpoints(self) -> dict[str, float]:
        """Setpoints the device lowered by itself at the last verify (entity_id -> applied W)."""
        return dict(self._adopted_setpoints)

    def verify_failures(self) -> dict[str, float]:
        """Entities whose last verify found the write not applied (entity_id -> commanded W).

        A STREAM that reverts its ``base_load`` near the box reserve shows up here — so the
        dashboard can flag "the box isn't honouring the setpoint" without reading the logs.
        """
        return dict(self._verify_failures)

    def duplicate_entities(self) -> dict[str, str]:
        """Setpoint entities written by more than one device (entity_id -> "A & B")."""
        return dict(self._duplicate_entities)

    async def apply(
        self,
        per_battery_w: Mapping[str, float],
        soc_by_device: Mapping[str, float],
    ) -> None:
        """Write charge/discharge/mode setpoints from a balancing allocation.

        The per-battery target is written **as-is** (charge setpoint = the allocation,
        quantised to ``_CHARGE_STEP_W``) — no PV is added and nothing is divided by a
        battery count. The regulator drives this in *velocity form* (it integrates on
        the last commanded value and re-reads it), so the setpoint self-discovers the
        right magnitude — including the battery's own PV and any per-battery scaling —
        from the grid error alone (mirrors the community EcoFlow STREAM PI controller).
        Quantising avoids spamming a slow BLE box with sub-step PI ripple.

        Args:
            per_battery_w: Per-battery signed power (positive = charge).
            soc_by_device: Current SoC (%) per device, for the floor/ceiling cuts.
        """
        # Phase 1 — per-device charge/discharge with the SoC floor/ceiling cuts.
        charge: dict[str, float] = {}
        discharge: dict[str, float] = {}
        for name, m in self._managed.items():
            allocated = per_battery_w.get(name, 0.0)
            charge_w = max(0.0, allocated)
            discharge_w = max(0.0, -allocated)
            soc = soc_by_device.get(name)
            if soc is not None:
                if soc <= m.soc_floor:
                    discharge_w = 0.0
                if soc >= m.soc_ceiling:
                    charge_w = 0.0
            charge[name] = round(charge_w / _CHARGE_STEP_W) * _CHARGE_STEP_W
            discharge[name] = discharge_w
        # Phase 2 — mirror each discharge group: the group TOTAL goes to every member's
        # discharge entity (the EcoFlow STREAM mirrors a per-battery base-load to one
        # group total). A member cut to 0 by its SoC floor is excluded from the total.
        for members in self._discharge_groups.values():
            total = sum(discharge[n] for n in members if n in discharge)
            for n in members:
                if n in discharge:
                    discharge[n] = total
        self._last_setpoints = {n: (charge[n], discharge[n]) for n in self._managed}
        # Phase 3 — write.
        for name, base in self._managed.items():
            m = self._with_live_entities(name, base)
            charge_w, discharge_w = charge[name], discharge[name]
            _LOGGER.debug(
                "active-control %s: alloc=%+.0fW soc=%s -> charge=%.0fW discharge=%.0fW",
                name,
                per_battery_w.get(name, 0.0),
                f"{soc_by_device[name]:.0f}" if name in soc_by_device else "?",
                charge_w,
                discharge_w,
            )
            if m.mode_entity is not None:
                await self._apply_mode_battery(m, charge_w, discharge_w)
            elif m.charge_limit_entity is not None:
                await self._apply_charge_gate(name, m, charge_w, soc_by_device.get(name))
            else:
                if m.discharge_entity is not None:
                    await self._write_power(m.discharge_entity, discharge_w)
                if m.charge_entity is not None:
                    await self._write_power(m.charge_entity, charge_w)

    async def _apply_charge_gate(
        self, name: str, m: _Managed, charge_w: float, soc: float | None
    ) -> None:
        """Charge a charge-only station via a SoC-limit gate + a power slider.

        Its charge-power number floors at 100 W (can't be commanded to 0), so the on/off
        is done with the max-charge-SoC limit: raise it to the ceiling to allow charging,
        or drop it to the current SoC to stop. Hysteretic so a near-zero target doesn't
        flap the slow BLE limit write.
        """
        assert m.charge_limit_entity is not None
        on = self._charge_gate_on.get(name, False)
        if charge_w > _CHARGE_GATE_ON_W:
            on = True
        elif charge_w < _CHARGE_GATE_OFF_W:
            on = False
        self._charge_gate_on[name] = on
        if on:
            await self._write_charge_limit(name, m.charge_limit_entity, m.charge_ceiling_pct)
            if m.charge_entity is not None:
                await self._write_power(m.charge_entity, charge_w)
        elif soc is not None:
            # Cap the max-charge SoC at (a floor of) the current level so the box stops —
            # tracking SoC down keeps it from trickling the 100 W minimum back in.
            await self._write_charge_limit(name, m.charge_limit_entity, float(int(soc)))

    async def _write_charge_limit(self, name: str, entity_id: str, value_pct: float) -> None:
        value_pct = self._clamp_to_entity_range(entity_id, value_pct)
        last = self._last_charge_limit.get(name)
        if last is not None and abs(last - value_pct) < 0.5:
            return
        if not self._entity_available(entity_id):
            return
        service_domain = "input_number" if entity_id.startswith("input_number.") else "number"
        try:
            await self._hass.services.async_call(
                service_domain,
                "set_value",
                {"entity_id": entity_id, "value": round(value_pct)},
                blocking=False,
            )
        except Exception:
            _LOGGER.exception(
                "Active control: failed to set %s charge-limit = %.0f%%", entity_id, value_pct
            )
            return
        self._last_charge_limit[name] = value_pct
        _LOGGER.debug("Active control: %s <- charge-limit %.0f%%", entity_id, value_pct)

    async def _apply_mode_battery(self, m: _Managed, charge_w: float, discharge_w: float) -> None:
        """Drive a mode-based battery (e.g. STREAM): one direction at a time.

        The box (BLE, slow) applies its actuators one at a time and only honours a
        power setpoint once it is *actually* in the matching strategy. So the switch
        is performed as **one mutation per tick, in order, each gated on the device's
        ACTUAL state and stopping until it lands**: (1) zero the opposite direction,
        (2) switch the strategy, (3) set the active power. Cramming the three writes
        into one pass (even blocking) leaves ``charging_power_limit`` ignored — it is
        written while the box is still in ``self_powered``. This mirrors the
        community EcoFlow STREAM PI controller, which stops after each step.

        In steady state the first two gates pass through (opposite already 0, strategy
        already set) and only the power is updated. A base load the box re-imposes on
        its own, or a strategy it silently reverts to ``self_powered``, is re-asserted
        — and the active power held back — until it sticks.
        """
        assert m.mode_entity is not None
        if charge_w > _WRITE_EPSILON_W:
            option, active_entity, active_w, opposite = (
                m.charge_option,
                m.charge_entity,
                charge_w,
                m.discharge_entity,
            )
        elif discharge_w > _WRITE_EPSILON_W:
            option, active_entity, active_w, opposite = (
                m.discharge_option,
                m.discharge_entity,
                discharge_w,
                m.charge_entity,
            )
        else:  # idle — zero both, optionally switch to an idle mode
            if m.discharge_entity is not None:
                await self._ensure_zero(m.discharge_entity)
            if m.charge_entity is not None:
                await self._ensure_zero(m.charge_entity)
            if m.idle_option is not None:
                await self._write_mode(m.mode_entity, m.idle_option)
            return

        if _LOGGER.isEnabledFor(logging.DEBUG):
            mode_state = self._hass.states.get(m.mode_entity)
            opp_state = self._hass.states.get(opposite) if opposite else None
            _LOGGER.debug(
                "mode-battery (%s): want %s %.0fW | actual mode=%s opposite(%s)=%s",
                active_entity,
                option,
                active_w,
                mode_state.state if mode_state else "?",
                opposite,
                opp_state.state if opp_state else "-",
            )
        # 1. Zero the opposite direction first; stop until it actually reads 0.
        if m.mode_zeroes_opposite and opposite is not None:
            if not self._reads_nonzero(opposite):
                self._zeroing_attempts.pop(opposite, None)
            elif self._zeroing_attempts.get(opposite, 0) < _MAX_ZEROING_ATTEMPTS:
                self._zeroing_attempts[opposite] = self._zeroing_attempts.get(opposite, 0) + 1
                _LOGGER.debug("mode-battery: step 1 — zero opposite %s", opposite)
                await self._write_power(opposite, 0.0, force=True, blocking=True)
                return
            elif self._zeroing_attempts[opposite] == _MAX_ZEROING_ATTEMPTS:
                # The box keeps re-imposing this value (a STREAM puts its base load back
                # on its own). Holding step 3 back forever means the charge setpoint is
                # never written and the surplus goes to the grid: carry on and retry the
                # zeroing only after a long pause.
                _LOGGER.warning(
                    "Active control: %s keeps reading non-zero after %d zeroing writes — "
                    "continuing with the %s setpoint",
                    opposite,
                    _MAX_ZEROING_ATTEMPTS,
                    option,
                )
                self._zeroing_attempts[opposite] = _MAX_ZEROING_ATTEMPTS + _ZEROING_PAUSE_TICKS
            else:
                self._zeroing_attempts[opposite] -= 1
                if self._zeroing_attempts[opposite] == _MAX_ZEROING_ATTEMPTS:
                    self._zeroing_attempts[opposite] = 0
        # 2. Switch the strategy; stop until the box reports it (it may revert alone).
        if not self._mode_is(m.mode_entity, option):
            _LOGGER.debug("mode-battery: step 2 — switch %s -> %s", m.mode_entity, option)
            await self._write_mode(m.mode_entity, option, blocking=True, force=True)
            return
        # 3. Opposite is 0 and the strategy is in place → set the active power.
        if active_entity is not None:
            _LOGGER.debug("mode-battery: step 3 — set %s = %.0fW", active_entity, active_w)
            await self._write_power(active_entity, active_w)

    async def _ensure_zero(self, entity_id: str) -> None:
        """Force the power setpoint back to 0 when the device reads non-zero.

        The latch in ``_write_power`` tracks what *we* last wrote, so a value the
        device sets on its own (a STREAM's base load) is never corrected. This reads
        the entity's actual state and re-writes 0 only when it has drifted, so the
        opposite direction truly stays off while charging/discharging.
        """
        state = self._hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return
        try:
            current = float(state.state)
        except (TypeError, ValueError):
            return
        if abs(current) > _WRITE_EPSILON_W:
            await self._write_power(entity_id, 0.0, force=True)

    def _reads_nonzero(self, entity_id: str) -> bool:
        """True when the entity reports a non-zero power (so it still needs zeroing).

        Reads the device's ACTUAL state, not the write latch, so a base load the box
        re-imposes on its own is detected. Unknown/unavailable → ``False`` (cannot
        confirm, so do not block the sequence on it).
        """
        state = self._hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return False
        try:
            return abs(float(state.state)) > _WRITE_EPSILON_W
        except (TypeError, ValueError):
            return False

    def _mode_is(self, entity_id: str, option: str) -> bool:
        """True when the select is already on ``option``.

        Uses the device's ACTUAL state so a strategy the box silently reverts (a
        STREAM dropping back to ``self_powered``) is detected; falls back to the
        write latch only when the state is unreadable.
        """
        state = self._hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return self._last_mode.get(entity_id) == option
        return state.state == option

    def _with_live_entities(self, name: str, m: _Managed) -> _Managed:
        """``m`` with each twinned setpoint entity swapped for the one to write now."""
        if not (m.charge_twins or m.discharge_twins or m.mode_twins):
            return m
        return replace(
            m,
            charge_entity=self._resolve(f"{name}/charge", m.charge_entity, m.charge_twins),
            discharge_entity=self._resolve(
                f"{name}/discharge", m.discharge_entity, m.discharge_twins
            ),
            mode_entity=self._resolve(f"{name}/mode", m.mode_entity, m.mode_twins),
        )

    def _resolve(self, slot: str, primary: str | None, twins: Sequence[str]) -> str | None:
        """First entity of ``primary`` then ``twins`` that exists and is available.

        Falls back to the primary when none is, so nothing changes for a setpoint without
        twins, and the usual "skip, entity unavailable" path still applies. A switch is
        logged and forgets the new entity's write latch: its device may have reverted
        while it was not the one being driven.
        """
        if primary is None or not twins:
            return primary
        chosen = primary
        for eid in (primary, *twins):
            state = self._hass.states.get(eid)
            if state is not None and state.state not in ("unknown", "unavailable"):
                chosen = eid
                break
        previous = self._active_entity.get(slot, primary)
        if chosen != previous:
            _LOGGER.info("Active control: %s now written to %s (was %s)", slot, chosen, previous)
            self._last_power.pop(chosen, None)
            self._last_mode.pop(chosen, None)
            # The twin we stop driving keeps its old latch otherwise, and the periodic
            # verify would re-assert it with force — both radios then drive one box.
            self._last_power.pop(previous, None)
            self._last_mode.pop(previous, None)
        self._active_entity[slot] = chosen
        return chosen

    def _entity_available(self, entity_id: str) -> bool:
        """False when the target entity is explicitly unavailable/unknown.

        A BLE device (a STREAM inverter) drops off the bus at night and its entities
        go ``unavailable``: writing to them then just logs "missing or not currently
        available" and does nothing, so skip it (no log spam, no pretend-action). A
        ``None`` state (entity not in the state machine yet) is treated as writable —
        let the service call surface a genuine misconfiguration.
        """
        state = self._hass.states.get(entity_id)
        return state is None or state.state not in ("unknown", "unavailable")

    async def reset(self) -> None:
        """Command all managed power setpoints to 0 W (e.g. when suspended)."""
        for name, base in self._managed.items():
            m = self._with_live_entities(name, base)
            if m.discharge_entity is not None:
                await self._write_power(m.discharge_entity, 0.0)
            if m.charge_entity is not None:
                await self._write_power(m.charge_entity, 0.0)

    def _clamp_to_entity_range(self, entity_id: str, value: float) -> float:
        """Clamp a value to the target number entity's declared ``min``/``max``.

        A ``number`` exposes its valid range as attributes; ``number.set_value`` raises
        ``ServiceValidationError`` for anything outside it. Writing e.g. 1100 W to a
        STREAM ``charging_power_limit`` capped at 1050 W then fails *every* tick and,
        because the latch would store the un-applied 1100, ``verify_writes`` reads back
        1050, sees a mismatch and re-writes 1100 forever. Clamping first makes the write
        land and the latch hold a reachable value, so the loop settles.
        """
        state = self._hass.states.get(entity_id)
        if state is None:
            return value
        attrs = getattr(state, "attributes", None)
        if not isinstance(attrs, Mapping):
            return value
        lo = attrs.get("min")
        hi = attrs.get("max")
        clamped = value
        try:
            if hi is not None and clamped > float(hi):
                clamped = float(hi)
            if lo is not None and clamped < float(lo):
                clamped = float(lo)
        except (TypeError, ValueError):
            return value
        if abs(clamped - value) > _WRITE_EPSILON_W:
            _LOGGER.debug(
                "Active control: %s clamped %.0f -> %.0f (entity range %s..%s)",
                entity_id,
                value,
                clamped,
                lo,
                hi,
            )
        return clamped

    async def _call_service(
        self, domain: str, service: str, data: dict[str, object], *, blocking: bool
    ) -> None:
        """Call a service; a blocking call is bounded so a slow device cannot stall the tick."""
        if not blocking:
            await self._hass.services.async_call(domain, service, data, blocking=False)
            return
        async with asyncio.timeout(_BLOCKING_CALL_TIMEOUT_S):
            await self._hass.services.async_call(domain, service, data, blocking=True)

    async def _write_power(
        self, entity_id: str, value_w: float, *, blocking: bool = False, force: bool = False
    ) -> None:
        value_w = self._clamp_to_entity_range(entity_id, value_w)
        last = self._last_power.get(entity_id)
        if not force and last is not None and abs(last - value_w) < _WRITE_EPSILON_W:
            return
        if not self._entity_available(entity_id):
            _LOGGER.debug(
                "Active control: skip %s = %.0f W (entity unavailable)", entity_id, value_w
            )
            return
        service_domain = "input_number" if entity_id.startswith("input_number.") else "number"
        try:
            await self._call_service(
                service_domain,
                "set_value",
                {"entity_id": entity_id, "value": round(value_w, 1)},
                blocking=blocking,
            )
        except TimeoutError:
            _LOGGER.warning(
                "Active control: %s = %.0f W not acknowledged within %.0f s — retrying next tick",
                entity_id,
                value_w,
                _BLOCKING_CALL_TIMEOUT_S,
            )
            return
        except Exception:
            _LOGGER.exception("Active control: failed to write %s = %.0f W", entity_id, value_w)
            return
        self._last_power[entity_id] = value_w
        _LOGGER.debug("Active control: %s <- %.0f W", entity_id, value_w)

    async def _write_mode(
        self, entity_id: str, mode: str, *, blocking: bool = False, force: bool = False
    ) -> None:
        if not force and self._last_mode.get(entity_id) == mode:
            return
        if not self._entity_available(entity_id):
            _LOGGER.debug("Active control: skip %s mode %s (entity unavailable)", entity_id, mode)
            return
        service_domain = "input_select" if entity_id.startswith("input_select.") else "select"
        try:
            await self._call_service(
                service_domain,
                "select_option",
                {"entity_id": entity_id, "option": mode},
                blocking=blocking,
            )
        except TimeoutError:
            _LOGGER.warning(
                "Active control: %s mode %s not acknowledged within %.0f s — retrying next tick",
                entity_id,
                mode,
                _BLOCKING_CALL_TIMEOUT_S,
            )
            return
        except Exception:
            _LOGGER.exception("Active control: failed to set %s mode = %s", entity_id, mode)
            return
        self._last_mode[entity_id] = mode
        _LOGGER.debug("Active control: %s <- mode %s", entity_id, mode)
