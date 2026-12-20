"""Tests for fleet-target resolution and slew limiting."""

import pytest

from custom_components.solarbalance.core.controllers.regulation import (
    DischargeCapInput,
    RegulationInputs,
    apply_slew_limit,
    fleet_discharge_cap_w,
    resolve_fleet_target_w,
    resolve_total_power,
)


def _inp(**kw: object) -> RegulationInputs:
    """RegulationInputs with neutral defaults; override per test."""
    base: dict[str, object] = {
        "zi_regulating": True,
        "current_fleet_w": 0.0,
        "zi_correction_w": 0.0,
        "absolute_target_w": 0.0,
        "steering_w": 0.0,
        "eq_bias_w": 0.0,
        "grid_filtered_w": 0.0,
        "controllable_mppt_w": 0.0,
        "nc_charge_offset_w": 0.0,
        "noncontrollable_charging": False,
        "zi_hysteresis_w": 50.0,
        "no_battery_export": False,
        "max_import_w": None,
        "max_export_w": None,
    }
    base.update(kw)
    return RegulationInputs(**base)  # type: ignore[arg-type]


class TestResolveTotalPower:
    def test_surplus_charges_when_exporting(self) -> None:
        # Exporting (grid < -hyst) → no-charge floor is skipped → charge passes.
        out = resolve_total_power(_inp(grid_filtered_w=-800.0, zi_correction_w=800.0))
        assert out.total_w == pytest.approx(800.0)

    def test_no_charge_floor_at_balance_floors_to_own_solar(self) -> None:
        # grid ~0, no cloud charging → don't charge from grid: floor at -mppt.
        out = resolve_total_power(
            _inp(grid_filtered_w=0.0, zi_correction_w=500.0, controllable_mppt_w=200.0)
        )
        assert out.total_w == pytest.approx(-200.0)

    def test_no_charge_floor_grazing_the_target_does_not_thrash_the_binding(self) -> None:
        # Real steady-state case: the fleet discharges ~825 W to cover the house, and
        # the -controllable_mppt floor sits ~2 W away. The floor *applies* (clamps to
        # -825) but must NOT claim the binding on a sub-deadband move — otherwise the
        # label flips base<->no_charge_floor every tick with no control effect, spamming
        # the logbook. (Observed live 2026-07-21: base<->no_charge_floor for 9 min while
        # grid stayed at 0 and the command never moved.)
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                current_fleet_w=-823.0,
                loop_base_w=-823.0,
                controllable_mppt_w=825.0,
            )
        )
        assert out.total_w == pytest.approx(-825.0)  # floor still applied
        assert out.binding == "base"  # but not relabelled on a 2 W graze

    def test_no_charge_floor_allows_charging_a_real_pv_surplus(self) -> None:
        # Fleet already charging its PV surplus holds the raw grid ~0, but the *natural*
        # grid exports and there is real PV → don't force output (the morning yoyo).
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                current_fleet_w=500.0,
                zi_correction_w=100.0,
                controllable_mppt_w=600.0,
            )
        )
        assert out.total_w == pytest.approx(600.0)  # charges (500 + 100), not floored
        assert out.binding == "base"

    def test_charge_priority_pull_overrides_equaliser_discharge(self) -> None:
        # An equaliser discharge (eq_bias) + no-charge floor would push the fleet to output
        # its PV; a low charge-priority battery (River 2) pulls the target back to CHARGE
        # the surplus so the balancer can route it there first.
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                eq_bias_w=400.0,
                controllable_mppt_w=600.0,
                charge_priority_pull_w=468.0,
            )
        )
        assert out.total_w == pytest.approx(468.0)
        assert out.binding == "charge_priority"

    def test_charge_priority_pull_never_reduces_a_larger_charge(self) -> None:
        # It is a floor (max), so a genuine larger charge from the ZI loop wins.
        out = resolve_total_power(
            _inp(grid_filtered_w=-1000.0, zi_correction_w=1000.0, charge_priority_pull_w=300.0)
        )
        assert out.total_w == pytest.approx(1000.0)
        assert out.binding == "base"

    def test_no_charge_floor_fires_without_pv_even_if_natural_grid_exports(self) -> None:
        # No PV (a cloud battery discharging at night looks like a surplus on the natural
        # grid): the floor must still fire to block a round-trip, not allow charging.
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                current_fleet_w=500.0,
                zi_correction_w=100.0,
                controllable_mppt_w=0.0,
            )
        )
        assert out.total_w == pytest.approx(0.0)  # floored at -mppt (=0) → no charge
        assert out.binding == "no_charge_floor"

    def test_no_charge_floor_near_full_allows_pv_self_charge_not_grid(self) -> None:
        # Near full: charge the battery's own PV (floor relaxes to 0, not forced to
        # -mppt output) but still refuse a grid/cloud charge (capped at 0, not +500).
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                zi_correction_w=500.0,
                controllable_mppt_w=200.0,
                fleet_near_full=True,
            )
        )
        assert out.total_w == pytest.approx(0.0)  # PV self-charge ok, grid charge blocked

    def test_no_charge_floor_bypassed_when_cloud_charging(self) -> None:
        out = resolve_total_power(
            _inp(
                grid_filtered_w=0.0,
                zi_correction_w=500.0,
                controllable_mppt_w=200.0,
                noncontrollable_charging=True,
            )
        )
        assert out.total_w == pytest.approx(500.0)

    def test_no_battery_export_caps_discharge_into_export(self) -> None:
        states = {"grid_filtered_w": -300.0, "zi_correction_w": -500.0}
        assert resolve_total_power(_inp(**states)).total_w == pytest.approx(-500.0)
        assert resolve_total_power(_inp(no_battery_export=True, **states)).total_w == pytest.approx(
            0.0
        )

    def test_no_feed_floor_covers_load_not_cloud_charge(self) -> None:
        # Import 600 of which 400 is the cloud charging: cover 200, leave 400.
        out = resolve_total_power(
            _inp(
                grid_filtered_w=600.0,
                zi_correction_w=-600.0,
                nc_charge_offset_w=400.0,
                noncontrollable_charging=True,
            )
        )
        assert out.total_w == pytest.approx(-200.0)

    def test_eq_discharge_floor_lets_fleet_output_pv_past_no_export(self) -> None:
        # Equaliser wants a big discharge; without the floor the export clamp caps at
        # the grid=0 point, with it the fleet may output down to -mppt (its PV).
        states: dict[str, object] = {
            "grid_filtered_w": -2.0,
            "current_fleet_w": -312.0,
            "eq_bias_w": 1200.0,
            "controllable_mppt_w": 703.0,
            "max_export_w": 0.0,
        }
        strict = resolve_total_power(_inp(**states))
        assert strict.total_w == pytest.approx(-310.0)  # capped at grid=0
        relaxed = resolve_total_power(_inp(**states, eq_discharge_floor_w=-703.0))
        assert relaxed.total_w == pytest.approx(-703.0)  # outputs all its PV

    def test_eq_discharge_floor_overrides_no_feed_when_cloud_charging(self) -> None:
        # Cloud battery charging (nc_charge_offset > 0) would normally cap the discharge
        # at ~0 (no_feed). With the equaliser routing PV, the fleet may still output its
        # PV down to -mppt to charge the lower-SoC cloud battery.
        base: dict[str, object] = {
            "grid_filtered_w": 1.0,
            "current_fleet_w": -7.0,
            "eq_bias_w": 817.0,
            "controllable_mppt_w": 817.0,
            "nc_charge_offset_w": 8.0,
            "noncontrollable_charging": True,
        }
        blocked = resolve_total_power(_inp(**base))
        assert blocked.total_w == pytest.approx(0.0)  # no_feed caps at 0
        assert blocked.binding == "no_feed"
        # Partial back-off (floor above the equaliser offer): no_feed is relaxed to it,
        # the fleet outputs PV past the cap, and the binding reads as routing.
        routed = resolve_total_power(_inp(**base, eq_discharge_floor_w=-400.0))
        assert routed.total_w == pytest.approx(-400.0)  # PV routed past the no_feed cap
        assert routed.binding == "eq_pv_route"  # labelled as routing, not blocking

    def test_eq_discharge_floor_without_pv_is_labelled_cloud_relief(self) -> None:
        # No PV (controllable_mppt 0) but the floor binds → it's the night cloud-relief
        # (cover the home from stored energy), not PV-routing.
        out = resolve_total_power(
            _inp(
                grid_filtered_w=1.0,
                current_fleet_w=-7.0,
                eq_bias_w=300.0,
                controllable_mppt_w=0.0,
                nc_charge_offset_w=8.0,
                noncontrollable_charging=True,
                eq_discharge_floor_w=-250.0,
            )
        )
        assert out.total_w == pytest.approx(-250.0)
        assert out.binding == "cloud_relief"

    def test_eq_discharge_floor_never_drains_battery_below_mppt(self) -> None:
        # The floor is -mppt: the equaliser can output the PV but not drain the cells.
        out = resolve_total_power(
            _inp(
                grid_filtered_w=-2.0,
                current_fleet_w=-312.0,
                eq_bias_w=5000.0,  # huge offer
                controllable_mppt_w=703.0,
                max_export_w=0.0,
                eq_discharge_floor_w=-703.0,
            )
        )
        assert out.total_w == pytest.approx(-703.0)  # never below -mppt

    def test_binding_reports_the_clamp_that_set_the_target(self) -> None:
        out = resolve_total_power(
            _inp(
                grid_filtered_w=600.0,
                zi_correction_w=-600.0,
                nc_charge_offset_w=400.0,
                noncontrollable_charging=True,
            )
        )
        assert out.binding == "no_feed"

    def test_binding_base_when_nothing_clamps(self) -> None:
        out = resolve_total_power(_inp(grid_filtered_w=-800.0, zi_correction_w=800.0))
        assert out.binding == "base"

    def test_equaliser_offer_forces_discharge(self) -> None:
        # Positive offer forces at least that much discharge (exporting → no floor).
        out = resolve_total_power(_inp(grid_filtered_w=-800.0, eq_bias_w=300.0))
        assert out.total_w == pytest.approx(-300.0)

    def test_grid_constraint_caps_export(self) -> None:
        out = resolve_total_power(
            _inp(grid_filtered_w=0.0, zi_correction_w=-2000.0, max_export_w=500.0)
        )
        assert out.total_w == pytest.approx(-500.0)

    def test_not_regulating_uses_absolute_target_but_still_grid_clamped(self) -> None:
        out = resolve_total_power(
            _inp(zi_regulating=False, absolute_target_w=-1000.0, max_export_w=300.0)
        )
        assert out.total_w == pytest.approx(-300.0)


class TestResolveFleetTarget:
    def test_zi_regulating_uses_current_power_plus_correction(self) -> None:
        # Fleet currently discharging 300 W, PI asks for +500 → target -300+500.
        target = resolve_fleet_target_w(
            zi_regulating=True,
            current_fleet_w=-300.0,
            zi_correction_w=500.0,
            absolute_target_w=9999.0,  # must be ignored
            steering_w=0.0,
        )
        assert target == pytest.approx(200.0)

    def test_zi_not_regulating_uses_absolute_target(self) -> None:
        target = resolve_fleet_target_w(
            zi_regulating=False,
            current_fleet_w=-300.0,
            zi_correction_w=500.0,  # must be ignored
            absolute_target_w=1200.0,
            steering_w=0.0,
        )
        assert target == pytest.approx(1200.0)

    @pytest.mark.parametrize("zi_regulating", [True, False])
    def test_steering_is_always_added(self, zi_regulating: bool) -> None:
        target = resolve_fleet_target_w(
            zi_regulating=zi_regulating,
            current_fleet_w=0.0,
            zi_correction_w=0.0,
            absolute_target_w=0.0,
            steering_w=-150.0,
        )
        assert target == pytest.approx(-150.0)

    def test_velocity_form_integrates_on_last_command(self) -> None:
        # With loop_base_w given, the ZI integrates on the last *command* (500), not
        # on the measured fleet (0) — so the decoupled-actuator (STREAM) case converges.
        target = resolve_fleet_target_w(
            zi_regulating=True,
            current_fleet_w=0.0,  # measured fleet (ignored when loop_base given)
            zi_correction_w=100.0,
            absolute_target_w=0.0,
            steering_w=0.0,
            loop_base_w=500.0,
        )
        assert target == pytest.approx(600.0)

    def test_measured_form_when_no_loop_base(self) -> None:
        # Default (loop_base_w None) keeps the measured-form base, unchanged behaviour.
        target = resolve_fleet_target_w(
            zi_regulating=True,
            current_fleet_w=0.0,
            zi_correction_w=100.0,
            absolute_target_w=0.0,
            steering_w=0.0,
        )
        assert target == pytest.approx(100.0)


class TestSlewLimit:
    def test_no_previous_command_passes_through(self) -> None:
        assert apply_slew_limit(2000.0, None, 800.0) == 2000.0

    def test_disabled_when_max_ramp_zero(self) -> None:
        assert apply_slew_limit(2000.0, 0.0, 0.0) == 2000.0

    def test_clamps_rising_step(self) -> None:
        assert apply_slew_limit(2000.0, 100.0, 800.0) == pytest.approx(900.0)

    def test_clamps_falling_step(self) -> None:
        assert apply_slew_limit(-2000.0, 100.0, 800.0) == pytest.approx(-700.0)

    def test_small_change_within_limit_unchanged(self) -> None:
        assert apply_slew_limit(300.0, 100.0, 800.0) == pytest.approx(300.0)

    @pytest.mark.parametrize(
        ("target_w", "expected_w"),
        [(2000.0, 2000.0), (-2000.0, -700.0)],
    )
    def test_unlimited_up_lifts_only_the_ceiling(self, target_w: float, expected_w: float) -> None:
        assert apply_slew_limit(target_w, 100.0, 800.0, unlimited_up=True) == pytest.approx(
            expected_w
        )

    def test_oscillation_is_damped_over_ticks(self) -> None:
        # A command oscillating between +2000 and -2000 is ramp-limited so the
        # actual command crawls instead of slamming between extremes.
        last = 0.0
        commands = []
        for desired in (2000.0, -2000.0, 2000.0, -2000.0):
            last = apply_slew_limit(desired, last, 800.0)
            commands.append(last)
        assert commands == [
            pytest.approx(800.0),
            pytest.approx(0.0),
            pytest.approx(800.0),
            pytest.approx(0.0),
        ]


@pytest.mark.parametrize(
    ("batteries", "cap_w"),
    [
        ([], 0.0),
        ([DischargeCapInput(2300.0)], 2300.0),
        ([DischargeCapInput(2300.0), DischargeCapInput(1000.0)], 3300.0),
        # Mirrored STREAMs share ONE system value: the group delivers its max once.
        ([DischargeCapInput(2300.0, "Stream"), DischargeCapInput(2300.0, "Stream")], 2300.0),
        ([DischargeCapInput(2300.0, "Stream"), DischargeCapInput(1500.0, "Stream")], 2300.0),
        ([DischargeCapInput(2300.0, "Stream"), DischargeCapInput(800.0)], 3100.0),
    ],
)
def test_fleet_discharge_cap_counts_a_mirror_group_once(
    batteries: list[DischargeCapInput], cap_w: float
) -> None:
    assert fleet_discharge_cap_w(batteries) == cap_w
