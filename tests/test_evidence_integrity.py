"""Reports must validate independent run identities and complete paired evidence."""
import copy
import json
from pathlib import Path

import pytest

from simeval.report import load_runs, verify

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def evidence(tmp_path):
    report = json.loads((ROOT / 'results/report.json').read_text(encoding='utf-8'))
    runs = load_runs(ROOT / 'results/runs.jsonl')
    def check():
        (tmp_path / 'report.json').write_text(json.dumps(report), encoding='utf-8')
        (tmp_path / 'runs.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in runs), encoding='utf-8')
        return verify(tmp_path)
    return report, runs, check


@pytest.mark.parametrize('change', ['duplicate_row', 'wrong_scenario', 'duplicate_refine', 'wrong_seed', 'wrong_options'])
def test_verify_rejects_ambiguous_or_false_evidence(evidence, change):
    report, runs, check = evidence
    if change == 'duplicate_row': runs.append(copy.deepcopy(runs[0]))
    elif change == 'wrong_scenario': runs[0]['scenario']['seed'] = 999
    elif change == 'duplicate_refine':
        refinement = report['refined'][0]
        key = str(refinement['grid'][0])
        refinement['run_ids'][key] = [refinement['run_ids'][key][0]] * len(refinement['seeds'])
    elif change == 'wrong_seed': report['refined'][0]['seeds'][-1] = 999
    else:
        runs[0]['sim_options'] = {'incident_method': 'traci_disallow', 'amber_s': 0., 'log_warnings': True}
    problems = check()
    assert problems
    assert any(any(word in p.lower() for word in ('duplicate', 'identity', 'cohort', 'seed', 'options', 'scenario')) for p in problems)


def test_verify_rejects_a_one_at_a_time_row_its_own_runs_do_not_give(evidence):
    report, _, check = evidence
    controller, rows = next(iter(report['oat'].items()))
    rows[0]['levels']['hi']['mean_delta_margin'] += 0.5
    assert f'oat {controller}: paired summary differs from record evidence' in check()


def test_verify_rejects_records_of_which_only_some_carry_an_identity(evidence):
    _, runs, check = evidence
    runs[0]['simulation_identity'] = {'schema': 1, 'kind': 'mock'}
    assert 'mixed or missing simulation identities in records' in check()


def test_report_write_rejects_bad_identity_before_creating_output(tmp_path):
    from simeval.report import write_all
    result = json.loads((ROOT / 'results/report.json').read_text(encoding='utf-8'))
    result['runs'] = load_runs(ROOT / 'results/runs.jsonl')
    result['runs'].append(copy.deepcopy(result['runs'][0]))
    out = tmp_path / 'new'
    with pytest.raises(ValueError, match='duplicate'):
        write_all(result, result['meta'], out)
    assert not out.exists()


def test_reported_legacy_status_cannot_be_upgraded(evidence):
    from simeval.report import evidence_status
    report, records, check = evidence
    assert evidence_status(records) == 'legacy_unknown'
    report['evidence_integrity'] = 'recorded_identity'
    assert any('identity status' in problem for problem in check())


def test_new_refinement_claims_do_not_call_nonmonotone_bracket_supported():
    from simeval.report import build_claims
    result = json.loads((ROOT / 'results/report.json').read_text(encoding='utf-8'))
    result['runs'] = load_runs(ROOT / 'results/runs.jsonl')
    by_id = {r['id']: r for r in result['runs']}
    refined = result['refined'][0]
    for x, verdict in zip(refined['grid'], ['PASS', 'FAIL', 'PASS', 'FAIL', 'FAIL']):
        for rid in refined['run_ids'][str(x)]: by_id[rid]['eval']['verdict'] = verdict
    claim = next(c for c in build_claims(result) if c['text'].startswith('Refined boundary'))
    assert not claim['values']['monotone_within_ci']
    assert 'per-point Wilson 95%' in claim['text']
    assert 'not a simultaneous 95%' in claim['text']
    assert 'monotonic boundary supported=False' in claim['text']


@pytest.mark.parametrize('change', ['duplicate_ids', 'duplicate_log', 'wrong_scenario'])
def test_experiment_verification_rejects_ambiguous_llm_evidence(tmp_path, change):
    import shutil
    from simeval.report import verify_experiments
    shutil.copy2(ROOT / 'results/report.json', tmp_path / 'report.json')
    shutil.copy2(ROOT / 'results/runs.jsonl', tmp_path / 'runs.jsonl')
    shutil.copytree(ROOT / 'results/llm', tmp_path / 'llm')
    if change == 'duplicate_ids':
        file = tmp_path / 'llm/summary.json'
        summary = json.loads(file.read_text(encoding='utf-8'))
        step = summary['campaigns'][0]['boundaries'][0]['steps'][0]
        step['run_ids'] = [step['run_ids'][0]] * len(step['run_ids'])
        file.write_text(json.dumps(summary), encoding='utf-8')
    elif change == 'duplicate_log':
        file = tmp_path / 'llm/llm_log.jsonl'
        content = file.read_text(encoding='utf-8'); file.write_text(content + content.splitlines()[0] + '\n', encoding='utf-8')
    else:
        file = tmp_path / 'runs.jsonl'; runs = load_runs(file); runs[0]['scenario']['seed'] = 999
        file.write_text(''.join(json.dumps(r) + '\n' for r in runs), encoding='utf-8')
    assert verify_experiments(tmp_path)
