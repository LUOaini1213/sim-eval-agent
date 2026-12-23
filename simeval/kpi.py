"""KPIs parsed from SUMO output files of one run directory.

All KPIs come from files SUMO wrote (tripinfo, statistic, E1/E2 detectors, SSM);
nothing is taken from TraCI state, so any number can be re-derived from the raw files.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from math import isfinite
from pathlib import Path

from .scenario import BLOCKER_ID, DEMAND_END, DETECTORS_XML, SIM_END

TTC_COUNT_THRESHOLD = 1.5  # s; a conflict counts if its minimum TTC is strictly below this
MERGE_LOOPS = ("loop_merge_1", "loop_merge_2")


def _root(path: Path, tag: str) -> ET.Element:
    root = ET.parse(path).getroot()
    if root.tag != tag:
        raise ValueError(f"{path}: expected <{tag}>, got <{root.tag}>")
    return root


def _number(el: ET.Element | None, key: str, *, unfinished: bool = False) -> float:
    raw = el.get(key) if el is not None else None
    try:
        value = float(raw)
    except (ValueError, TypeError):
        raise ValueError(f"{key}: missing or malformed numeric evidence {raw!r}") from None
    if not isfinite(value) or (value < 0 and not (unfinished and value == -1)):
        raise ValueError(f"{key}: expected finite nonnegative evidence, got {raw!r}")
    return value


def _count(el: ET.Element | None, key: str, default: int | None = None) -> int:
    raw = el.get(key) if el is not None else None
    if raw is None and default is not None:
        return default
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError(f"{key}: expected an integer count, got {raw!r}") from None
    if value < 0:
        raise ValueError(f"{key}: expected a nonnegative count, got {raw!r}")
    return value


def _f(x: str | None) -> float | None:
    """SUMO's explicit unavailable-value sentinels, not malformed measurements."""
    if x == "NA":
        return None
    el = ET.Element("value", {"value": x} if x is not None else {})
    value = _number(el, "value", unfinished=True)
    return None if value == -1 else value


def _p95(xs: list[float]) -> float:
    """Nearest-rank 95th percentile (no interpolation, so it is an observed value)."""
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = max(0, -(-95 * len(xs) // 100) - 1)  # ceil(0.95 n) - 1
    return xs[k]


def parse_tripinfo(path: Path, exclude: frozenset[str] = frozenset({BLOCKER_ID})) -> dict:
    n = arrived = 0
    delay = 0.0
    ramp_delays: list[float] = []
    seen = set()
    for el in _root(path, "tripinfos").iter("tripinfo"):
        vid = el.get("id")
        if not vid or vid in seen:
            raise ValueError(f"tripinfo id: missing or duplicate vehicle {vid!r}")
        seen.add(vid)
        if vid in exclude:  # the incident vehicle is not a traveller
            continue
        n += 1
        # timeLoss: loss while driving; departDelay: waiting before insertion (queue spilled
        # out of the network). Both count as delay experienced by the traveller.
        d = _number(el, "timeLoss") + _number(el, "departDelay")
        delay += d
        if el.get("id", "").startswith("ramp_"):
            ramp_delays.append(d)
        if _number(el, "arrival", unfinished=True) >= 0:
            arrived += 1
        el.clear()
    return {"vehicles": n, "recorded_vehicles": len(seen), "arrived": arrived, "total_delay_s": delay,
            "ramp_vehicles": len(ramp_delays), "ramp_p95_delay_s": _p95(ramp_delays) if ramp_delays else None}


def parse_stats(path: Path) -> dict:
    root = _root(path, "statistics")
    veh = root.find("vehicles")
    tel = root.find("teleports")
    saf = root.find("safety")
    return {
        "loaded": _count(veh, "loaded"),
        "inserted": _count(veh, "inserted"),
        "not_inserted": _count(veh, "waiting"),
        "teleports": _count(tel, "total"),
        "collisions": _count(saf, "collisions"),
        "emergency_braking": _count(saf, "emergencyBraking", 0),
        "emergency_stops": _count(saf, "emergencyStops", 0),
    }


def _merge_cells() -> set[tuple[str, float, float]]:
    """Expected dedicated E1 output, from the same declaration used by the runner."""
    cells = set()
    for detector in ET.fromstring(DETECTORS_XML).iter("inductionLoop"):
        if detector.get("id") not in MERGE_LOOPS:
            continue
        period = _number(detector, "period")
        if period <= 0:
            raise ValueError("merge detector period must be positive")
        begin = 0.0
        while begin < SIM_END:
            end = min(begin + period, SIM_END)
            cells.add((detector.get("id"), begin, end))
            begin = end
    return cells


def parse_merge_speed(path: Path, until: float = DEMAND_END, *, strict: bool = False) -> float | None:
    """Flow-weighted spot speed; strict checks this runner's complete dedicated E1 file.

    The generic parser permits mixed detector files. Production ``compute_kpis`` always
    requires each declared merge loop/interval exactly once, including the drain period.
    """
    num = den = 0.0
    expected = _merge_cells() if strict else set()
    seen = set()
    for el in _root(path, "detector").iter("interval"):
        if strict:
            cell = (el.get("id"), _number(el, "begin"), _number(el, "end"))
            if cell not in expected or cell in seen:
                raise ValueError(f"merge detector: unexpected or duplicate interval {cell}")
            seen.add(cell)
        if el.get("id") not in MERGE_LOOPS or _number(el, "begin") >= until:
            continue
        n = _count(el, "nVehContrib")
        sp = _f(el.get("speed"))
        if n > 0 and sp is None:
            raise ValueError("speed: unavailable despite positive nVehContrib")
        if n > 0 and sp is not None:
            num += n * sp
            den += n
    if strict and seen != expected:
        raise ValueError(f"merge detector: {len(expected - seen)} required intervals missing")
    return None if den == 0 else 3.6 * num / den


def parse_ramp_queue(path: Path) -> int:
    """Maximum number of vehicles present on the metered ramp approach (308 m, ~40 cars)."""
    vals = [_count(el, "maxVehicleNumber") for el in _root(path, "detector").iter("interval")]
    return max(vals) if vals else 0


def parse_ssm(path: Path, threshold: float = TTC_COUNT_THRESHOLD) -> int:
    """Number of conflicts whose minimum TTC is strictly below ``threshold``."""
    count = 0
    for conflict in _root(path, "SSMLog").iter("conflict"):
        el = conflict.find("minTTC")
        if el is None:
            raise ValueError("minTTC: missing measurement in SSM conflict")
        v = _f(el.get("value"))
        if v is not None and v < threshold:
            count += 1
    return count


def parse_collisions(path: Path) -> list[str]:
    """Lanes on which collisions happened (one entry per collision, in file order)."""
    if not Path(path).exists():
        return []
    return [el.get("lane") for el in _root(path, "collisions").iter("collision")]


def parse_incident(path: Path) -> tuple[str | None, float | None]:
    """(vehicle id, time it stood still) of the incident vehicle, from SUMO's stop output.

    The incident vehicle is the only one with a stop on incident_0 (the parked blocker or a
    stalled vehicle, depending on the method); lane-closure methods have none.
    """
    if not Path(path).exists():
        return None, None
    for el in _root(path, "stops").iter("stopinfo"):
        if el.get("id") == BLOCKER_ID or el.get("lane") == "incident_0":
            if not el.get("id"):
                raise ValueError("stopinfo id: missing incident vehicle")
            return el.get("id"), _number(el, "started")
    return None, None


def compute_kpis(run_dir: Path) -> dict:
    d = Path(run_dir)
    inc_id, inc_onset = parse_incident(d / "stops.xml")
    trip = parse_tripinfo(d / "tripinfo.xml", frozenset({BLOCKER_ID} | ({inc_id} if inc_id else set())))
    stats = parse_stats(d / "stats.xml")
    # The runner enables write-unfinished, so every inserted vehicle must have one
    # record, including the incident vehicle removed from traveller KPI denominators.
    if trip["recorded_vehicles"] != stats["inserted"]:
        raise ValueError("tripinfo record count differs from stats inserted vehicles")
    ttc = parse_ssm(d / "ssm.xml")
    n = trip["vehicles"]
    if n == 0:
        raise ValueError("tripinfo: no traveller cohort available for KPI denominators")
    speed = parse_merge_speed(d / "e1_merge.xml", strict=True)
    return {
        "vehicles": trip["vehicles"],
        "throughput_veh": trip["arrived"],
        "total_delay_veh_h": round(trip["total_delay_s"] / 3600.0, 3),
        "mean_delay_s": round(trip["total_delay_s"] / n, 2),
        "merge_speed_kmh": None if speed is None else round(speed, 2),
        "ramp_queue_max_veh": parse_ramp_queue(d / "e2_ramp.xml"),
        "ramp_p95_delay_s": (None if trip["ramp_p95_delay_s"] is None
                             else round(trip["ramp_p95_delay_s"], 2)),
        "ttc_conflicts": ttc,
        "ttc_per_1000veh": round(1000.0 * ttc / n, 3),
        "teleports": stats["teleports"],
        "collisions": stats["collisions"],
        "not_inserted": stats["not_inserted"],
        "emergency_braking": stats["emergency_braking"],
        "emergency_stops": stats["emergency_stops"],
        "collision_lanes": parse_collisions(d / "collisions.xml"),
        "incident_onset_s": inc_onset,
    }
