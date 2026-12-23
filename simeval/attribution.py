"""Attribute failures to parameters.

Two complementary views:

* ``stratified``: on the screening sample, compare the non-PASS rate of runs whose
  parameter value is in the lower half of its range vs the upper half.
* ``one_at_a_time``: around the nominal scenario, move one parameter to its low / high
  end and compare against nominal *on the same seed* (paired). Pairing removes the
  seed-to-seed noise that would otherwise swamp small effects.
"""
from __future__ import annotations

from statistics import mean
from math import isfinite
from numbers import Integral, Real

from .criteria import PASS, FAIL, INVALID
from .scenario import PARAMS


def validate_seeds(seeds, *, name="seeds", allow_empty=False) -> tuple[int, ...]:
    """An independent-seed cohort cannot contain repeated cached runs."""
    if not isinstance(seeds, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple of distinct integer seeds")
    if (not seeds and not allow_empty) or any(isinstance(s, bool) or not isinstance(s, Integral) or s < 0 for s in seeds):
        raise ValueError(f"{name} must contain nonnegative integer seeds and cannot be empty")
    if len(set(seeds)) != len(seeds):
        raise ValueError(f"{name} must contain distinct seeds")
    return tuple(int(s) for s in seeds)


def _validate_seed_map(records, name):
    if not isinstance(records, dict):
        raise ValueError(f"{name} must map seeds to run records")
    validate_seeds(list(records), name=name)
    for seed, record in records.items():
        try:
            actual = record["scenario"]["seed"]
            margin = record["eval"]["margin"]
            verdict = record["eval"]["verdict"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"incomplete run record in {name}") from exc
        if isinstance(actual, bool) or not isinstance(actual, Integral) or actual != seed:
            raise ValueError(f"{name} map key does not match record seed")
        if isinstance(margin, bool) or not isinstance(margin, Real) or not isfinite(margin):
            raise ValueError(f"{name} margin must be finite")
        if verdict not in (PASS, FAIL, INVALID):
            raise ValueError(f"{name} has an unknown verdict")


def majority_fail(verdicts: list[str]) -> bool:
    """A probe point fails if strictly more than half of its seeds are not PASS."""
    if not verdicts or any(v not in (PASS, FAIL, INVALID) for v in verdicts):
        raise ValueError("majority requires nonempty valid verdicts")
    bad = sum(v != PASS for v in verdicts)
    return 2 * bad > len(verdicts)


def stratified(rows: list[dict]) -> list[dict]:
    """rows: run records with 'scenario' and 'eval'. Returns one row per (controller, param)."""
    out = []
    controllers = sorted({r["scenario"]["controller"] for r in rows})
    for c in controllers:
        sub = [r for r in rows if r["scenario"]["controller"] == c]
        for name, p in PARAMS.items():
            mid = (p.lo + p.hi) / 2.0
            lo = [r for r in sub if r["scenario"][name] < mid]
            hi = [r for r in sub if r["scenario"][name] >= mid]

            def rate(rs: list[dict]) -> float | None:
                return None if not rs else round(sum(r["eval"]["verdict"] != PASS for r in rs) / len(rs), 3)

            out.append({
                "controller": c, "param": name, "split_at": mid,
                "n_low": len(lo), "fail_rate_low": rate(lo),
                "n_high": len(hi), "fail_rate_high": rate(hi),
                "run_ids": sorted(r["id"] for r in lo + hi),
            })
    return out


def paired_deltas(nominal: dict[int, dict], moved: dict[int, dict]) -> list[tuple[int, float]]:
    """nominal/moved: seed -> run record. Returns (seed, margin_moved - margin_nominal)."""
    _validate_seed_map(nominal, "nominal seeds")
    _validate_seed_map(moved, "moved seeds")
    if set(nominal) != set(moved):
        raise ValueError("paired comparisons require identical seed cohorts")
    seeds = sorted(nominal)
    deltas = [(s, moved[s]["eval"]["margin"] - nominal[s]["eval"]["margin"]) for s in seeds]
    if any(not isfinite(delta) for _, delta in deltas):
        raise ValueError("paired margin difference overflow")
    return deltas


def one_at_a_time(nominal: dict[int, dict], moved: dict[str, dict[str, dict[int, dict]]]) -> list[dict]:
    """moved[param][level] = seed -> record, level in {'lo','hi'}. One row per param."""
    rows = []
    _validate_seed_map(nominal, "nominal seeds")
    nominal_scenario = {k: v for k, v in next(iter(nominal.values()))["scenario"].items() if k != "seed"}
    if any({k: v for k, v in r["scenario"].items() if k != "seed"} != nominal_scenario for r in nominal.values()):
        raise ValueError("nominal cohort must vary only in seed")
    nom_fail = majority_fail([r["eval"]["verdict"] for r in nominal.values()])
    for name in sorted(moved):
        if name not in PARAMS or set(moved[name]) - {"lo", "hi"}:
            raise ValueError("unknown one-at-a-time parameter or level")
        row = {"param": name, "nominal_fails": nom_fail, "levels": {}}
        influence = 0.0
        for level in ("lo", "hi"):
            if level not in moved[name]:
                continue
            recs = moved[name][level]
            d = paired_deltas(nominal, recs)
            values = {r["scenario"][name] for r in recs.values()}
            if len(values) != 1 or any({k: v for k, v in r["scenario"].items() if k not in ("seed", name)}
                                     != {k: v for k, v in nominal_scenario.items() if k != name} for r in recs.values()):
                raise ValueError("one-at-a-time cohort must move only its named parameter")
            deltas = [x for _, x in d]
            fails = majority_fail([r["eval"]["verdict"] for r in recs.values()])
            row["levels"][level] = {
                "value": next(iter(recs.values()))["scenario"][name],
                "mean_delta_margin": round(mean(deltas), 4),
                "min_delta_margin": round(min(deltas), 4),
                "max_delta_margin": round(max(deltas), 4),
                "majority_fails": fails,
                "verdicts": [recs[s]["eval"]["verdict"] for s in sorted(recs)],
                "run_ids": [recs[s]["id"] for s in sorted(recs)],
            }
            influence = max(influence, abs(mean(deltas)))
        row["influence"] = round(influence, 4)
        # A flip means the majority verdict at that end differs from nominal: a boundary
        # must lie between nominal and that end (under a monotonicity assumption).
        row["flip_levels"] = [lv for lv, x in row["levels"].items() if x["majority_fails"] != nom_fail]
        rows.append(row)
    rows.sort(key=lambda r: (-r["influence"], r["param"]))
    return rows
