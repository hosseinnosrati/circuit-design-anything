"""Build an IEC 60063 value from one part or two parts in series or parallel.

A twin-T notch needs R/2 and 2C, which are often not themselves on the grid
even when R and C are. Two equal parts in parallel (or series) hit those
ratios exactly and stay on the same grid.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Sequence

from cda.engine.components import ESeries, _SERIES_MAP, snap_component_value


@dataclass(frozen=True)
class Realization:
    equivalent: float
    error_percent: float
    connection: str  # "single", "series", or "parallel"
    parts: tuple


def values_between(low: float, high: float, series: ESeries | str) -> List[float]:
    """Every standard value in ``[low, high]``."""
    if isinstance(series, str):
        series = ESeries(series.upper())
    if low <= 0 or high < low:
        raise ValueError("Need 0 < low <= high.")
    base = _SERIES_MAP[series]
    start = math.floor(math.log10(low)) - 1
    stop = math.ceil(math.log10(high)) + 1
    found: List[float] = []
    for decade in range(start, stop + 1):
        for mantissa in base:
            value = float(f"{mantissa * (10 ** decade):.6g}")
            if low * 0.999 <= value <= high * 1.001:
                found.append(value)
    # Unique while preserving order.
    seen = set()
    ordered: List[float] = []
    for value in found:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _two_part_equivalents(left: float, right: float, component_type: str) -> tuple:
    """Return (series_equivalent, parallel_equivalent) for the component type.

    Resistors and inductors add in series. Capacitors add in parallel.
    """
    if component_type.startswith("cap"):
        parallel_eq = left + right
        series_eq = (left * right) / (left + right)
    else:
        series_eq = left + right
        parallel_eq = (left * right) / (left + right)
    return series_eq, parallel_eq


def realize_value(
    target: float,
    series: ESeries | str = ESeries.E24,
    *,
    max_parts: int = 2,
    prefer: str = "exact",
    component_type: str = "resistor",
) -> Realization:
    """Nearest realization of ``target`` on ``series``.

    ``connection`` is the wiring of the parts, not "which formula adds".
    Capacitors add in parallel; resistors and inductors add in series.

    ``prefer="exact"`` picks the smallest relative error, then fewer parts.
    ``prefer="simple"`` keeps a single part when it is within 1% or within
    0.25 percentage points of the best two-part error.
    """
    if target <= 0:
        raise ValueError("target must be > 0")
    if prefer not in {"exact", "simple"}:
        raise ValueError("prefer must be 'exact' or 'simple'")
    component_type = component_type.lower()
    if isinstance(series, str):
        series = ESeries(series.upper())

    single = float(snap_component_value(target, series=series, component_type=component_type)["standard_value"])
    candidates: List[Realization] = [
        Realization(single, _error(single, target), "single", (single,))
    ]
    if max_parts >= 2:
        window = values_between(target / 8.0, target * 8.0, series)
        best_series: Realization | None = None
        best_parallel: Realization | None = None
        for i, left in enumerate(window):
            for right in window[i:]:
                series_eq, parallel_eq = _two_part_equivalents(left, right, component_type)
                series_err = abs(_error(series_eq, target))
                if _prefer_pair(series_err, (left, right), best_series):
                    best_series = Realization(series_eq, _error(series_eq, target), "series", (left, right))
                parallel_err = abs(_error(parallel_eq, target))
                if _prefer_pair(parallel_err, (left, right), best_parallel):
                    best_parallel = Realization(
                        parallel_eq, _error(parallel_eq, target), "parallel", (left, right)
                    )
        if best_series is not None:
            candidates.append(best_series)
        if best_parallel is not None:
            candidates.append(best_parallel)

    def sort_key(item: Realization) -> tuple:
        return (abs(item.error_percent), len(item.parts), 0 if item.connection != "series" else 1)

    best = min(candidates, key=sort_key)
    single_candidate = candidates[0]
    if prefer == "simple":
        single_miss = abs(single_candidate.error_percent)
        best_miss = abs(best.error_percent)
        if single_miss <= 1.0 or single_miss <= best_miss + 0.25:
            return single_candidate
    return best


def _prefer_pair(error: float, parts: tuple, incumbent: Realization | None) -> bool:
    """True when this pair should replace the incumbent.

    Equal error prefers matched parts (33 kΩ || 33 kΩ over 22 kΩ || 51 kΩ).
    """
    if incumbent is None:
        return True
    if error < abs(incumbent.error_percent) - 1e-9:
        return True
    if abs(error - abs(incumbent.error_percent)) > 1e-9:
        return False
    balance = abs(parts[0] - parts[1]) / max(parts)
    old = abs(incumbent.parts[0] - incumbent.parts[1]) / max(incumbent.parts)
    return balance < old - 1e-12


def _error(value: float, target: float) -> float:
    return (value - target) / target * 100.0


def stamp_realization(
    ref: str,
    realization: Realization,
    node_a: str,
    node_b: str,
    formatted: Sequence[str],
    *,
    letter: str,
) -> List[str]:
    """SPICE lines for a realization. ``letter`` is ``R`` or ``C`` (already in ``ref``)."""
    if realization.connection == "single":
        return [f"{ref} {node_a} {node_b} {formatted[0]}"]
    if len(formatted) != 2:
        raise ValueError("A two-part realization needs two formatted values.")
    if realization.connection == "parallel":
        return [
            f"{ref}a {node_a} {node_b} {formatted[0]}",
            f"{ref}b {node_a} {node_b} {formatted[1]}",
        ]
    midpoint = f"n_{ref.lower()}"
    return [
        f"{ref}a {node_a} {midpoint} {formatted[0]}",
        f"{ref}b {midpoint} {node_b} {formatted[1]}",
    ]
