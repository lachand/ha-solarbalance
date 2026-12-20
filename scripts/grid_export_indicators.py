#!/usr/bin/env python3
"""Before/after indicators for zero-injection from an exported Home Assistant history.

Input: JSON ``{entity_id: [[iso_timestamp, state], ...]}`` as produced from
``GET /api/history/period/<start>?filter_entity_id=...&end_time=<end>&minimal_response``.

Usage:
    grid_export_indicators.py history.json GRID_ENTITY [SETPOINT_ENTITY ...]

Prints, per day: export episodes (< threshold), episodes longer than 5 s / 60 s, exported
energy (Wh), the longest episode and the deepest export; and for each setpoint entity the
number of direction reversals per hour. Keep the output of a run before a change and of a
run after it to compare.
"""

import json
import sys
from collections import defaultdict
from datetime import datetime
from itertools import pairwise

_EXPORT_THRESHOLD_W = -50.0
_HOLD_CAP_S = 60.0  # a sample is assumed valid for at most this long


def _series(raw: list[list[str]]) -> list[tuple[datetime, float]]:
    out: list[tuple[datetime, float]] = []
    for ts, state in raw:
        try:
            out.append((datetime.fromisoformat(ts), float(state)))
        except ValueError:
            continue
    return out


def _episodes(series: list[tuple[datetime, float]]) -> list[dict[str, float | datetime]]:
    episodes: list[dict[str, float | datetime]] = []
    current: dict[str, float | datetime] | None = None
    for i, (ts, watts) in enumerate(series):
        held_s = (series[i + 1][0] - ts).total_seconds() if i + 1 < len(series) else 0.0
        held_s = min(held_s, _HOLD_CAP_S)
        if watts < _EXPORT_THRESHOLD_W:
            if current is None:
                current = {"start": ts, "wh": 0.0, "min": watts, "dur": 0.0}
            current["dur"] = float(current["dur"]) + held_s
            current["wh"] = float(current["wh"]) - watts * held_s / 3600.0
            current["min"] = min(float(current["min"]), watts)
        elif current is not None:
            episodes.append(current)
            current = None
    if current is not None:
        episodes.append(current)
    return episodes


def _reversals_per_hour(series: list[tuple[datetime, float]]) -> float:
    deltas = [b[1] - a[1] for a, b in pairwise(series) if b[1] != a[1]]
    signs = [1 if d > 0 else -1 for d in deltas]
    reversals = sum(1 for a, b in pairwise(signs) if a != b)
    hours = (series[-1][0] - series[0][0]).total_seconds() / 3600.0 if len(series) > 1 else 0.0
    return reversals / hours if hours > 0 else 0.0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    with open(argv[1], encoding="utf-8") as handle:
        history = json.load(handle)
    grid = _series(history[argv[2]])
    by_day: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for ts, watts in grid:
        by_day[ts.date().isoformat()].append((ts, watts))
    print("day        episodes >5s >60s  Wh      longest_s  min_W")
    for day, samples in sorted(by_day.items()):
        eps = _episodes(samples)
        print(
            f"{day}  {len(eps):8d} {sum(e['dur'] > 5 for e in eps):3d} "
            f"{sum(e['dur'] > 60 for e in eps):4d}  {sum(e['wh'] for e in eps):6.1f}  "
            f"{max((e['dur'] for e in eps), default=0):9.0f}  "
            f"{min((e['min'] for e in eps), default=0):6.0f}"
        )
    for entity in argv[3:]:
        print(f"{entity}: {_reversals_per_hour(_series(history[entity])):.1f} reversals/h")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
