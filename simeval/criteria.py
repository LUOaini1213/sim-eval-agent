"""Explicit pass/fail criteria.

Thresholds are project-defined acceptance limits for this synthetic merge, not taken
from any standard. Each criterion yields a normalised *margin*: > 0 means slack,
< 0 means violated. The run margin is the minimum over criteria, so it is a single
continuous score the agent can compare across paired seeds.

Validity checks (teleports, collisions) are kept separate: a run that violates them
is INVALID -- the simulation itself is not trustworthy -- rather than a SUT failure.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from numbers import Real

PASS, FAIL, INVALID = "PASS", "FAIL", "INVALID"


@dataclass(frozen=True)
class Criterion:
    kpi: str
    op: str        # "<=" (upper limit) or ">=" (lower limit)
    limit: float
    why: str

    def margin(self, value: float | None) -> float:
        if value is None:
            return -1.0
        if self.op == "<=":
            return (self.limit - value) / self.limit
        if self.op == ">=":
            return (value - self.limit) / self.limit
        raise ValueError(self.op)

    def ok(self, value: float | None) -> bool:
        if value is None:
            return False
        return value <= self.limit if self.op == "<=" else value >= self.limit


CRITERIA: tuple[Criterion, ...] = (
    Criterion("mean_delay_s", "<=", 60.0, "network-wide mean delay per vehicle (timeLoss + departDelay)"),
    Criterion("ramp_p95_delay_s", "<=", 120.0, "95th-percentile delay of ramp vehicles (queue / spillback)"),
    Criterion("merge_speed_kmh", ">=", 75.0, "flow-weighted mainline spot speed in the merge area"),
    Criterion("ttc_per_1000veh", "<=", 10.0, "SSM conflicts with min TTC < 1.5 s per 1000 vehicles"),
)

VALIDITY = (("teleports", 0), ("collisions", 0))


def _validate_number(key: str, value, *, count: bool = False) -> None:
    """Reject malformed evidence; it has no physical interpretation as PASS/FAIL."""
    try:
        valid = (isinstance(value, Real) and not isinstance(value, bool)
                 and isfinite(value) and value >= 0 and (not count or value == int(value)))
    except (OverflowError, ValueError):
        valid = False
    if not valid:
        kind = "integer count" if count else "measurement"
        raise ValueError(f"{key}: expected a finite nonnegative {kind}")


def evaluate(kpis: dict) -> dict:
    for key, _ in VALIDITY:
        if key not in kpis:
            raise ValueError(f"{key}: missing validity evidence")
        _validate_number(key, kpis[key], count=True)
    for c in CRITERIA:
        if c.kpi not in kpis:
            raise ValueError(f"{c.kpi}: missing KPI evidence")
        # An explicit None means a measured cohort was unavailable (e.g. no detector
        # contributors). Preserve its existing FAIL/-1 margin, never silently invent zero.
        if kpis[c.kpi] is not None:
            _validate_number(c.kpi, kpis[c.kpi])
    invalid = [k for k, mx in VALIDITY if kpis.get(k, 0) > mx]
    per = {c.kpi: round(c.margin(kpis.get(c.kpi)), 4) for c in CRITERIA}
    failed = [c.kpi for c in CRITERIA if not c.ok(kpis.get(c.kpi))]
    if invalid:
        verdict = INVALID
    elif failed:
        verdict = FAIL
    else:
        verdict = PASS
    return {
        "verdict": verdict,
        "margin": min(per.values()),
        "margins": per,
        "failed": failed,
        "invalid": invalid,
    }
