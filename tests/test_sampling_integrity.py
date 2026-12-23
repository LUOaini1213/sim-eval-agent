"""Sampling must represent distinct, complete paired seeds, not repeated cached records."""
import math

import pytest

from simeval.agent import Agent, AgentConfig, morris_summary
from simeval.attribution import majority_fail, one_at_a_time, paired_deltas
from simeval.criteria import FAIL, INVALID, PASS
from simeval.evaluator import FunctionEvaluator
from simeval import morris
from simeval.scenario import NOMINAL, Scenario, routes_xml
from simeval.stats import boundary_from_rates, isotonic_decreasing, wilson


def record(seed, margin=.2, verdict=PASS, **changes):
    scenario = NOMINAL.with_(seed=seed, **changes)
    return {"id": scenario.id, "scenario": scenario.canonical(), "eval": {"margin": margin, "verdict": verdict}}


@pytest.mark.parametrize("field,value", [
    ("seeds", ()), ("seeds", (1, 1)), ("seeds", (True,)), ("seeds", (-1,)), ("seeds", (1.5,)),
    ("refine_seeds", (1,) * 20), ("morris_seeds", ()), ("morris_seeds", (1, 1)),
    ("budget", float("nan")), ("budget", float("inf")), ("budget", -1), ("budget", True), ("budget", 2.5),
    ("screen_n", -1), ("max_probes", 1.2), ("refine_points", 0), ("refine_extend", -1),
    ("refine_step_tol", 0), ("refine_step_tol", float("nan")), ("morris_r", -1),
    ("morris_levels", 1), ("morris_levels", 3), ("morris_levels", True),
    ("controllers", ()), ("controllers", ("fixed", "fixed")), ("controllers", ("typo",)),
    ("reference_controller", "typo"), ("agent_seed", True), ("tol", {}),
])
def test_invalid_config_rejected_before_evaluator(field, value):
    calls = []
    evaluator = FunctionEvaluator(lambda scenario: calls.append(scenario))
    with pytest.raises(ValueError):
        Agent(evaluator, AgentConfig(**{field: value}))
    assert not calls


def test_explicit_disabled_sampling_and_zero_budget_remain_valid():
    cfg = AgentConfig(budget=0, seeds=(0,), refine_seeds=(), morris_r=0, morris_seeds=())
    result = Agent(FunctionEvaluator(lambda s: pytest.fail("zero budget simulated")), cfg).run()
    assert result["runs_executed"] == 0
    assert "budget" in result["stop_reason"]


def test_mutated_configuration_is_revalidated_at_agent_boundary():
    cfg = AgentConfig()
    cfg.refine_seeds = (1,) * 20
    with pytest.raises(ValueError):
        Agent(FunctionEvaluator(lambda s: {}), cfg)


def test_pairing_requires_identical_nonempty_cohorts():
    nominal = {1: record(1), 2: record(2)}
    moved = {1: record(1, -.2, FAIL), 3: record(3, -.8, FAIL)}
    with pytest.raises(ValueError, match="seed|cohort"):
        paired_deltas(nominal, moved)
    with pytest.raises(ValueError):
        paired_deltas({}, {})


@pytest.mark.parametrize("nominal,moved", [
    ({1: record(1)}, {1: record(99)}),
    ({True: record(1)}, {1: record(1)}),
    ({1: record(1, float("nan"))}, {1: record(1)}),
    ({1: record(1)}, {1: record(1, float("inf"))}),
])
def test_pairing_validates_map_seed_and_finite_margin(nominal, moved):
    with pytest.raises(ValueError):
        paired_deltas(nominal, moved)


def test_pairing_preserves_invalid_as_nonpass_without_fabricating_negative_margin():
    assert majority_fail([INVALID, FAIL, PASS])
    assert not majority_fail([PASS, FAIL])
    assert paired_deltas({1: record(1, .1)}, {1: record(1, .2, INVALID)}) == [(1, pytest.approx(.1))]


@pytest.mark.parametrize("verdicts", [[], ["unknown"], [PASS, None]])
def test_majority_requires_actual_verdicts(verdicts):
    with pytest.raises(ValueError):
        majority_fail(verdicts)


def test_oat_rejects_unpaired_records_instead_of_mixing_delta_and_verdict_cohorts():
    nominal = {1: record(1), 2: record(2)}
    moved = {1: record(1, -.2, FAIL, ramp_demand=1200), 3: record(3, -.8, FAIL, ramp_demand=1200)}
    with pytest.raises(ValueError):
        one_at_a_time(nominal, {"ramp_demand": {"hi": moved}})


def test_oat_explicit_empty_level_is_not_silently_skipped():
    with pytest.raises(ValueError):
        one_at_a_time({1: record(1)}, {"ramp_demand": {"hi": {}}})


@pytest.mark.parametrize("k,n,z", [(True, 1, 1.96), (1, True, 1.96), (.5, 2, 1.96),
    (1, 2.5, 1.96), (1, 2, -1.96), (1, 2, 0), (1, 2, float("nan")), (1, 2, float("inf"))])
def test_wilson_rejects_invalid_counts_or_confidence(k, n, z):
    with pytest.raises(ValueError):
        wilson(k, n, z)


@pytest.mark.parametrize("y,w", [([.9, .2], [1]), ([], []), ([.1, .2], [0, 0]),
    ([.2], [-1]), ([math.nan], [1]), ([.2], [math.inf])])
def test_isotonic_requires_complete_finite_positive_weighted_data(y, w):
    with pytest.raises(ValueError):
        isotonic_decreasing(y, w)


@pytest.mark.parametrize("points", [[], [(1, 1, 0)], [(1, 1, 2), (1, 0, 2)], [(math.nan, 1, 2)]])
def test_boundary_rejects_missing_or_ambiguous_grid(points):
    with pytest.raises(ValueError):
        boundary_from_rates(points)


@pytest.mark.parametrize("side", ["low", "high"])
def test_ci_monotonicity_detects_disjoint_upward_intervals_on_same_side(side):
    points = [(0, 70, 100), (1, 99, 100), (2, 0, 100)]
    if side == "high":
        points = [(-x, k, n) for x, k, n in points]
    result = boundary_from_rates(points, side)
    assert wilson(70, 100)[1] < wilson(99, 100)[0]
    assert result["monotone_within_ci"] is False


@pytest.mark.parametrize("kwargs", [dict(levels=1), dict(levels=3), dict(levels=True), dict(r=-1), dict(r=1.5)])
def test_morris_rejects_invalid_design_before_constructing_out_of_cube_points(kwargs):
    with pytest.raises(ValueError):
        morris.trajectories(["sigma"], **{**dict(r=2, levels=4), **kwargs})


def test_morris_rejects_duplicate_factor_names():
    with pytest.raises(ValueError):
        morris.trajectories(["sigma", "sigma"], r=2)


@pytest.mark.parametrize("outputs", [
    {(0, 0, 1): .1, (0, 1, 1): .2, (0, 0, 2): .4},
    {(0, 0, 1): .1, (0, 1, 1): math.nan},
    {(0, 0, 1): .1, (0, 1, 1): .2, (9, 9, 1): .3},
])
def test_morris_effects_require_complete_finite_exact_cohort(outputs):
    with pytest.raises(ValueError):
        morris.elementary_effects([[{"sigma": 0}, {"sigma": .9}]], {"sigma": {"lo": 0, "hi": .9}}, outputs)


def test_morris_summary_rejects_duplicate_declared_seeds():
    traj = [[{"sigma": 0}, {"sigma": .9}]]
    rows = [record(1, .1, sigma=0), record(1, .2, sigma=.9)]
    with pytest.raises(ValueError):
        morris_summary({r["id"]: r for r in rows}, traj, {"sigma": {"lo": 0, "hi": .9}}, "alinea", (1, 1))


@pytest.mark.parametrize("fields", [dict(main_demand=3200.1), dict(ramp_demand=600.5), dict(incident_start=600.1),
    dict(seed=True), dict(seed=-1), dict(seed=1.5), dict(sigma=True), dict(truck_share="0.1")])
def test_scenario_rejects_values_that_break_input_identity(fields):
    with pytest.raises(ValueError):
        Scenario(**fields)


def test_scenario_canonical_values_are_the_values_used_by_inputs():
    scenario = Scenario(truck_share=.1000000001, sigma=.5000000001)
    assert scenario.id == NOMINAL.id
    assert scenario.truck_share == .1 and scenario.sigma == .5
    assert routes_xml(scenario) == routes_xml(NOMINAL)
    assert NOMINAL.with_(main_demand=3200.1) == NOMINAL  # design rounding remains intentional


def test_oat_refuses_confounding_another_parameter():
    nominal = {1: record(1), 2: record(2)}
    moved = {s: record(s, -.2, FAIL, ramp_demand=1200, sigma=.9) for s in nominal}
    with pytest.raises(ValueError, match="named parameter"):
        one_at_a_time(nominal, {"ramp_demand": {"hi": moved}})


def test_oat_refuses_inconsistent_nominal_scenarios():
    nominal = {1: record(1), 2: record(2, sigma=.9)}
    moved = {s: record(s, -.2, FAIL, ramp_demand=1200) for s in nominal}
    with pytest.raises(ValueError, match="nominal cohort"):
        one_at_a_time(nominal, {"ramp_demand": {"hi": moved}})


def test_paired_difference_overflow_is_not_reported_as_effect():
    with pytest.raises(ValueError, match="overflow"):
        paired_deltas({1: record(1, -1e308)}, {1: record(1, 1e308)})
