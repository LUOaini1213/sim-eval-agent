"""Bad evidence must not become a successful criterion or a usable margin."""
import math

import pytest

from simeval.criteria import CRITERIA, FAIL, INVALID, PASS, evaluate


GOOD = {"mean_delay_s": 20.0, "ramp_p95_delay_s": 40.0, "merge_speed_kmh": 95.0,
        "ttc_per_1000veh": 0.0, "teleports": 0, "collisions": 0}


@pytest.mark.parametrize("key", list(GOOD))
def test_required_evidence_cannot_be_omitted(key):
    kpis = dict(GOOD)
    del kpis[key]
    with pytest.raises(ValueError, match=key):
        evaluate(kpis)


@pytest.mark.parametrize("key", list(GOOD))
@pytest.mark.parametrize("bad", [True, False, -1, math.nan, math.inf, -math.inf, "0"])
def test_bad_numbers_are_rejected_before_scoring(key, bad):
    with pytest.raises(ValueError, match=key):
        evaluate({**GOOD, key: bad})


@pytest.mark.parametrize("key", ["teleports", "collisions"])
@pytest.mark.parametrize("bad", [None, 0.5])
def test_validity_requires_observed_integer_counts(key, bad):
    with pytest.raises(ValueError, match=key):
        evaluate({**GOOD, key: bad})


@pytest.mark.parametrize("criterion", CRITERIA)
def test_explicit_unavailable_performance_is_still_a_failure(criterion):
    result = evaluate({**GOOD, criterion.kpi: None})
    assert result["verdict"] == FAIL
    assert result["margins"][criterion.kpi] == -1.0


def test_physical_invalid_and_inclusive_limits_keep_existing_semantics():
    limits = {**GOOD, **{c.kpi: c.limit for c in CRITERIA}}
    assert evaluate(limits)["verdict"] == PASS
    result = evaluate({**limits, "collisions": 1})
    assert result["verdict"] == INVALID
    assert result["invalid"] == ["collisions"]
    assert result["margin"] == 0.0
