"""Reject invalid evaluator evidence before it can enter a campaign's summaries."""
from copy import deepcopy

import pytest

from simeval.agent import Agent, AgentConfig
from simeval.criteria import PASS
from simeval.scenario import NOMINAL, PARAMS


GOOD = {"mean_delay_s": 20.0, "ramp_p95_delay_s": 40.0,
        "merge_speed_kmh": 95.0, "ttc_per_1000veh": 0.0,
        "teleports": 0, "collisions": 0}


def record(scenario):
    return {"id": scenario.id, "scenario": scenario.canonical(), "kpis": dict(GOOD)}


class BatchEvaluator:
    def __init__(self, change=lambda rows: rows):
        self.change = change
        self.runs_executed = 0

    def evaluate(self, scenarios):
        self.runs_executed += len({s.id for s in scenarios})
        return self.change([record(s) for s in scenarios])


def agent(evaluator):
    return Agent(evaluator, AgentConfig(budget=100, refine_seeds=(), morris_r=0))


def corrupt(rows, kind):
    if kind == "missing":
        return rows[:-1]
    if kind == "extra_duplicate":
        return rows + [deepcopy(rows[-1])]
    if kind == "duplicate_instead_of_requested":
        return [rows[0], deepcopy(rows[0])]
    if kind == "misordered":
        return list(reversed(rows))
    if kind == "wrong_scenario":
        rows[-1]["scenario"]["seed"] = 99
    elif kind == "wrong_id":
        rows[-1] = record(NOMINAL.with_(seed=99))
    elif kind == "missing_identity":
        rows[-1].pop("scenario")
    elif kind == "not_record":
        rows[-1] = None
    return rows


@pytest.mark.parametrize("kind", ["missing", "extra_duplicate", "duplicate_instead_of_requested",
                                 "misordered", "wrong_scenario", "wrong_id", "missing_identity", "not_record"])
def test_requested_ordered_cohort_and_identity_are_required(kind):
    evaluator = BatchEvaluator(lambda rows: corrupt(rows, kind))
    campaign = agent(evaluator)
    with pytest.raises(ValueError):
        campaign._run_batch("screen", [NOMINAL.with_(seed=1), NOMINAL.with_(seed=2)])
    assert not campaign.records and not campaign.order and not campaign.batches
    assert evaluator.runs_executed == 2  # rejected evidence does not refund actual work


def test_legal_repeated_request_returns_its_complete_ordered_cohort():
    evaluator = BatchEvaluator()
    campaign = agent(evaluator)
    requested = [NOMINAL.with_(seed=1), NOMINAL.with_(seed=2), NOMINAL.with_(seed=1)]
    rows = campaign._run_batch("screen", requested)
    assert [r["id"] for r in rows] == [s.id for s in requested]
    assert len(campaign.records) == evaluator.runs_executed == 2
    assert campaign.batches[0]["size"] == 3
    assert all(r["eval"]["verdict"] == PASS for r in rows)


def test_late_invalid_kpis_leave_campaign_state_unchanged():
    evaluator = BatchEvaluator()
    campaign = agent(evaluator)
    campaign._run_batch("oat", [NOMINAL])
    before = deepcopy((campaign.records, campaign.order, campaign.batches))

    def bad_last(rows):
        rows[-1]["kpis"]["ttc_per_1000veh"] = float("nan")
        return rows

    evaluator.change = bad_last
    with pytest.raises(ValueError, match="ttc_per_1000veh"):
        campaign._run_batch("probe", [NOMINAL.with_(seed=2), NOMINAL.with_(seed=3)])
    assert (campaign.records, campaign.order, campaign.batches) == before
    assert evaluator.runs_executed == 3


def test_returned_cached_record_still_requires_valid_evidence():
    evaluator = BatchEvaluator()
    campaign = agent(evaluator)
    campaign._run_batch("oat", [NOMINAL])
    before = deepcopy((campaign.records, campaign.order, campaign.batches))

    def bad_cached(rows):
        rows[0]["kpis"].pop("teleports")
        return rows

    evaluator.change = bad_cached
    with pytest.raises(ValueError, match="teleports"):
        campaign._run_batch("refine", [NOMINAL])
    assert (campaign.records, campaign.order, campaign.batches) == before


@pytest.mark.parametrize("key, value", [
    ("kpis", {**GOOD, "mean_delay_s": 21.0}), ("tripinfo_sha256", "0" * 64),
    ("simulation_identity", {"schema": 1, "kind": "mock"}), ("sim_options", {"amber_s": 0.0})])
def test_a_second_version_of_an_accepted_run_is_refused(key, value):
    evaluator = BatchEvaluator()
    campaign = agent(evaluator)
    campaign._run_batch("oat", [NOMINAL])
    before = deepcopy((campaign.records, campaign.order, campaign.batches))

    def changed(rows):
        rows[0][key] = value
        return rows

    evaluator.change = changed
    with pytest.raises(ValueError, match="conflicting evidence"):
        campaign._run_batch("refine", [NOMINAL])
    assert (campaign.records, campaign.order, campaign.batches) == before


def test_campaign_owns_nested_evidence_after_acceptance():
    evaluator = BatchEvaluator()
    returned = []

    def retain(rows):
        returned.extend(rows)
        return rows

    evaluator.change = retain
    campaign = agent(evaluator)
    campaign._run_batch("oat", [NOMINAL])
    returned[0]["scenario"]["seed"] = 99
    returned[0]["kpis"]["mean_delay_s"] = 999.0
    assert campaign.records[NOMINAL.id]["scenario"] == NOMINAL.canonical()
    assert campaign.records[NOMINAL.id]["kpis"] == GOOD


def test_morris_explains_unbisected_oat_flips_when_probe_limit_is_reached():
    from simeval.evaluator import FunctionEvaluator

    def many_flips(scenario):
        distance = sum(abs((getattr(scenario, name) - getattr(NOMINAL, name)) / (p.hi - p.lo))
                       for name, p in PARAMS.items())
        return {**GOOD, "mean_delay_s": 20.0 + 100.0 * distance}

    result = Agent(FunctionEvaluator(many_flips), AgentConfig(
        seeds=(1,), controllers=("fixed",), reference_controller=None,
        max_probes=3, refine_seeds=(), morris_r=1, morris_seeds=(1,),
    )).run()
    flipping = {row["param"] for row in result["oat"]["fixed"] if row["flip_levels"]}
    bisected = {boundary["param"] for boundary in result["boundaries"]}
    assert flipping == set(PARAMS) and len(bisected) == 3
    for name in flipping - bisected:
        assert result["morris"]["ranges"][name]["rule"] == "full range (OAT verdict flip not bisected)"
