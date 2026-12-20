"""Configuration checks that need no Home Assistant state.

Pure module — no Home Assistant imports.
"""

from collections.abc import Mapping


def inconsistent_shared_power_sensors(
    candidates_by_device: Mapping[str, tuple[str, ...]],
) -> dict[str, list[str]]:
    """Power sensors listed by several batteries under *different* candidate lists.

    The reader splits a power reading evenly between the batteries that declare the
    **same** candidate tuple, so a system-level sensor (EcoFlow STREAM pair) counts once.
    When two batteries reference the same sensor inside different tuples, nothing is
    split and the fleet counts it twice.

    Args:
        candidates_by_device: Device name -> its battery ``power_entities`` tuple.

    Returns:
        Sensor entity id -> names of the devices that reference it inconsistently
        (empty when the configuration is consistent).
    """
    tuples_by_entity: dict[str, set[tuple[str, ...]]] = {}
    devices_by_entity: dict[str, list[str]] = {}
    for name, candidates in candidates_by_device.items():
        for entity_id in candidates:
            tuples_by_entity.setdefault(entity_id, set()).add(candidates)
            devices_by_entity.setdefault(entity_id, []).append(name)
    return {
        entity_id: devices_by_entity[entity_id]
        for entity_id, tuples in tuples_by_entity.items()
        if len(tuples) > 1
    }
