"""Public evaluator replay contracts; CPU-only, no SUMO or model calls."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from simeval.evaluator import FunctionEvaluator, ReplayEvaluator
from simeval.runner import DEFAULT_OPTIONS, LEGACY_OPTIONS
from simeval.scenario import NOMINAL


def record(seed=1, **extra):
    scenario = NOMINAL.with_(seed=seed)
    return dict(id=scenario.id, scenario=scenario.canonical(), kpis={'sentinel': seed}, **extra)


@pytest.mark.parametrize('change', ['id', 'scenario', 'missing_field', 'duplicate'])
def test_replay_rejects_invalid_record_identity(change):
    records = FunctionEvaluator(lambda s: {}).evaluate([NOMINAL])
    if change == 'id': records[0]['id'] = 'incorrect'
    elif change == 'scenario': records[0]['scenario']['seed'] = 2
    elif change == 'missing_field': records[0]['scenario'].pop('sigma')
    else: records.append(deepcopy(records[0]))
    with pytest.raises(ValueError):
        ReplayEvaluator(records, FunctionEvaluator(lambda s: {}))


def test_known_incompatible_options_cannot_be_replayed_or_silently_dropped():
    fallback = SimpleNamespace(options=DEFAULT_OPTIONS.as_dict(), evaluate=lambda _: pytest.fail('must reject before fallback'))
    with pytest.raises(ValueError, match='options|identity'):
        ReplayEvaluator([record(sim_options=LEGACY_OPTIONS.as_dict())], fallback, allow_legacy=True)


def test_legacy_replay_requires_opt_in_and_remains_unknown():
    fallback = FunctionEvaluator(lambda s: {})
    with pytest.raises(ValueError, match='legacy|identity'):
        ReplayEvaluator([record()], fallback)
    replay = ReplayEvaluator([record()], fallback, allow_legacy=True)
    result = replay.evaluate([NOMINAL])[0]
    assert result['replay_identity']['status'] == 'legacy_unknown'
    assert 'simulation_identity' not in result


def test_mock_identity_supports_replay_without_legacy_upgrade():
    known = FunctionEvaluator(lambda s: {'sentinel': 7}).evaluate([NOMINAL])
    assert known[0]['simulation_identity']['kind'] == 'mock'
    replay = ReplayEvaluator(known, FunctionEvaluator(lambda s: pytest.fail('cache hit')))
    assert replay.evaluate([NOMINAL])[0]['kpis'] == {'sentinel': 7}
    assert replay.simulated == 0 and replay.runs_executed == 1


@pytest.mark.parametrize('bad', ['missing', 'wrong', 'duplicate'])
def test_fallback_must_return_exact_requested_cohort(bad):
    fallback = FunctionEvaluator(lambda s: {})
    def evaluate(scenarios):
        records = FunctionEvaluator(lambda s: {}).evaluate(scenarios)
        if bad == 'missing': return []
        if bad == 'duplicate': return records + records
        records[0]['scenario']['seed'] = 9
        return records
    fallback.evaluate = evaluate
    replay = ReplayEvaluator([], fallback)
    with pytest.raises(ValueError, match='record|cohort|identity'):
        replay.evaluate([NOMINAL])
    assert replay.runs_executed == 0 and replay.simulated == 0

@pytest.mark.parametrize('allow_legacy', [False, True])
def test_compare_cli_uses_declared_options_and_labels_legacy(tmp_path, monkeypatch, allow_legacy):
    import importlib.util, json, sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / 'scripts'))
    spec = importlib.util.spec_from_file_location('compare_llm_fixture', root / 'scripts/compare_llm.py')
    cli = importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
    base = tmp_path / 'base'; base.mkdir()
    source = json.loads((root / 'results/report.json').read_text(encoding='utf-8'))
    source['meta']['sim_options'] = LEGACY_OPTIONS.as_dict()
    (base / 'report.json').write_text(json.dumps(source), encoding='utf-8')
    (base / 'runs.jsonl').write_bytes((root / 'results/runs.jsonl').read_bytes())
    seen = []
    class Fallback:
        def __init__(self, net, work, jobs, options):
            self.options = options; self.closed = False
            self.identity = dict(schema=1, kind='sumo', sim_options=options,
                network_sha256=source['meta']['net_sha256'], sumo_version=source['meta']['sumo_version'], source_sha256={'fixture': '0'*64})
            seen.append(self)
        def evaluate(self, scenarios): pytest.fail('all OAT scenarios must be replayed; no SUMO')
        def close(self): self.closed = True
    monkeypatch.setattr(cli, 'SumoEvaluator', Fallback)
    monkeypatch.setattr(cli, 'LLM_RUNS', [('mock_llm', 0., 1)])
    monkeypatch.setattr(cli, 'ollama_chat', lambda *a, **k: lambda prompt: pytest.fail('zero-probe fixture must not call model'))
    out = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['compare', '--base', str(base), '--out', str(out), '--max-probes', '0'] + (['--allow-legacy-replay'] if allow_legacy else []))
    if not allow_legacy:
        with pytest.raises(SystemExit) as error: cli.main()
        assert error.value.code == 2 and not out.exists()
    else:
        assert cli.main() == 0
        summary = json.loads((out / 'summary.json').read_text(encoding='utf-8'))
        assert summary['meta']['sim_options'] == LEGACY_OPTIONS.as_dict()
        assert summary['meta']['evidence_integrity'] == 'legacy_unknown'
        assert summary['meta']['sumo_runs_simulated'] == 0
        assert all(c['legacy_run_ids'] and c['evidence_integrity'] == 'legacy_unknown' for c in summary['campaigns'])
        # the written files verify, and relabelling the legacy runs as identified does not
        import shutil
        from simeval.report import verify_experiments
        shutil.copytree(out, base / 'llm')
        assert verify_experiments(base) == []
        for where, key, value in ((summary['campaigns'][1], 'evidence_integrity', 'recorded_identity'),
                                  (summary['meta'], 'replay_policy', 'strict_identity')):
            honest, where[key] = where[key], value
            (base / 'llm/summary.json').write_text(json.dumps(summary), encoding='utf-8')
            assert 'llm mock_llm: legacy evidence silently upgraded' in verify_experiments(base)
            where[key] = honest
    assert seen[0].options == LEGACY_OPTIONS.as_dict() and seen[0].closed


@pytest.mark.parametrize('change', ['duplicate_campaign', 'duplicate_log', 'orphan_log', 'bad_fallback', 'mixed_identity'])
def test_llm_summary_rejects_ambiguous_evidence(change):
    from simeval.llm_compare import summarize_campaigns
    campaigns = [dict(name='det', policy='deterministic', actions=[], boundaries=[], runs_used=0),
                 dict(name='llm', policy='llm', actions=[], boundaries=[], runs_used=0)]
    logs = [dict(campaign='llm', step=0, accepted=False, rejection='error', parsed=None,
                 deterministic_choice='stop', used='stop', latency_s=0)]
    if change == 'duplicate_campaign': campaigns.append(deepcopy(campaigns[1]))
    elif change == 'duplicate_log': logs.append(deepcopy(logs[0]))
    elif change == 'orphan_log': logs[0]['campaign'] = 'absent'
    elif change == 'bad_fallback': logs[0]['used'] = 'probe:sigma:lo'
    else: campaigns[0]['simulation_identity'] = {'kind': 'mock'}
    with pytest.raises(ValueError): summarize_campaigns(campaigns, logs)


@pytest.mark.parametrize('field', ['network_sha256', 'source_sha256', 'sumo_version'])
def test_known_simulation_identity_changes_are_rejected_even_with_legacy_opt_in(field):
    identity = dict(schema=1, kind='sumo', sim_options=DEFAULT_OPTIONS.as_dict(), network_sha256='a'*64,
                    source_sha256={'runner.py': 'b'*64}, sumo_version='1.24.0')
    other = deepcopy(identity)
    other[field] = {'runner.py': 'c'*64} if field == 'source_sha256' else 'changed'
    fallback = SimpleNamespace(identity=identity, options=DEFAULT_OPTIONS.as_dict())
    with pytest.raises(ValueError, match='simulation identity mismatch'):
        ReplayEvaluator([record(sim_options=DEFAULT_OPTIONS.as_dict(), simulation_identity=other)], fallback, allow_legacy=True)


@pytest.mark.parametrize('kind', ['function', 'replay'])
def test_returned_records_cannot_mutate_the_evaluator_cache(kind):
    source = FunctionEvaluator(lambda s: {'sentinel': 1})
    ev = source if kind == 'function' else ReplayEvaluator(source.evaluate([NOMINAL]), FunctionEvaluator(lambda s: {}))
    first = ev.evaluate([NOMINAL])[0]
    first['scenario']['seed'] = 999
    first['kpis']['sentinel'] = 999
    first['simulation_identity']['kind'] = 'sumo'
    actual = ev.evaluate([NOMINAL])[0]
    assert actual['scenario']['seed'] == 1 and actual['kpis']['sentinel'] == 1
    assert actual['simulation_identity']['kind'] == 'mock'


def test_replay_cache_hit_rechecks_identity():
    source = FunctionEvaluator(lambda s: {})
    ev = ReplayEvaluator(source.evaluate([NOMINAL]), source)
    ev.cache[NOMINAL.id]['scenario']['seed'] = 999
    with pytest.raises(ValueError, match='identity'):
        ev.evaluate([NOMINAL])


def test_sumo_worker_records_identity_and_cache_returns_copies(tmp_path, monkeypatch):
    import simeval.evaluator as evaluators
    import simeval.runner as runner
    import simeval.kpi as kpi
    import simeval.sumo_env as environment
    net = tmp_path / 'network.xml'; net.write_text('<net/>')
    monkeypatch.setattr(environment, 'sumo_version', lambda: 'fixture-version')
    calls = []
    def simulated(scenario, network, directory, opts):
        calls.append(opts.as_dict()); directory.mkdir(parents=True)
        (directory / 'tripinfo.xml').write_text('<tripinfos/>', encoding='utf-8')
        return {'rates': [(0, 700)], 'wall_s': 0}
    monkeypatch.setattr(runner, 'run_scenario', simulated)
    monkeypatch.setattr(kpi, 'compute_kpis', lambda directory: {'fixture': 1})
    ev = evaluators.SumoEvaluator(net, tmp_path / 'work', jobs=1)
    first = ev.evaluate([NOMINAL])[0]
    assert first['sim_options'] == DEFAULT_OPTIONS.as_dict() == calls[0]
    assert first['simulation_identity'] == ev.identity
    assert {'scenario.py', 'runner.py', 'controller.py', 'network.py', 'kpi.py', 'criteria.py'} <= first['simulation_identity']['source_sha256'].keys()
    first['scenario']['seed'] = 999; first['kpis']['fixture'] = 999
    second = ev.evaluate([NOMINAL])[0]
    assert second['scenario']['seed'] == 1 and second['kpis']['fixture'] == 1 and len(calls) == 1
    net.write_text('<different/>')
    with pytest.raises(ValueError, match='identity changed'): ev.evaluate([NOMINAL])


