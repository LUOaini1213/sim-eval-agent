"""Morris elementary-effects screening (Morris 1991; mu* after Campolongo et al. 2007).

Design: ``r`` one-at-a-time trajectories on a ``levels``-level grid in the unit cube, step
Delta = levels / (2 (levels - 1)). Each trajectory moves every factor exactly once, in a
random order and direction. Every design point is run on the same SUMO seeds, and an
elementary effect is computed *within* a seed (paired), so seed-to-seed noise does not enter
an effect directly; its size is reported separately as ``sigma_seed``.

Ranges are "calibrated" by :func:`calibrated_ranges` (rule in its docstring) rather than the
full admissible ranges, where almost every run failed and effects saturated.
"""
from __future__ import annotations

import random
from math import isfinite
from numbers import Integral, Real
from statistics import mean, pstdev, stdev

from .scenario import PARAMS
from .attribution import validate_seeds

RANGE_FACTOR = 1.25


def _finite(value):
    return not isinstance(value, bool) and isinstance(value, Real) and isfinite(value)


def _validate_ranges(ranges):
    if not isinstance(ranges, dict) or not ranges:
        raise ValueError("Morris ranges must be nonempty")
    for name, bounds in ranges.items():
        if (not isinstance(bounds, dict) or not _finite(bounds.get("lo")) or not _finite(bounds.get("hi"))
                or bounds["lo"] >= bounds["hi"] or not isfinite(bounds["hi"] - bounds["lo"])):
            raise ValueError(f"Morris range {name} must be finite with lo < hi")


def calibrated_ranges(nominal: dict, boundaries: list[dict], factor: float = RANGE_FACTOR, *, oat=None) -> dict:
    """Per parameter: [lo, hi] plus the rule that produced it.

    * If the 5-seed bisection found a boundary along the parameter (any controller), let d be
      the distance from nominal to the nearest boundary midpoint; the range is
      nominal +- factor * d, clipped to the admissible range. It reaches just past the nearest
      failure boundary, so both outcomes occur without the far, saturated region.
    * Otherwise use the full admissible range. A missing explored boundary does not imply
      that OAT found no flip: the probe budget may have stopped first. Label that distinction
      from supplied OAT evidence; full-range fallback does not guarantee unsaturated effects.
    """
    if not _finite(factor) or factor <= 0:
        raise ValueError("range factor must be finite and positive")
    flipped = ({row["param"] for rows in oat.values() for row in rows if row["flip_levels"]}
               if oat is not None else None)
    out = {}
    for name, p in PARAMS.items():
        nom = nominal[name]
        if not _finite(nom) or not p.lo <= nom <= p.hi:
            raise ValueError(f"invalid nominal value for {name}")
        mids = [(b["last_pass"] + b["first_fail"]) / 2.0 for b in boundaries if b["param"] == name]
        if mids:
            d = min(abs(m - nom) for m in mids)
            lo, hi = max(p.lo, nom - factor * d), min(p.hi, nom + factor * d)
            rule = f"nominal +- {factor} x distance to nearest boundary ({round(d, 4)})"
        else:
            lo, hi = p.lo, p.hi
            rule = ("full range (no explored bisection boundary)" if flipped is None else
                    "full range (OAT verdict flip not bisected)" if name in flipped else
                    "full range (no verdict flip in one-at-a-time)")
        if p.integer:
            lo, hi = int(round(lo)), int(round(hi))
        else:
            lo, hi = round(lo, 4), round(hi, 4)
        out[name] = {"lo": lo, "hi": hi, "rule": rule}
    _validate_ranges(out)
    return out


def trajectories(names: list[str], r: int, levels: int = 4, seed: int = 0) -> list[list[dict]]:
    """r trajectories of len(names)+1 unit-cube points; each step moves one factor by +-Delta."""
    if not names or any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
        raise ValueError("Morris factors must be nonempty and distinct")
    if isinstance(r, bool) or not isinstance(r, Integral) or r < 0:
        raise ValueError("Morris trajectory count must be a nonnegative integer")
    if isinstance(levels, bool) or not isinstance(levels, Integral) or levels < 2 or levels % 2:
        raise ValueError("Morris levels must be an even integer >= 2")
    validate_seeds([seed], name="Morris design seed")
    rng = random.Random(seed)
    delta = levels / (2.0 * (levels - 1))
    grid = [i / (levels - 1) for i in range(levels)]
    out = []
    for _ in range(r):
        x = {n: rng.choice(grid) for n in names}
        order = list(names)
        rng.shuffle(order)
        pts = [dict(x)]
        for n in order:
            x = dict(x)
            x[n] = round(x[n] + delta, 10) if x[n] + delta <= 1.0 + 1e-9 else round(x[n] - delta, 10)
            pts.append(x)
        out.append(pts)
    return out


def scale(unit: dict, ranges: dict) -> dict:
    _validate_ranges(ranges)
    if set(unit) != set(ranges) or any(n not in PARAMS or not _finite(u) or not 0 <= u <= 1 for n, u in unit.items()):
        raise ValueError("Morris unit point must match ranges and stay inside [0,1]")
    vals = {}
    for n, u in unit.items():
        lo, hi = ranges[n]["lo"], ranges[n]["hi"]
        v = lo + u * (hi - lo)
        vals[n] = int(round(v)) if PARAMS[n].integer else round(v, 4)
    return vals


def changed_factor(a: dict, b: dict) -> str:
    if set(a) != set(b):
        raise ValueError("trajectory points have different factors")
    diff = [n for n in a if a[n] != b[n]]
    if len(diff) != 1:
        raise ValueError(f"trajectory step changes {diff}")
    return diff[0]


def elementary_effects(traj_values: list[list[dict]], ranges: dict, y: dict) -> dict[str, list[dict]]:
    """traj_values: scaled trajectories; y[(j, i, seed)] = output at trajectory j, point i.

    Returns factor -> list of {"traj", "seed", "ee"}; effects are per unit of the (calibrated)
    range, using the realised (rounded) step, and paired within a seed.
    """
    _validate_ranges(ranges)
    if not traj_values or not isinstance(y, dict) or not y:
        raise ValueError("Morris effects need trajectories and paired outputs")
    for key, value in y.items():
        if not isinstance(key, tuple) or len(key) != 3 or any(isinstance(k, bool) or not isinstance(k, Integral) or k < 0 for k in key):
            raise ValueError("Morris output keys must be (trajectory, point, seed) integers")
        if not _finite(value):
            raise ValueError("Morris output margins must be finite")
    seeds = validate_seeds(sorted({k[2] for k in y}), name="Morris output seeds")
    expected = {(j, i, s) for j, pts in enumerate(traj_values) for i in range(len(pts)) for s in seeds}
    if set(y) != expected:
        raise ValueError("Morris outputs must cover the complete identical paired seed cohort")
    for pts in traj_values:
        if len(pts) != len(ranges) + 1:
            raise ValueError("a Morris trajectory must move every factor once")
        for pt in pts:
            if set(pt) != set(ranges) or any(not _finite(value) or not ranges[n]["lo"] <= value <= ranges[n]["hi"] for n, value in pt.items()):
                raise ValueError("Morris trajectory point is outside its ranges")
        moved = [changed_factor(a, b) for a, b in zip(pts, pts[1:])]
        if set(moved) != set(ranges):
            raise ValueError("a Morris trajectory must move every factor once")
    out: dict[str, list[dict]] = {n: [] for n in ranges}
    for j, pts in enumerate(traj_values):
        for i in range(len(pts) - 1):
            f = changed_factor(pts[i], pts[i + 1])
            step = (pts[i + 1][f] - pts[i][f]) / (ranges[f]["hi"] - ranges[f]["lo"])
            for s in seeds:
                ee = (y[(j, i + 1, s)] - y[(j, i, s)]) / step
                if not isfinite(ee):
                    raise ValueError("Morris elementary effect overflow")
                out[f].append({"traj": j, "seed": s, "ee": ee})
    return out


def summarize(ees: dict[str, list[dict]]) -> dict[str, dict]:
    """mu* (mean |EE|), mu, sigma (over trajectories x seeds) and sigma_seed per factor."""
    out = {}
    for f, rows in ees.items():
        if not rows or any(not _finite(r["ee"]) for r in rows):
            raise ValueError(f"Morris factor {f} needs finite elementary effects")
        e = [r["ee"] for r in rows]
        by_traj: dict[int, list[float]] = {}
        for r in rows:
            by_traj.setdefault(r["traj"], []).append(r["ee"])
        seed_sd = [pstdev(v) for v in by_traj.values() if len(v) > 1]
        out[f] = {
            "n": len(e),
            "mu_star": round(mean(abs(x) for x in e), 4),
            "mu": round(mean(e), 4),
            "sigma": round(stdev(e), 4) if len(e) > 1 else 0.0,
            "sigma_seed": round(mean(seed_sd), 4) if seed_sd else 0.0,
        }
    return out
