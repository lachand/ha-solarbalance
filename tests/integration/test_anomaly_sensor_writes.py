"""The anomaly timeline sensor only writes its state when the timeline changed."""

from unittest.mock import MagicMock, patch

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from custom_components.solarbalance.sensor import SolarBalanceAnomalyTimelineSensor


def _sensor(events: list[dict[str, object]]) -> SolarBalanceAnomalyTimelineSensor:
    coordinator = MagicMock()
    coordinator.anomaly_timeline = events
    entry = MagicMock()
    entry.entry_id = "entry"
    return SolarBalanceAnomalyTimelineSensor(coordinator, entry)


def test_unchanged_timeline_does_not_rewrite_the_state() -> None:
    events: list[dict[str, object]] = [{"at": 1.0, "count": 1}]
    sensor = _sensor(events)
    with patch.object(CoordinatorEntity, "_handle_coordinator_update") as write:
        sensor._handle_coordinator_update()
        sensor._handle_coordinator_update()
    assert write.call_count == 1


def test_a_repeated_event_bumping_its_count_does_rewrite_the_state() -> None:
    events: list[dict[str, object]] = [{"at": 1.0, "count": 1}]
    sensor = _sensor(events)
    with patch.object(CoordinatorEntity, "_handle_coordinator_update") as write:
        sensor._handle_coordinator_update()
        events[0]["count"] = 2
        sensor._handle_coordinator_update()
    assert write.call_count == 2
