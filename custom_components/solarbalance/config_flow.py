"""Config flow for SolarBalance."""

import logging
from dataclasses import dataclass
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_ACTUATOR_LAG_S,
    CONF_ANTICIPATION_HORIZON_MIN,
    CONF_ANTICIPATION_MARGIN_W,
    CONF_ANTICIPATORY_CURTAILMENT_ENABLED,
    CONF_APPLIANCE_POWER_ENTITIES,
    CONF_BACKUP_RESERVE_SOC_PCT,
    CONF_BALANCE_HYSTERESIS_ENABLED,
    CONF_BASELINE_FLOOR_MARGIN_W,
    CONF_BASELINE_WINDOW_END_H,
    CONF_BASELINE_WINDOW_START_H,
    CONF_DRY_RUN,
    CONF_EVENING_PEAK_END_H,
    CONF_EVENING_PEAK_START_H,
    CONF_EVENING_RESERVE_ENABLED,
    CONF_EVENING_RESERVE_MAX_PCT,
    CONF_EVENING_SHED_ENABLED,
    CONF_EVENING_SHED_MIN_POWER_W,
    CONF_EXPORT_PRICE,
    CONF_FLEET_REVERSAL_DWELL_S,
    CONF_FORECAST_SAFETY_FACTOR,
    CONF_GRID_BACKUP_ENTITY,
    CONF_HC_END,
    CONF_HC_PRICE,
    CONF_HC_START,
    CONF_HP_PRICE,
    CONF_IMPORT_PRICE,
    CONF_LOAD_CONTROL_ENABLED,
    CONF_LOCAL_AC_LOAD_ENTITIES,
    CONF_LOOP_TUNING_ENABLED,
    CONF_MAX_RAMP_W,
    CONF_NO_BATTERY_EXPORT,
    CONF_NONCONTROLLABLE_STALE_S,
    CONF_NOTIFICATIONS_ENABLED,
    CONF_OVERLOAD_PROTECTION_ENABLED,
    CONF_PHASES,
    CONF_PREDICTIVE_CONTROL_ENABLED,
    CONF_PRIORITIES,
    CONF_PV_DROP_COMPENSATION_ENABLED,
    CONF_PV_FORECAST_ENTITY,
    CONF_PV_FORECAST_TOMORROW_ENTITY,
    CONF_SOC_EQUALISER_ENABLED,
    CONF_SOC_EQUALISER_MAX_W,
    CONF_SOLAR_FALLBACK_ENABLED,
    CONF_SOLAR_FALLBACK_SAFETY_PCT,
    CONF_SPOT_MARKUP,
    CONF_SPOT_PRICE_ENTITY,
    CONF_SUBSCRIBED_POWER_KVA,
    CONF_TARIFF_TYPE,
    CONF_TEMPO_COLOR_ENTITY,
    CONF_TEMPO_COLOR_TOMORROW_ENTITY,
    CONF_TEMPO_RED_PREP_ENABLED,
    CONF_TEMPO_RED_PREP_SOC_PCT,
    CONF_TICK_INTERVAL_S,
    CONF_VACATION_SOC_MAX_PCT,
    CONF_WEATHER_MIN_LEVEL,
    CONF_WEATHER_PHENOMENA,
    CONF_WEATHER_WARNING_ENTITY,
    CONF_ZERO_INJECTION_ENABLED,
    CONF_ZERO_INJECTION_HYSTERESIS_W,
    CONF_ZERO_INJECTION_KP,
    CONF_ZERO_INJECTION_SETPOINT_W,
    DEFAULT_ACTUATOR_LAG_S,
    DEFAULT_ANTICIPATION_HORIZON_MIN,
    DEFAULT_ANTICIPATION_MARGIN_W,
    DEFAULT_BACKUP_RESERVE_SOC_PCT,
    DEFAULT_BALANCE_HYSTERESIS_ENABLED,
    DEFAULT_BASELINE_FLOOR_MARGIN_W,
    DEFAULT_BASELINE_WINDOW_END_H,
    DEFAULT_BASELINE_WINDOW_START_H,
    DEFAULT_DRY_RUN,
    DEFAULT_EVENING_PEAK_END_H,
    DEFAULT_EVENING_PEAK_START_H,
    DEFAULT_EVENING_RESERVE_MAX_PCT,
    DEFAULT_EVENING_SHED_MIN_POWER_W,
    DEFAULT_EXPORT_PRICE,
    DEFAULT_FLEET_REVERSAL_DWELL_S,
    DEFAULT_FORECAST_SAFETY_FACTOR,
    DEFAULT_HC_END,
    DEFAULT_HC_PRICE,
    DEFAULT_HC_START,
    DEFAULT_HP_PRICE,
    DEFAULT_IMPORT_PRICE,
    DEFAULT_LOOP_TUNING_ENABLED,
    DEFAULT_MAX_RAMP_W,
    DEFAULT_NO_BATTERY_EXPORT,
    DEFAULT_NONCONTROLLABLE_STALE_S,
    DEFAULT_OVERLOAD_PROTECTION_ENABLED,
    DEFAULT_PHASES,
    DEFAULT_PV_DROP_COMPENSATION_ENABLED,
    DEFAULT_SOC_EQUALISER_MAX_W,
    DEFAULT_SOLAR_FALLBACK_SAFETY_PCT,
    DEFAULT_SPOT_MARKUP,
    DEFAULT_TARIFF_TYPE,
    DEFAULT_TEMPO_RED_PREP_SOC_PCT,
    DEFAULT_TICK_INTERVAL_S,
    DEFAULT_VACATION_SOC_MAX_PCT,
    DEFAULT_WEATHER_MIN_LEVEL,
    DEFAULT_ZERO_INJECTION_HYSTERESIS_W,
    DEFAULT_ZERO_INJECTION_KP,
    DOMAIN,
)
from .core.models import StrategyKind
from .core.weather import PHENOMENA

_LOGGER = logging.getLogger(__name__)

# Key of the collapsed "advanced" section folding the expert tuning fields. The
# form returns its fields nested under this key; _flatten_sections merges them up.
_ADVANCED_SECTION = "advanced"


def _flatten_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Merge a collapsible section's sub-dict (the ``advanced`` group) up to top level.

    A ``section`` returns its fields nested (``user_input["advanced"][...]``); the
    rest of the flow stores options flat, so unwrap it here.
    """
    flat = dict(user_input)
    nested = flat.pop(_ADVANCED_SECTION, None)
    if isinstance(nested, dict):
        flat.update(nested)
    return flat


# Optional entity selectors whose empty string is normalised to None.
_OPTIONAL_ENTITY_KEYS = (
    CONF_PV_DROP_COMPENSATION_ENABLED,
    CONF_PV_FORECAST_ENTITY,
    CONF_PV_FORECAST_TOMORROW_ENTITY,
    CONF_WEATHER_WARNING_ENTITY,
    CONF_TEMPO_COLOR_ENTITY,
    CONF_TEMPO_COLOR_TOMORROW_ENTITY,
    CONF_SPOT_PRICE_ENTITY,
)

_DEFAULT_PRIORITIES = [
    StrategyKind.SELF_CONSUMPTION.value,
    StrategyKind.COST_MIN.value,
    StrategyKind.BACKUP.value,
    StrategyKind.LONGEVITY.value,
    StrategyKind.PEAK_SHAVING.value,
    StrategyKind.REVENUE_MAX.value,
]


def _general_main_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Régulation : champs principaux + une section « avancé » repliée.

    The simple set is always shown; the expert tuning (gains, filters, windows…)
    lives in a collapsed ``section`` — expanded inline on demand, with no dependency
    on HA's global Advanced Mode. Feature *details* (equaliser cap, Tempo-red SoC,
    shedding power, weather phenomena) live in their own wizard sub-steps, shown only
    when the matching toggle is on.
    """
    fields: dict[Any, Any] = {
        # --- Simple (always shown) ---
        vol.Optional(
            CONF_ZERO_INJECTION_ENABLED, default=d.get(CONF_ZERO_INJECTION_ENABLED, True)
        ): bool,
        vol.Optional(
            CONF_ZERO_INJECTION_SETPOINT_W, default=d.get(CONF_ZERO_INJECTION_SETPOINT_W, 0)
        ): vol.Coerce(int),
        vol.Optional(CONF_PHASES, default=d.get(CONF_PHASES, DEFAULT_PHASES)): vol.In([1, 3]),
        vol.Optional(
            CONF_SUBSCRIBED_POWER_KVA, default=d.get(CONF_SUBSCRIBED_POWER_KVA, 6)
        ): vol.All(int, vol.Range(min=3, max=36)),
        vol.Optional(
            CONF_BACKUP_RESERVE_SOC_PCT,
            default=d.get(CONF_BACKUP_RESERVE_SOC_PCT, DEFAULT_BACKUP_RESERVE_SOC_PCT),
        ): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
        vol.Optional(
            CONF_ACTIVE_CONTROL_ENABLED, default=d.get(CONF_ACTIVE_CONTROL_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_LOAD_CONTROL_ENABLED, default=d.get(CONF_LOAD_CONTROL_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_NOTIFICATIONS_ENABLED, default=d.get(CONF_NOTIFICATIONS_ENABLED, True)
        ): bool,
        vol.Optional(
            CONF_NO_BATTERY_EXPORT,
            default=d.get(CONF_NO_BATTERY_EXPORT, DEFAULT_NO_BATTERY_EXPORT),
        ): bool,
        vol.Optional(
            CONF_LOCAL_AC_LOAD_ENTITIES,
            default=d.get(CONF_LOCAL_AC_LOAD_ENTITIES, []),
        ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", multiple=True)),
        vol.Optional(
            CONF_APPLIANCE_POWER_ENTITIES,
            default=d.get(CONF_APPLIANCE_POWER_ENTITIES, []),
        ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", multiple=True)),
        vol.Optional(CONF_GRID_BACKUP_ENTITY, default=d.get(CONF_GRID_BACKUP_ENTITY, "")): _entity(
            "sensor"
        ),
        vol.Optional(
            CONF_SOLAR_FALLBACK_ENABLED,
            default=d.get(CONF_SOLAR_FALLBACK_ENABLED, False),
        ): bool,
        vol.Optional(
            CONF_EVENING_RESERVE_ENABLED,
            default=d.get(CONF_EVENING_RESERVE_ENABLED, False),
        ): bool,
        vol.Optional(
            CONF_BALANCE_HYSTERESIS_ENABLED,
            default=d.get(CONF_BALANCE_HYSTERESIS_ENABLED, DEFAULT_BALANCE_HYSTERESIS_ENABLED),
        ): bool,
        vol.Optional(
            CONF_LOOP_TUNING_ENABLED,
            default=d.get(CONF_LOOP_TUNING_ENABLED, DEFAULT_LOOP_TUNING_ENABLED),
        ): bool,
        vol.Optional(
            CONF_PV_DROP_COMPENSATION_ENABLED,
            default=d.get(CONF_PV_DROP_COMPENSATION_ENABLED, DEFAULT_PV_DROP_COMPENSATION_ENABLED),
        ): bool,
        vol.Optional(
            CONF_SOC_EQUALISER_ENABLED, default=d.get(CONF_SOC_EQUALISER_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_PREDICTIVE_CONTROL_ENABLED, default=d.get(CONF_PREDICTIVE_CONTROL_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_ANTICIPATORY_CURTAILMENT_ENABLED,
            default=d.get(CONF_ANTICIPATORY_CURTAILMENT_ENABLED, False),
        ): bool,
        vol.Optional(
            CONF_OVERLOAD_PROTECTION_ENABLED,
            default=d.get(CONF_OVERLOAD_PROTECTION_ENABLED, DEFAULT_OVERLOAD_PROTECTION_ENABLED),
        ): bool,
        vol.Optional(
            CONF_EVENING_SHED_ENABLED, default=d.get(CONF_EVENING_SHED_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_TEMPO_RED_PREP_ENABLED, default=d.get(CONF_TEMPO_RED_PREP_ENABLED, False)
        ): bool,
        vol.Optional(
            CONF_VACATION_SOC_MAX_PCT,
            default=d.get(CONF_VACATION_SOC_MAX_PCT, DEFAULT_VACATION_SOC_MAX_PCT),
        ): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
        vol.Optional(
            CONF_WEATHER_WARNING_ENTITY, default=d.get(CONF_WEATHER_WARNING_ENTITY, "")
        ): _entity("binary_sensor", "sensor"),
        vol.Optional(
            CONF_WEATHER_MIN_LEVEL,
            default=d.get(CONF_WEATHER_MIN_LEVEL, DEFAULT_WEATHER_MIN_LEVEL),
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=["jaune", "orange", "rouge"],
                translation_key="weather_min_level",
            )
        ),
    }
    # --- Expert tuning, folded into a collapsed section (expand on demand) ---
    fields[vol.Optional(_ADVANCED_SECTION)] = section(
        vol.Schema(
            {
                vol.Optional(
                    CONF_TICK_INTERVAL_S,
                    default=d.get(CONF_TICK_INTERVAL_S, DEFAULT_TICK_INTERVAL_S),
                ): vol.All(int, vol.Range(min=5, max=60)),
                vol.Optional(
                    CONF_ZERO_INJECTION_KP,
                    default=d.get(CONF_ZERO_INJECTION_KP, DEFAULT_ZERO_INJECTION_KP),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=2.0)),
                vol.Optional(
                    CONF_ZERO_INJECTION_HYSTERESIS_W,
                    default=d.get(
                        CONF_ZERO_INJECTION_HYSTERESIS_W, DEFAULT_ZERO_INJECTION_HYSTERESIS_W
                    ),
                ): vol.All(int, vol.Range(min=0)),
                vol.Optional(
                    CONF_ACTUATOR_LAG_S,
                    default=d.get(CONF_ACTUATOR_LAG_S, DEFAULT_ACTUATOR_LAG_S),
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
                vol.Optional(
                    CONF_MAX_RAMP_W, default=d.get(CONF_MAX_RAMP_W, DEFAULT_MAX_RAMP_W)
                ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional(CONF_DRY_RUN, default=d.get(CONF_DRY_RUN, DEFAULT_DRY_RUN)): bool,
                vol.Optional(
                    CONF_BASELINE_WINDOW_START_H,
                    default=d.get(CONF_BASELINE_WINDOW_START_H, DEFAULT_BASELINE_WINDOW_START_H),
                ): vol.All(int, vol.Range(min=0, max=23)),
                vol.Optional(
                    CONF_BASELINE_WINDOW_END_H,
                    default=d.get(CONF_BASELINE_WINDOW_END_H, DEFAULT_BASELINE_WINDOW_END_H),
                ): vol.All(int, vol.Range(min=0, max=23)),
                vol.Optional(
                    CONF_NONCONTROLLABLE_STALE_S,
                    default=d.get(CONF_NONCONTROLLABLE_STALE_S, DEFAULT_NONCONTROLLABLE_STALE_S),
                ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional(
                    CONF_BASELINE_FLOOR_MARGIN_W,
                    default=d.get(CONF_BASELINE_FLOOR_MARGIN_W, DEFAULT_BASELINE_FLOOR_MARGIN_W),
                ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional(
                    CONF_FLEET_REVERSAL_DWELL_S,
                    default=d.get(CONF_FLEET_REVERSAL_DWELL_S, DEFAULT_FLEET_REVERSAL_DWELL_S),
                ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                vol.Optional(
                    CONF_ANTICIPATION_HORIZON_MIN,
                    default=d.get(CONF_ANTICIPATION_HORIZON_MIN, DEFAULT_ANTICIPATION_HORIZON_MIN),
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=30)),
                vol.Optional(
                    CONF_EVENING_PEAK_START_H,
                    default=d.get(CONF_EVENING_PEAK_START_H, DEFAULT_EVENING_PEAK_START_H),
                ): vol.All(vol.Coerce(int), vol.Range(min=12, max=23)),
                vol.Optional(
                    CONF_EVENING_PEAK_END_H,
                    default=d.get(CONF_EVENING_PEAK_END_H, DEFAULT_EVENING_PEAK_END_H),
                ): vol.All(vol.Coerce(int), vol.Range(min=13, max=24)),
                vol.Optional(
                    CONF_EVENING_RESERVE_MAX_PCT,
                    default=d.get(CONF_EVENING_RESERVE_MAX_PCT, DEFAULT_EVENING_RESERVE_MAX_PCT),
                ): vol.All(vol.Coerce(int), vol.Range(min=10, max=90)),
                vol.Optional(
                    CONF_SOLAR_FALLBACK_SAFETY_PCT,
                    default=d.get(
                        CONF_SOLAR_FALLBACK_SAFETY_PCT, DEFAULT_SOLAR_FALLBACK_SAFETY_PCT
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=10, max=100)),
                vol.Optional(
                    CONF_ANTICIPATION_MARGIN_W,
                    default=d.get(CONF_ANTICIPATION_MARGIN_W, DEFAULT_ANTICIPATION_MARGIN_W),
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=2000)),
            }
        ),
        {"collapsed": True},
    )
    return fields


# --- Wizard sub-step builders (shown only when the matching toggle is on) ---


def _eq_internal_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """SoC-equaliser cap — shown only when the equaliser is enabled.

    The fine tuning (gain, deadband, probe step, min-PV, cadence) is fixed at sensible
    defaults and adapted live by the always-on auto-tuner; only the max offer is
    exposed.
    """
    return {
        vol.Optional(
            CONF_SOC_EQUALISER_MAX_W,
            default=d.get(CONF_SOC_EQUALISER_MAX_W, DEFAULT_SOC_EQUALISER_MAX_W),
        ): vol.All(vol.Coerce(int), vol.Range(min=0)),
    }


def _tempo_red_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Tempo red-day prep — shown only when Tempo-red prep is enabled."""
    return {
        vol.Optional(
            CONF_TEMPO_RED_PREP_SOC_PCT,
            default=d.get(CONF_TEMPO_RED_PREP_SOC_PCT, DEFAULT_TEMPO_RED_PREP_SOC_PCT),
        ): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
    }


def _shed_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Evening shedding detail — shown only when shedding is enabled."""
    return {
        vol.Optional(
            CONF_EVENING_SHED_MIN_POWER_W,
            default=d.get(CONF_EVENING_SHED_MIN_POWER_W, DEFAULT_EVENING_SHED_MIN_POWER_W),
        ): vol.All(vol.Coerce(int), vol.Range(min=0)),
    }


def _weather_phenomena_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Storm-triggering phenomena — shown only when a weather entity is set."""
    return {
        vol.Optional(
            CONF_WEATHER_PHENOMENA, default=d.get(CONF_WEATHER_PHENOMENA, list(PHENOMENA))
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(PHENOMENA),
                multiple=True,
                translation_key="weather_phenomena",
            )
        ),
    }


def _general_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Full single-form general schema (initial setup): main + all sub-groups."""
    return {
        **_general_main_fields(d),
        **_eq_internal_fields(d),
        **_tempo_red_fields(d),
        **_shed_fields(d),
        **_weather_phenomena_fields(d),
    }


def _forecast_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Prévision PV (entités Solcast / Forecast.Solar + marge de sécurité)."""
    return {
        vol.Optional(CONF_PV_FORECAST_ENTITY, default=d.get(CONF_PV_FORECAST_ENTITY, "")): _entity(
            "sensor"
        ),
        vol.Optional(
            CONF_PV_FORECAST_TOMORROW_ENTITY, default=d.get(CONF_PV_FORECAST_TOMORROW_ENTITY, "")
        ): _entity("sensor"),
        vol.Optional(
            CONF_FORECAST_SAFETY_FACTOR,
            default=d.get(CONF_FORECAST_SAFETY_FACTOR, DEFAULT_FORECAST_SAFETY_FACTOR),
        ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1.0)),
    }


def _tariff_base_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Tariff step 1: prices + type (the type drives the next wizard step)."""
    return {
        vol.Optional(
            CONF_IMPORT_PRICE, default=d.get(CONF_IMPORT_PRICE, DEFAULT_IMPORT_PRICE)
        ): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional(
            CONF_EXPORT_PRICE, default=d.get(CONF_EXPORT_PRICE, DEFAULT_EXPORT_PRICE)
        ): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional(
            CONF_TARIFF_TYPE, default=d.get(CONF_TARIFF_TYPE, DEFAULT_TARIFF_TYPE)
        ): vol.In(["flat", "hc_hp", "tempo", "spot"]),
    }


def _tariff_hchp_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """HC/HP detail — shown only when tariff type is hc_hp."""
    return {
        vol.Optional(CONF_HC_START, default=d.get(CONF_HC_START, DEFAULT_HC_START)): str,
        vol.Optional(CONF_HC_END, default=d.get(CONF_HC_END, DEFAULT_HC_END)): str,
        vol.Optional(CONF_HC_PRICE, default=d.get(CONF_HC_PRICE, DEFAULT_HC_PRICE)): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
        vol.Optional(CONF_HP_PRICE, default=d.get(CONF_HP_PRICE, DEFAULT_HP_PRICE)): vol.All(
            vol.Coerce(float), vol.Range(min=0)
        ),
    }


def _tariff_tempo_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Tempo detail — shown only when tariff type is tempo."""
    return {
        vol.Optional(CONF_TEMPO_COLOR_ENTITY, default=d.get(CONF_TEMPO_COLOR_ENTITY, "")): _entity(
            "sensor"
        ),
        vol.Optional(
            CONF_TEMPO_COLOR_TOMORROW_ENTITY, default=d.get(CONF_TEMPO_COLOR_TOMORROW_ENTITY, "")
        ): _entity("sensor"),
    }


def _tariff_spot_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Spot detail — shown only when tariff type is spot."""
    return {
        vol.Optional(CONF_SPOT_PRICE_ENTITY, default=d.get(CONF_SPOT_PRICE_ENTITY, "")): _entity(
            "sensor"
        ),
        vol.Optional(
            CONF_SPOT_MARKUP, default=d.get(CONF_SPOT_MARKUP, DEFAULT_SPOT_MARKUP)
        ): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }


def _tariff_fields(d: dict[str, Any]) -> dict[Any, Any]:
    """Full single-form tariff schema (initial setup): base + all type details."""
    return {
        **_tariff_base_fields(d),
        **_tariff_hchp_fields(d),
        **_tariff_tempo_fields(d),
        **_tariff_spot_fields(d),
    }


def _main_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Full single-form schema (initial setup); options are split into sections."""
    d = defaults or {}
    return vol.Schema(
        {
            **_general_fields(d),
            **_forecast_fields(d),
            **_tariff_fields(d),
        }
    )


class SolarBalanceConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the user-driven setup of SolarBalance."""

    VERSION = 1

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Initial step — global parameters.

        Device declarations live in YAML (denser, versionable).
        """
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            user_input = _flatten_sections(user_input)
            # Normalise empty strings to None for optional entity selectors.
            for key in _OPTIONAL_ENTITY_KEYS:
                if user_input.get(key) == "":
                    user_input[key] = None
            user_input.setdefault(CONF_PRIORITIES, _DEFAULT_PRIORITIES)
            return self.async_create_entry(title="SolarBalance", data=user_input)

        return self.async_show_form(step_id="user", data_schema=_main_schema())

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        """Return the options flow handler for this entry."""
        return SolarBalanceOptionsFlow(config_entry)

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: Any
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Device/equipment types addable from the UI via 'Add'."""
        return {
            "battery": BatterySubentryFlowHandler,
            "mppt": MpptSubentryFlowHandler,
            "battery_mppt": BatteryMpptSubentryFlowHandler,
            "load": LoadSubentryFlowHandler,
            "meter": MeterSubentryFlowHandler,
        }


class SolarBalanceOptionsFlow(OptionsFlow):
    """Edit global parameters after setup, grouped into sections via a menu."""

    def __init__(self, config_entry: Any) -> None:
        self._entry = config_entry
        # Wizard accumulator across multi-step sections (tariff / regulation).
        self._buffer: dict[str, Any] = {}
        self._pending: list[str] = []

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options menu (sections)."""
        return self.async_show_menu(step_id="init", menu_options=["general", "forecast", "tariff"])

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Regulation main step → conditional feature sub-steps (wizard)."""
        current = dict(self._entry.options or self._entry.data)
        if user_input is not None:
            self._buffer = {**current, **_flatten_sections(user_input)}
            self._pending = self._general_substeps(self._buffer)
            return await self._run_general_substeps()
        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(_general_main_fields(current)),
        )

    def _general_substeps(self, d: dict[str, Any]) -> list[str]:
        """Feature sub-steps to walk, in order — only those whose toggle is on."""
        steps: list[str] = []
        if d.get(CONF_SOC_EQUALISER_ENABLED):
            steps.append("eq")
        if d.get(CONF_TEMPO_RED_PREP_ENABLED):
            steps.append("tempo_red")
        if d.get(CONF_EVENING_SHED_ENABLED):
            steps.append("shed")
        if d.get(CONF_WEATHER_WARNING_ENTITY):
            steps.append("weather")
        return steps

    async def _run_general_substeps(self) -> ConfigFlowResult:
        """Show the next pending feature sub-step, or save when none remain."""
        if not self._pending:
            return self._save_buffer()
        nxt = self._pending.pop(0)
        return await getattr(self, f"async_step_general_{nxt}")()

    async def async_step_general_eq(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """SoC-equaliser tuning (only reached when the equaliser is enabled)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return await self._run_general_substeps()
        return self.async_show_form(
            step_id="general_eq", data_schema=vol.Schema(_eq_internal_fields(self._buffer))
        )

    async def async_step_general_tempo_red(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tempo red-day prep detail (only reached when Tempo-red prep is on)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return await self._run_general_substeps()
        return self.async_show_form(
            step_id="general_tempo_red", data_schema=vol.Schema(_tempo_red_fields(self._buffer))
        )

    async def async_step_general_shed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Evening-shedding detail (only reached when shedding is on)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return await self._run_general_substeps()
        return self.async_show_form(
            step_id="general_shed", data_schema=vol.Schema(_shed_fields(self._buffer))
        )

    async def async_step_general_weather(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Storm-triggering phenomena (only reached when a weather entity is set)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return await self._run_general_substeps()
        return self.async_show_form(
            step_id="general_weather",
            data_schema=vol.Schema(_weather_phenomena_fields(self._buffer)),
        )

    async def async_step_forecast(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the PV-forecast section (no dependent fields)."""
        return await self._section("forecast", _forecast_fields, user_input)

    async def async_step_tariff(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Tariff step 1 (prices + type) → type-specific detail sub-step (wizard)."""
        current = dict(self._entry.options or self._entry.data)
        if user_input is not None:
            self._buffer = {**current, **user_input}
            tariff_type = user_input.get(CONF_TARIFF_TYPE)
            if tariff_type == "hc_hp":
                return await self.async_step_tariff_hchp()
            if tariff_type == "tempo":
                return await self.async_step_tariff_tempo()
            if tariff_type == "spot":
                return await self.async_step_tariff_spot()
            return self._save_buffer()
        return self.async_show_form(
            step_id="tariff", data_schema=vol.Schema(_tariff_base_fields(current))
        )

    async def async_step_tariff_hchp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """HC/HP detail (only reached when tariff type is hc_hp)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return self._save_buffer()
        return self.async_show_form(
            step_id="tariff_hchp", data_schema=vol.Schema(_tariff_hchp_fields(self._buffer))
        )

    async def async_step_tariff_tempo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tempo detail (only reached when tariff type is tempo)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return self._save_buffer()
        return self.async_show_form(
            step_id="tariff_tempo", data_schema=vol.Schema(_tariff_tempo_fields(self._buffer))
        )

    async def async_step_tariff_spot(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Spot detail (only reached when tariff type is spot)."""
        if user_input is not None:
            self._buffer.update(user_input)
            return self._save_buffer()
        return self.async_show_form(
            step_id="tariff_spot", data_schema=vol.Schema(_tariff_spot_fields(self._buffer))
        )

    def _save_buffer(self) -> ConfigFlowResult:
        """Persist the accumulated wizard buffer (normalising empty entities)."""
        merged = dict(self._buffer)
        for key in _OPTIONAL_ENTITY_KEYS:
            if merged.get(key) == "":
                merged[key] = None
        return self.async_create_entry(title="", data=merged)

    async def _section(
        self,
        step_id: str,
        fields_fn: Any,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        """Single-form section (forecast) — merge into existing options on submit."""
        current = dict(self._entry.options or self._entry.data)
        if user_input is not None:
            merged = {**current, **user_input}
            for key in _OPTIONAL_ENTITY_KEYS:
                if merged.get(key) == "":
                    merged[key] = None
            return self.async_create_entry(title="", data=merged)
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(fields_fn(current)),
        )


# ---------------------------------------------------------------------------
# Device/load configuration via the UI (config subentries)
# ---------------------------------------------------------------------------


class _OptionalNumberSelector(selector.NumberSelector):
    """Number selector that accepts an empty value instead of raising.

    Mirrors :class:`_OptionalEntitySelector`: an empty optional number field
    ("expected float for ...") must not block saving the form. Empty becomes
    "no value"; the input assemblers drop it so the builder applies the field's
    default, and a missing *required* number still fails the builder cleanly.
    """

    def __call__(self, data: Any) -> Any:
        if data in (None, ""):
            return ""
        return super().__call__(data)


def _num(min_v=None, max_v=None, step=None, unit=None):
    cfg = selector.NumberSelectorConfig(mode=selector.NumberSelectorMode.BOX)
    if min_v is not None:
        cfg["min"] = min_v
    if max_v is not None:
        cfg["max"] = max_v
    if step is not None:
        cfg["step"] = step
    if unit is not None:
        cfg["unit_of_measurement"] = unit
    return _OptionalNumberSelector(cfg)


class _OptionalEntitySelector(selector.EntitySelector):
    """Entity selector that accepts an empty value instead of raising.

    A bare ``EntitySelector`` rejects ``""``/``None`` ("Entity is neither a
    valid entity ID nor a valid UUID"), which blocks saving a form that simply
    leaves an *optional* entity blank. This treats empty as "no value" so the
    form validates; required fields stay enforced because the input assemblers
    drop empty values, so a missing required entity still fails the builder
    with a friendly error rather than a hard selector crash.
    """

    def __call__(self, data: Any) -> Any:
        if data in (None, "", []):
            return ""
        return super().__call__(data)


def _entity(*domains):
    return _OptionalEntitySelector(selector.EntitySelectorConfig(domain=list(domains)))


def _entity_multi(*domains):
    """Pick several entities at once (returns a list), for inverters with one sensor per string."""
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=list(domains), multiple=True)
    )


def _battery_subentry_schema(d: dict[str, Any]) -> vol.Schema:
    from .core.models import Chemistry, PowerSignConvention

    return vol.Schema(
        {
            vol.Required("name", default=d.get("name", "")): selector.TextSelector(),
            vol.Required("capacity_kwh", default=d.get("capacity_kwh")): _num(
                0.1, step=0.1, unit="kWh"
            ),
            vol.Required("max_charge_power_w", default=d.get("max_charge_power_w")): _num(
                0, step=50, unit="W"
            ),
            vol.Required("max_discharge_power_w", default=d.get("max_discharge_power_w")): _num(
                0, step=50, unit="W"
            ),
            vol.Required("soc_entity", default=d.get("soc_entity")): _entity("sensor"),
            vol.Optional(
                "extra_soc_entities", default=d.get("extra_soc_entities", [])
            ): _entity_multi("sensor"),
            vol.Optional("power_entity", default=d.get("power_entity", "")): _entity("sensor"),
            vol.Optional(
                "extra_power_entities", default=d.get("extra_power_entities", [])
            ): _entity_multi("sensor"),
            vol.Optional("charge_power_entity", default=d.get("charge_power_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional(
                "discharge_power_entity", default=d.get("discharge_power_entity", "")
            ): _entity("sensor"),
            vol.Optional("temperature_entity", default=d.get("temperature_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional("cycles_entity", default=d.get("cycles_entity", "")): _entity("sensor"),
            vol.Optional("soc_min_pct", default=d.get("soc_min_pct", 10)): _num(0, 100, 1, "%"),
            vol.Optional("soc_max_pct", default=d.get("soc_max_pct", 95)): _num(0, 100, 1, "%"),
            vol.Optional("usable_capacity_kwh", default=d.get("usable_capacity_kwh", "")): _num(
                0, step=0.1, unit="kWh"
            ),
            vol.Optional(
                "chemistry", default=d.get("chemistry", Chemistry.LIFEPO4.value)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[c.value for c in Chemistry], translation_key="chemistry"
                )
            ),
            vol.Optional(
                "power_sign_convention",
                default=d.get("power_sign_convention", PowerSignConvention.CHARGE_POSITIVE.value),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[c.value for c in PowerSignConvention],
                    translation_key="power_sign_convention",
                )
            ),
            vol.Optional(
                "controllable", default=d.get("controllable", True)
            ): selector.BooleanSelector(),
            vol.Optional(
                "active_control_enabled", default=d.get("active_control_enabled", False)
            ): selector.BooleanSelector(),
            vol.Optional(
                "charge_power_setpoint_entity",
                default=d.get("charge_power_setpoint_entity", ""),
            ): _entity("number", "input_number"),
            vol.Optional(
                "charge_limit_soc_setpoint_entity",
                default=d.get("charge_limit_soc_setpoint_entity", ""),
            ): _entity("number", "input_number"),
            vol.Optional(
                "charge_ceiling_soc_pct", default=d.get("charge_ceiling_soc_pct", "")
            ): _num(0, 100, 1, "%"),
            vol.Optional(
                "charge_priority_target_soc_pct",
                default=d.get("charge_priority_target_soc_pct", ""),
            ): _num(0, 100, 1, "%"),
            vol.Optional(
                "discharge_power_setpoint_entity",
                default=d.get("discharge_power_setpoint_entity", ""),
            ): _entity("number", "input_number"),
            vol.Optional(
                "mode_setpoint_entity", default=d.get("mode_setpoint_entity", "")
            ): _entity("select", "input_select"),
            vol.Optional("charge_mode_option", default=d.get("charge_mode_option", "charge")): str,
            vol.Optional(
                "discharge_mode_option", default=d.get("discharge_mode_option", "discharge")
            ): str,
            vol.Optional("idle_mode_option", default=d.get("idle_mode_option", "")): str,
            vol.Optional(
                "reserve_soc_setpoint_entity",
                default=d.get("reserve_soc_setpoint_entity", ""),
            ): _entity("number", "input_number"),
            vol.Optional("ac_charge_limit_w", default=d.get("ac_charge_limit_w", "")): _num(
                0, step=50, unit="W"
            ),
            vol.Optional(
                "discharge_mirror_group", default=d.get("discharge_mirror_group", "")
            ): selector.TextSelector(),
            vol.Optional(
                "fallback_charge_power_setpoint_entities",
                default=d.get("fallback_charge_power_setpoint_entities", []),
            ): _entity_multi("number", "input_number"),
            vol.Optional(
                "fallback_discharge_power_setpoint_entities",
                default=d.get("fallback_discharge_power_setpoint_entities", []),
            ): _entity_multi("number", "input_number"),
            vol.Optional(
                "fallback_mode_setpoint_entities",
                default=d.get("fallback_mode_setpoint_entities", []),
            ): _entity_multi("select", "input_select"),
        }
    )


# Keys that hold a battery-role value (the rest, like name, are device-level).
_BATTERY_ROLE_KEYS = (
    "capacity_kwh",
    "max_charge_power_w",
    "max_discharge_power_w",
    "soc_entity",
    "extra_soc_entities",
    "power_entity",
    "extra_power_entities",
    "charge_power_entity",
    "discharge_power_entity",
    "temperature_entity",
    "cycles_entity",
    "soc_min_pct",
    "soc_max_pct",
    "usable_capacity_kwh",
    "chemistry",
    "power_sign_convention",
    "controllable",
    "active_control_enabled",
    "charge_power_setpoint_entity",
    "charge_limit_soc_setpoint_entity",
    "charge_ceiling_soc_pct",
    "charge_priority_target_soc_pct",
    "discharge_power_setpoint_entity",
    "mode_setpoint_entity",
    "charge_mode_option",
    "discharge_mode_option",
    "idle_mode_option",
    "reserve_soc_setpoint_entity",
    "ac_charge_limit_w",
    "discharge_mirror_group",
    "fallback_charge_power_setpoint_entities",
    "fallback_discharge_power_setpoint_entities",
    "fallback_mode_setpoint_entities",
)


def _battery_input_to_device(user_input: dict[str, Any]) -> dict[str, Any]:
    """Assemble UI input into a device dict (shape consumed by _build_device)."""
    battery: dict[str, Any] = {}
    for key in _BATTERY_ROLE_KEYS:
        val = user_input.get(key)
        if val in (None, ""):
            continue
        battery[key] = val
    return {"name": user_input["name"], "roles": {"battery": battery}}


def _battery_flat(data: dict[str, Any]) -> dict[str, Any]:
    """Flatten a stored battery device dict back to the form's flat field shape."""
    flat = {k: v for k, v in data.items() if k != "roles"}
    flat.update(data.get("roles", {}).get("battery", {}))
    return flat


class _EquipmentSubentryFlow(ConfigSubentryFlow):
    """Shared add + reconfigure flow for an equipment subentry.

    Subclasses define how UI input maps to the stored dict (``_to_data``), how
    to validate it (``_build``), the form schema (``_schema``), and how a stored
    dict is flattened back to form defaults (``_prefill``). Both ``user`` (add)
    and ``reconfigure`` (edit) steps reuse the same validation; reconfigure
    updates the existing subentry in place instead of creating a new one.
    """

    _error_key = "invalid_device"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _build(self, data: dict[str, Any]) -> None:
        raise NotImplementedError

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        raise NotImplementedError

    def _prefill(self, data: dict[str, Any]) -> dict[str, Any]:
        return dict(data)

    def _error_key_for(self, exc: Exception) -> str:
        """Map a build/validation exception to a form error key (overridable)."""
        return self._error_key

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._show("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._show("reconfigure", user_input)

    async def _show(self, step_id: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"reason": ""}
        defaults: dict[str, Any] = user_input or {}
        if user_input is not None:
            try:
                data = self._to_data(user_input)
                self._build(data)
            except (vol.Invalid, ValueError, KeyError) as exc:
                _LOGGER.warning("Invalid %s subentry: %s", self._subentry_type, exc)
                errors["base"] = self._error_key_for(exc)
                placeholders["reason"] = str(exc)
            else:
                title = str(user_input["name"])
                if step_id == "reconfigure":
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._get_reconfigure_subentry(),
                        title=title,
                        data=data,
                    )
                return self.async_create_entry(title=title, data=data)
        elif step_id == "reconfigure":
            defaults = self._prefill(self._get_reconfigure_subentry().data)
        return self.async_show_form(
            step_id=step_id,
            data_schema=self._schema(defaults),
            errors=errors,
            description_placeholders=placeholders,
        )


@dataclass(frozen=True)
class _DevicePreset:
    """A known device model: static field defaults + entity auto-detection.

    ``*_entities`` map a role field to ``(domain, suffix)``; the suffix is appended
    to a discovered device prefix (e.g. ``ef_xxxxxx``) to build the entity_id. The
    ``prefix_probe`` (domain, suffix) is an entity unique to the model, used to find
    that prefix among the existing HA entities.
    """

    name: str
    applies_to: tuple[str, ...]  # which _preset_kind(s) it appears for
    battery: dict[str, Any]
    mppt: dict[str, Any]
    battery_entities: dict[str, tuple[str, str]]
    mppt_entities: dict[str, tuple[str, str]]
    prefix_probe: tuple[str, str]


# Device presets offered as a dropdown when adding battery / mppt / battery+mppt.
# "generic" (blank form) is implicit and always offered first. Each preset only
# appears for the equipment kinds listed in ``applies_to``.
_PRESETS: dict[str, _DevicePreset] = {
    "stream": _DevicePreset(
        name="EcoFlow STREAM",
        applies_to=("battery", "battery_mppt"),
        battery={
            "capacity_kwh": 1.92,
            "max_charge_power_w": 2300,
            "max_discharge_power_w": 2300,
            "soc_min_pct": 10,
            "soc_max_pct": 95,
            "power_sign_convention": "charge_positive",
            "controllable": True,
            "active_control_enabled": True,
            "charge_mode_option": "scheduled",
            "discharge_mode_option": "self_powered",
        },
        mppt={"peak_power_w": 2000, "active_control_enabled": False},
        battery_entities={
            "soc_entity": ("sensor", "battery_level"),
            "power_entity": ("sensor", "battery_power"),
            "temperature_entity": ("sensor", "cell_temperature"),
            "charge_power_setpoint_entity": ("number", "charging_power_limit"),
            "discharge_power_setpoint_entity": ("number", "base_load_power"),
            "mode_setpoint_entity": ("select", "energy_strategy"),
            "reserve_soc_setpoint_entity": ("number", "backup_reserve"),
        },
        mppt_entities={"power_entity": ("sensor", "pv_power_total")},
        prefix_probe=("select", "energy_strategy"),
    ),
    # EcoFlow River 2 (base/Max/Pro) — a CHARGE-ONLY station: charges from grid/solar,
    # never injects. max_discharge_power_w=0 makes it a pure surplus sink. Its AC-charge
    # slider floors at 100 W (can't be 0), so charging is gated via a SoC-limit entity: on
    # the River 2 the lever that actually starts/stops grid charging is the **backup-reserve
    # level** (with Energy Backup/EPS enabled) — the gate raises it to charge, lowers it to
    # the current SoC to stop. Adjust capacity/max_charge for Max (0.512/660) / Pro
    # (0.768/940). Do NOT declare its solar; leave reserve_soc_setpoint_entity unset.
    "river2": _DevicePreset(
        name="EcoFlow River 2",
        applies_to=("battery",),
        battery={
            "capacity_kwh": 0.256,
            "max_charge_power_w": 360,
            "max_discharge_power_w": 0,
            "soc_min_pct": 5,
            "soc_max_pct": 100,
            "power_sign_convention": "charge_positive",
            "controllable": True,
            "active_control_enabled": True,
            "charge_ceiling_soc_pct": 100,
            "charge_priority_target_soc_pct": 90,
        },
        mppt={},
        battery_entities={
            "soc_entity": ("sensor", "battery_level"),
            "power_entity": ("sensor", "ac_input_power"),
            "charge_power_setpoint_entity": ("number", "ac_charging_speed"),
            "charge_limit_soc_setpoint_entity": ("number", "backup_reserve"),
        },
        mppt_entities={},
        prefix_probe=("number", "ac_charging_speed"),
    ),
    # The STREAM's micro-inverter is a separate BLE device (prefix ef_bk…). Added
    # as an inverter only; carries the curtailment knob (maximum_output_power).
    "stream_inverter": _DevicePreset(
        name="EcoFlow STREAM inverter",
        applies_to=("mppt",),
        battery={},
        mppt={"peak_power_w": 800, "active_control_enabled": True},
        battery_entities={},
        mppt_entities={
            "power_entity": ("sensor", "grid_power"),
            "power_limit_setpoint_entity": ("number", "maximum_output_power"),
        },
        prefix_probe=("number", "maximum_output_power"),
    ),
}


class _DeviceSubentryFlow(_EquipmentSubentryFlow):
    """Equipment flow whose stored dict is a device (battery / mppt / both).

    Adds a first **preset** step: the user picks a device model (e.g. EcoFlow
    STREAM) or *generic*; the form then opens pre-filled with the preset's defaults
    and any matching HA entities auto-detected. Reconfigure skips the preset step.
    """

    _error_key = "invalid_device"
    _preset_kind = ""  # "battery" | "mppt" | "battery_mppt" — set by subclasses

    def _build(self, data: dict[str, Any]) -> None:
        from .yaml_loader import build_device_from_dict

        build_device_from_dict(data)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        # Step 1 — pick a device model (or "generic" for a blank form).
        if user_input is None:
            applicable = [k for k, p in _PRESETS.items() if self._preset_kind in p.applies_to]
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Required("preset", default="generic"): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=["generic", *applicable],
                                translation_key="device_preset",
                            )
                        )
                    }
                ),
            )
        # Step 2 — model chosen: show the form pre-filled (defaults + auto-detected).
        if "name" not in user_input:
            defaults = self._preset_defaults(user_input.get("preset", "generic"))
            return self.async_show_form(step_id="user", data_schema=self._schema(defaults))
        # Step 3 — form submitted: validate and create (shared logic).
        return await self._show("user", user_input)

    def _preset_defaults(self, preset_key: str) -> dict[str, Any]:
        """Build the form defaults for a preset, auto-detecting matching entities."""
        preset = _PRESETS.get(preset_key)
        if preset is None:  # "generic" → blank form (current behaviour)
            return {}
        prefix = self._discover_prefix(preset.prefix_probe)
        battery = dict(preset.battery)
        mppt = dict(preset.mppt)
        name = preset.name
        if prefix is not None:
            battery.update(self._detect_entities(prefix, preset.battery_entities))
            mppt.update(self._detect_entities(prefix, preset.mppt_entities))
            name = f"{preset.name} {prefix.split('_')[-1]}"
        if self._preset_kind == "battery":
            return {"name": name, **battery}
        if self._preset_kind == "mppt":
            return {"name": name, **mppt}
        return {"name": name, **battery, "roles": {"mppt": mppt}}

    def _discover_prefix(self, probe: tuple[str, str]) -> str | None:
        """Find a device prefix (e.g. ``ef_xxxxxx``) from a model-unique entity."""
        domain, suffix = probe
        needle = f"_{suffix}"
        for entity_id in self.hass.states.async_entity_ids(domain):
            object_id = entity_id.split(".", 1)[1]
            if object_id.endswith(needle):
                return object_id[: -len(needle)]
        return None

    def _detect_entities(self, prefix: str, mapping: dict[str, tuple[str, str]]) -> dict[str, str]:
        """Resolve role→entity for entities that actually exist under ``prefix``."""
        found: dict[str, str] = {}
        for field_name, (domain, suffix) in mapping.items():
            entity_id = f"{domain}.{prefix}_{suffix}"
            if self.hass.states.get(entity_id) is not None:
                found[field_name] = entity_id
        return found


def _battery_error_key(exc: Exception, default: str) -> str:
    """Map a battery build error to a specific form error key for clearer UX."""
    msg = str(exc)
    if "either power_entity or both" in msg:
        return "battery_no_power"
    if "active_control_enabled requires at least one" in msg:
        return "battery_active_no_setpoint"
    if "active_control_enabled requires controllable" in msg:
        return "battery_active_needs_controllable"
    return default


class BatterySubentryFlowHandler(_DeviceSubentryFlow):
    """Add or reconfigure a battery device from the UI."""

    _preset_kind = "battery"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        return _battery_input_to_device(user_input)

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return _battery_subentry_schema(defaults)

    def _prefill(self, data: dict[str, Any]) -> dict[str, Any]:
        return _battery_flat(data)

    def _error_key_for(self, exc: Exception) -> str:
        return _battery_error_key(exc, self._error_key)


def _parse_steps(text: str) -> list[dict[str, int]]:
    """Parse a 'level:power, level:power' string into stepped-load steps."""
    steps: list[dict[str, int]] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        level_s, sep, power_s = part.partition(":")
        if not sep:
            raise ValueError(f"step {part!r} must be 'level:power_w'")
        steps.append({"level": int(level_s.strip()), "power_w": int(power_s.strip())})
    return steps


_LOAD_FLAT_KEYS = (
    "name",
    "control_type",
    "priority",
    "interruptible",
    "switch_entity",
    "actual_power_entity",
    "nominal_power_w",
    "level_entity",
    "power_set_entity",
    "min_power_w",
    "max_power_w",
    "fast_charge",
    "min_charge_w",
    "assist_floor_soc_pct",
    "pause_when_inefficient",
    "min_on_duration_s",
    "min_off_duration_s",
)


def _load_subentry_schema(d: dict[str, Any]) -> vol.Schema:
    from .core.models import LoadControlType

    steps_default = (
        ", ".join(f"{s['level']}:{s['power_w']}" for s in d.get("steps", []))
        if d.get("steps")
        else d.get("steps_text", "")
    )
    dl = d.get("deadline_constraint") or {}
    tw = d.get("time_window") or {}
    return vol.Schema(
        {
            vol.Required("name", default=d.get("name", "")): selector.TextSelector(),
            vol.Required(
                "control_type", default=d.get("control_type", LoadControlType.ON_OFF.value)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[c.value for c in LoadControlType], translation_key="load_control_type"
                )
            ),
            vol.Optional("priority", default=d.get("priority", 5)): _num(1, 99, 1),
            vol.Optional(
                "interruptible", default=d.get("interruptible", True)
            ): selector.BooleanSelector(),
            vol.Optional("switch_entity", default=d.get("switch_entity", "")): _entity(
                "switch", "input_boolean"
            ),
            vol.Optional("actual_power_entity", default=d.get("actual_power_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional("nominal_power_w", default=d.get("nominal_power_w", "")): _num(
                0, step=50, unit="W"
            ),
            vol.Optional("level_entity", default=d.get("level_entity", "")): _entity(
                "number", "input_number", "select", "input_select"
            ),
            vol.Optional("steps", default=steps_default): selector.TextSelector(),
            vol.Optional("power_set_entity", default=d.get("power_set_entity", "")): _entity(
                "number", "input_number"
            ),
            vol.Optional("min_power_w", default=d.get("min_power_w", "")): _num(
                0, step=50, unit="W"
            ),
            vol.Optional("max_power_w", default=d.get("max_power_w", "")): _num(
                0, step=50, unit="W"
            ),
            vol.Optional("min_on_duration_s", default=d.get("min_on_duration_s", 0)): _num(
                0, step=30, unit="s"
            ),
            vol.Optional("min_off_duration_s", default=d.get("min_off_duration_s", 0)): _num(
                0, step=30, unit="s"
            ),
            vol.Optional(
                "fast_charge", default=d.get("fast_charge", False)
            ): selector.BooleanSelector(),
            vol.Optional("min_charge_w", default=d.get("min_charge_w", "")): _num(
                0, step=50, unit="W"
            ),
            vol.Optional("assist_floor_soc_pct", default=d.get("assist_floor_soc_pct", "")): _num(
                0, 100, 1, "%"
            ),
            vol.Optional(
                "pause_when_inefficient", default=d.get("pause_when_inefficient", True)
            ): selector.BooleanSelector(),
            vol.Optional("deadline_kwh", default=dl.get("kwh_required", "")): _num(
                0, step=0.5, unit="kWh"
            ),
            vol.Optional(
                "deadline_before", default=dl.get("before_time", "")
            ): selector.TextSelector(),
            vol.Optional("window_start", default=tw.get("start", "")): selector.TextSelector(),
            vol.Optional("window_end", default=tw.get("end", "")): selector.TextSelector(),
        }
    )


def _load_input_to_dict(user_input: dict[str, Any]) -> dict[str, Any]:
    """Assemble UI input into a load dict (shape consumed by _build_load)."""
    load: dict[str, Any] = {}
    for key in _LOAD_FLAT_KEYS:
        val = user_input.get(key)
        if val in (None, ""):
            continue
        load[key] = val
    steps_text = (user_input.get("steps") or "").strip()
    if steps_text:
        load["steps"] = _parse_steps(steps_text)
    req = user_input.get("deadline_kwh")
    before = (user_input.get("deadline_before") or "").strip()
    if req not in (None, "") and before:
        load["deadline_constraint"] = {"kwh_required": req, "before_time": before}
    w_start = (user_input.get("window_start") or "").strip()
    w_end = (user_input.get("window_end") or "").strip()
    if w_start and w_end:
        load["time_window"] = {"start": w_start, "end": w_end}
    return load


class LoadSubentryFlowHandler(_EquipmentSubentryFlow):
    """Add or reconfigure a controllable load from the UI."""

    _error_key = "invalid_load"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        return _load_input_to_dict(user_input)

    def _build(self, data: dict[str, Any]) -> None:
        from .yaml_loader import build_load_from_dict

        build_load_from_dict(data)

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return _load_subentry_schema(defaults)


def _mppt_subentry_schema(d: dict[str, Any]) -> vol.Schema:
    roles = d.get("roles", {})
    m = roles.get("mppt", d)  # accept flat or device-shaped defaults
    return vol.Schema(
        {
            vol.Required("name", default=d.get("name", "")): selector.TextSelector(),
            vol.Required("peak_power_w", default=m.get("peak_power_w")): _num(0, step=50, unit="W"),
            vol.Required("power_entities", default=_combine_power_entities(m)): _entity_multi(
                "sensor"
            ),
            vol.Optional(
                "fallback_power_entities", default=m.get("fallback_power_entities", [])
            ): _entity_multi("sensor"),
            vol.Optional("daily_energy_entity", default=m.get("daily_energy_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional("temperature_entity", default=m.get("temperature_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional(
                "active_control_enabled", default=m.get("active_control_enabled", False)
            ): selector.BooleanSelector(),
            vol.Optional(
                "power_limit_setpoint_entity", default=m.get("power_limit_setpoint_entity", "")
            ): _entity("number", "input_number"),
            vol.Optional(
                "fallback_power_limit_setpoint_entities",
                default=m.get("fallback_power_limit_setpoint_entities", []),
            ): _entity_multi("number", "input_number"),
        }
    )


_MPPT_ROLE_KEYS = (
    "peak_power_w",
    "fallback_power_entities",
    "daily_energy_entity",
    "temperature_entity",
    "active_control_enabled",
    "power_limit_setpoint_entity",
    "fallback_power_limit_setpoint_entities",
)


def _combine_power_entities(m: dict[str, Any]) -> list[str]:
    """Role dict -> the single multi-entity form field (primary then any extras).

    Inverse of :func:`_split_power_entities`; used as the form default on reconfigure.
    """
    return [e for e in (m.get("power_entity"), *m.get("extra_power_entities", [])) if e]


def _split_power_entities(entities: Any) -> dict[str, Any]:
    """Map the single 'production sensors' multi field to the role keys.

    The first entity becomes ``power_entity`` and the rest ``extra_power_entities``.
    Inverters with several per-string sensors and no aggregate just list them all; the
    first is stored as the canonical entity, the rest summed with it by the reader.
    """
    cleaned = [e for e in (entities or []) if e]
    if not cleaned:
        return {}
    out: dict[str, Any] = {"power_entity": cleaned[0]}
    if cleaned[1:]:
        out["extra_power_entities"] = cleaned[1:]
    return out


def _mppt_input_to_device(user_input: dict[str, Any]) -> dict[str, Any]:
    mppt: dict[str, Any] = {}
    for key in _MPPT_ROLE_KEYS:
        val = user_input.get(key)
        if val in (None, "", []):
            continue
        mppt[key] = val
    mppt.update(_split_power_entities(user_input.get("power_entities")))
    return {"name": user_input["name"], "roles": {"mppt": mppt}}


class MpptSubentryFlowHandler(_DeviceSubentryFlow):
    """Add or reconfigure a PV inverter / MPPT from the UI."""

    _preset_kind = "mppt"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        return _mppt_input_to_device(user_input)

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return _mppt_subentry_schema(defaults)


def _meter_subentry_schema(d: dict[str, Any]) -> vol.Schema:
    from .core.models import MeterKind

    return vol.Schema(
        {
            vol.Required("name", default=d.get("name", "")): selector.TextSelector(),
            vol.Required(
                "kind", default=d.get("kind", MeterKind.PDL.value)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[k.value for k in MeterKind], translation_key="meter_kind"
                )
            ),
            vol.Required("power_entity", default=d.get("power_entity")): _entity("sensor"),
            vol.Optional(
                "invert_sign", default=d.get("invert_sign", False)
            ): selector.BooleanSelector(),
            vol.Optional("phases", default=str(d.get("phases", 1))): selector.SelectSelector(
                selector.SelectSelectorConfig(options=["1", "3"])
            ),
            vol.Optional(
                "per_phase_zi", default=d.get("per_phase_zi", False)
            ): selector.BooleanSelector(),
            vol.Optional("power_l1_entity", default=d.get("power_l1_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional("power_l2_entity", default=d.get("power_l2_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional("power_l3_entity", default=d.get("power_l3_entity", "")): _entity(
                "sensor"
            ),
            vol.Optional(
                "daily_import_energy_entity", default=d.get("daily_import_energy_entity", "")
            ): _entity("sensor"),
            vol.Optional(
                "daily_export_energy_entity", default=d.get("daily_export_energy_entity", "")
            ): _entity("sensor"),
        }
    )


_METER_KEYS = (
    "name",
    "kind",
    "power_entity",
    "invert_sign",
    "per_phase_zi",
    "power_l1_entity",
    "power_l2_entity",
    "power_l3_entity",
    "daily_import_energy_entity",
    "daily_export_energy_entity",
)


def _meter_input_to_dict(user_input: dict[str, Any]) -> dict[str, Any]:
    meter: dict[str, Any] = {}
    for key in _METER_KEYS:
        val = user_input.get(key)
        if val in (None, ""):
            continue
        meter[key] = val
    # phases is a string from the select; coerce to int for the schema.
    if user_input.get("phases") not in (None, ""):
        meter["phases"] = int(user_input["phases"])
    return meter


class MeterSubentryFlowHandler(_EquipmentSubentryFlow):
    """Add or reconfigure a power meter (PDL/PV/consumption) from the UI."""

    _error_key = "invalid_meter"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        return _meter_input_to_dict(user_input)

    def _build(self, data: dict[str, Any]) -> None:
        from .yaml_loader import build_meter_from_dict

        build_meter_from_dict(data)

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return _meter_subentry_schema(defaults)

    def _prefill(self, data: dict[str, Any]) -> dict[str, Any]:
        # ``phases`` is stored as int but the select options are strings.
        prefill = dict(data)
        if "phases" in prefill:
            prefill["phases"] = str(prefill["phases"])
        return prefill


def _battery_mppt_subentry_schema(d: dict[str, Any]) -> vol.Schema:
    """Battery fields + (prefixed) MPPT fields for a combined device."""
    m = d.get("roles", {}).get("mppt", {})
    fields = dict(_battery_subentry_schema(d).schema)
    fields.update(
        {
            vol.Required("mppt_peak_power_w", default=m.get("peak_power_w")): _num(
                0, step=50, unit="W"
            ),
            vol.Required("mppt_power_entities", default=_combine_power_entities(m)): _entity_multi(
                "sensor"
            ),
            vol.Optional(
                "mppt_fallback_power_entities", default=m.get("fallback_power_entities", [])
            ): _entity_multi("sensor"),
            vol.Optional(
                "mppt_daily_energy_entity", default=m.get("daily_energy_entity", "")
            ): _entity("sensor"),
            vol.Optional(
                "mppt_temperature_entity", default=m.get("temperature_entity", "")
            ): _entity("sensor"),
            vol.Optional(
                "mppt_active_control_enabled", default=m.get("active_control_enabled", False)
            ): selector.BooleanSelector(),
            vol.Optional(
                "mppt_power_limit_setpoint_entity",
                default=m.get("power_limit_setpoint_entity", ""),
            ): _entity("number", "input_number"),
            vol.Optional(
                "mppt_fallback_power_limit_setpoint_entities",
                default=m.get("fallback_power_limit_setpoint_entities", []),
            ): _entity_multi("number", "input_number"),
        }
    )
    return vol.Schema(fields)


_MPPT_PREFIXED = {
    "mppt_peak_power_w": "peak_power_w",
    "mppt_fallback_power_entities": "fallback_power_entities",
    "mppt_daily_energy_entity": "daily_energy_entity",
    "mppt_temperature_entity": "temperature_entity",
    "mppt_active_control_enabled": "active_control_enabled",
    "mppt_power_limit_setpoint_entity": "power_limit_setpoint_entity",
    "mppt_fallback_power_limit_setpoint_entities": "fallback_power_limit_setpoint_entities",
}


def _battery_mppt_input_to_device(user_input: dict[str, Any]) -> dict[str, Any]:
    device = _battery_input_to_device(user_input)
    mppt: dict[str, Any] = {}
    for src, dst in _MPPT_PREFIXED.items():
        val = user_input.get(src)
        if val in (None, "", []):
            continue
        mppt[dst] = val
    mppt.update(_split_power_entities(user_input.get("mppt_power_entities")))
    device["roles"]["mppt"] = mppt
    return device


class BatteryMpptSubentryFlowHandler(_DeviceSubentryFlow):
    """Add or reconfigure a device that is both a battery and a PV inverter."""

    _preset_kind = "battery_mppt"

    def _to_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        return _battery_mppt_input_to_device(user_input)

    def _schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return _battery_mppt_subentry_schema(defaults)

    def _prefill(self, data: dict[str, Any]) -> dict[str, Any]:
        # Flatten the battery role to top-level fields, keep roles.mppt for the
        # prefixed MPPT fields the schema reads from ``roles.mppt``.
        prefill = _battery_flat(data)
        prefill["roles"] = {"mppt": data.get("roles", {}).get("mppt", {})}
        return prefill

    def _error_key_for(self, exc: Exception) -> str:
        return _battery_error_key(exc, self._error_key)
