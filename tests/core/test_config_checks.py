"""Tests for the static configuration checks."""

import pytest

from custom_components.solarbalance.core.config_checks import inconsistent_shared_power_sensors

_PAIR = ("sensor.a_power", "sensor.b_power")


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, {}),
        ({"A": ("sensor.a_power",), "B": ("sensor.b_power",)}, {}),
        ({"A": _PAIR, "B": _PAIR}, {}),
        # The 2026-12-20 setup: B reads A's sensor alone while A lists a longer tuple.
        (
            {"A": ("sensor.a_power",), "B": _PAIR},
            {"sensor.a_power": ["A", "B"]},
        ),
    ],
)
def test_only_a_sensor_under_different_candidate_lists_is_flagged(
    config: dict[str, tuple[str, ...]], expected: dict[str, list[str]]
) -> None:
    assert inconsistent_shared_power_sensors(config) == expected
