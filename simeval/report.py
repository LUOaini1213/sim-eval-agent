"""Turn an agent result into report.json / REPORT.md / runs.jsonl.

Every claim carries the run ids it rests on, and its numbers are recomputed from those
runs by :func:`build_claims`. :func:`verify` re-derives verdicts and claims from a
``runs.jsonl`` alone, so a report that drifted from its evidence fails loudly.
"""
from __future__ import annotations

import json
import hashlib
from collections import Counter
from pathlib import Path
from statistics import mean

from . import criteria
from .attribution import majority_fail
from .criteria import CRITERIA, INVALID, PASS
from .scenario import PARAMS, Scenario
from .stats import boundary_from_rates
from .evaluator import validate_record

KPI_COLS = ("mean_delay_s", "ramp_p95_delay_s", "merge_speed_kmh", "ttc_per_1000veh",
            "throughput_veh", "ramp_queue_max_veh", "teleports", "collisions")


def evidence_status(runs):
    identities = [r.get('simulation_identity') for r in runs]
    if not runs or any(identity is None for identity in identities):
        return 'legacy_unknown'
    return 'mock' if all(identity.get('kind') == 'mock' for identity in identities) else 'recorded_identity'


def evidence_problems(result, meta=None):
    """Validate identities and declared cohorts independently of displayed claim values."""
    from .attribution import validate_seeds, one_at_a_time
    problems, by_id = [], {}
    runs, cfg = result['runs'], result['config']
    for record in runs:
        try:
            validate_record(record)
            if record['id'] in by_id:
                raise ValueError('duplicate record id')
            by_id[record['id']] = record
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(f'record identity: {exc}')
    try:
        seeds = validate_seeds(cfg['seeds'])
        refine = validate_seeds(cfg.get('refine_seeds', ()), name='refine_seeds', allow_empty=True)
        morris = validate_seeds(cfg.get('morris_seeds', ()), name='morris_seeds', allow_empty=True)
        nominal = Scenario.from_dict(result['nominal'])
    except (ValueError, KeyError, TypeError) as exc:
        return problems + [f'cohort configuration: {exc}']
    if problems:
        return problems
    if result.get('runs_executed', len(runs)) != len(runs):
        problems.append('runs_executed disagrees with distinct record identities')
    identities = [r.get('simulation_identity') for r in runs]
    declared = (meta or {}).get('simulation_identity')
    known = next((i for i in identities if i is not None), None)
    if known is not None and any(i != known for i in identities):
        problems.append('mixed or missing simulation identities in records')
    if declared is not None and any(i != declared for i in identities):
        problems.append('meta simulation identity disagrees with records')
    if known and known.get('kind') == 'sumo':
        if meta is not None and declared != known:
            problems.append('meta lacks the records simulation identity')
        if known.get('schema') != 1 or not known.get('source_sha256'):
            problems.append('incomplete simulation identity provenance')
    options = (meta or {}).get('sim_options')
    for r in runs:
        identity = r.get('simulation_identity') or {}
        if options is not None and 'sim_options' in r and r['sim_options'] != options:
            problems.append(f"run {r['id']}: simulation options differ from meta")
        if identity.get('kind') == 'sumo' and r.get('sim_options') != identity.get('sim_options'):
            problems.append(f"run {r['id']}: options differ from simulation identity")
    if declared and declared.get('kind') == 'sumo':
        for key, identity_key in [('sim_options', 'sim_options'), ('net_sha256', 'network_sha256'), ('sumo_version', 'sumo_version')]:
            if (meta or {}).get(key) != declared.get(identity_key):
                problems.append(f'meta {key} differs from simulation identity')

    def cohort(label, ids, controller, cohort_seeds, **changes):
        expected = {nominal.with_(controller=controller, seed=s, **changes).id for s in cohort_seeds}
        if len(ids) != len(set(ids)) or set(ids) != expected or not expected <= by_id.keys():
            problems.append(f'{label}: duplicate or incomplete scenario/seed cohort')
            return False
        return True

    for controller, rows in result.get('oat', {}).items():
        ids = [nominal.with_(controller=controller, seed=s).id for s in seeds]
        valid = cohort(f'oat {controller} nominal', ids, controller, seeds)
        moved = {}
        for row in rows:
            moved[row['param']] = {}
            for level, detail in row['levels'].items():
                good = cohort(f"oat {controller}/{row['param']}/{level}", detail['run_ids'], controller,
                              seeds, **{row['param']: detail['value']})
                valid &= good
                if good:
                    moved[row['param']][level] = {by_id[i]['scenario']['seed']: by_id[i] for i in detail['run_ids']}
        if valid:
            fresh = one_at_a_time({by_id[i]['scenario']['seed']: by_id[i] for i in ids}, moved)
            if fresh != rows:
                problems.append(f'oat {controller}: paired summary differs from record evidence')
    controllers = list(cfg['controllers']) + ([cfg['reference_controller']] if cfg.get('reference_controller') else [])
    for controller in controllers:
        nominal_ids = [r['id'] for r in _match(runs, result['nominal'], controller=controller) if r['scenario']['seed'] in seeds]
        if nominal_ids:
            cohort(f'nominal {controller}', nominal_ids, controller, seeds)
    for boundary in result.get('boundaries', []):
        for step in boundary['steps']:
            cohort(f"boundary {boundary['controller']}/{boundary['param']}", step['run_ids'],
                   boundary['controller'], seeds, **{boundary['param']: step['value']})
    for rf in result.get('refined') or []:
        if tuple(rf['seeds']) != refine or len(rf['seeds']) != len(set(rf['seeds'])):
            problems.append('refined seed cohort differs from configuration')
        if len(rf['grid']) != len(set(rf['grid'])) or set(rf['run_ids']) != {str(x) for x in rf['grid']}:
            problems.append('refined grid/identity keys are not unique and complete')
        for value in rf['grid']:
            cohort(f"refined {rf['controller']}/{rf['param']} value {value}", rf['run_ids'].get(str(value), []),
                   rf['controller'], refine, **{rf['param']: value})
    mo = result.get('morris') or {}
    if mo:
        if tuple(mo['seeds']) != morris:
            problems.append('Morris seed cohort differs from configuration')
        for controller in cfg['controllers']:
            for points in mo['trajectories']:
                for point in points:
                    ids = [nominal.with_(controller=controller, seed=s, **point).id for s in morris]
                    cohort(f'Morris {controller}', ids, controller, morris, **point)
    return problems


def _match(runs: list[dict], base: dict, **kw) -> list[dict]:
    """Runs equal to ``base`` (canonical nominal) except for kw overrides, any seed."""
    want = {**base, **kw}
    out = [r for r in runs if all(r["scenario"][k] == v for k, v in want.items() if k != "seed")]
    return sorted(out, key=lambda r: r["scenario"]["seed"])


def _mean(rs: list[dict], k: str) -> float | None:
    vals = [r["kpis"][k] for r in rs if r["kpis"].get(k) is not None]
    return round(mean(vals), 2) if vals else None


def build_claims(result: dict, *, legacy_wording=False) -> list[dict]:
    from .agent import morris_summary

    runs, nominal, seeds = result["runs"], result["nominal"], result["config"]["seeds"]
    claims: list[dict] = []

    def add(text: str, values: dict, evidence: list[str]) -> None:
        claims.append({"id": f"C{len(claims) + 1}", "text": text, "values": values, "evidence": sorted(evidence)})

    ctrls = list(result["config"]["controllers"])
    if result["config"].get("reference_controller"):
        ctrls.append(result["config"]["reference_controller"])
    for c in ctrls:
        rs = [r for r in _match(runs, nominal, controller=c) if r["scenario"]["seed"] in seeds]
        if not rs:
            continue
        vals = {k: _mean(rs, k) for k in KPI_COLS}
        vals["verdicts"] = [r["eval"]["verdict"] for r in rs]
        add(f"Nominal scenario, controller '{c}': mean over {len(rs)} seeds.", vals, [r["id"] for r in rs])

    for c in result["config"]["controllers"]:  # config order, not dict order (JSON is written sorted)
        rows = result["oat"].get(c)
        if not rows:
            continue
        top = rows[0]
        lv = max(top["levels"], key=lambda k: abs(top["levels"][k]["mean_delta_margin"]))
        L = top["levels"][lv]
        nom = [r for r in _match(runs, nominal, controller=c) if r["scenario"]["seed"] in seeds]
        add(
            f"One-at-a-time (paired seeds), controller '{c}': the most influential parameter is "
            f"'{top['param']}'; moving it to {lv}={L['value']} changes the run margin by "
            f"{L['mean_delta_margin']} on average (per-seed range {L['min_delta_margin']}..{L['max_delta_margin']}).",
            {"param": top["param"], "level": lv, "value": L["value"], "mean_delta_margin": L["mean_delta_margin"],
             "min_delta_margin": L["min_delta_margin"], "max_delta_margin": L["max_delta_margin"],
             "verdicts": L["verdicts"]},
            L["run_ids"] + [r["id"] for r in nom],
        )

    for b in result["boundaries"]:
        p = PARAMS[b["param"]]
        at_pass = [r for r in _match(runs, nominal, controller=b["controller"], **{b["param"]: b["last_pass"]})
                   if r["scenario"]["seed"] in seeds]
        at_fail = [r for r in _match(runs, nominal, controller=b["controller"], **{b["param"]: b["first_fail"]})
                   if r["scenario"]["seed"] in seeds]
        failed_crit = sorted({k for r in at_fail for k in r["eval"]["failed"] + r["eval"]["invalid"]})
        add(
            f"Boundary, controller '{b['controller']}' along '{b['param']}' ({p.unit}), other parameters nominal: "
            f"majority PASS at {b['last_pass']}, majority not-PASS at {b['first_fail']} "
            f"(bisection width {b['width']}, tolerance {b['tol']}, "
            f"{'monotone' if b['monotonicity']['monotone'] else 'NOT monotone'} over "
            f"{len(b['monotonicity']['points'])} evaluated points).",
            {"controller": b["controller"], "param": b["param"], "last_pass": b["last_pass"],
             "first_fail": b["first_fail"], "pass_verdicts": [r["eval"]["verdict"] for r in at_pass],
             "fail_verdicts": [r["eval"]["verdict"] for r in at_fail], "criteria_violated_at_fail": failed_crit},
            [r["id"] for r in at_pass + at_fail],
        )

    for c in result["config"]["controllers"]:
        strat = [s for s in result["screen"].get("stratified", []) if s["controller"] == c
                 and s["fail_rate_low"] is not None and s["fail_rate_high"] is not None]
        if not strat:
            continue
        def contrast(x: dict) -> float:
            return round(abs(x["fail_rate_high"] - x["fail_rate_low"]), 3)

        best = max(contrast(x) for x in strat)
        tied = sorted(x["param"] for x in strat if contrast(x) == best)
        ids = strat[0]["run_ids"]
        bad = sum(1 for r in runs if r["id"] in set(ids) and r["eval"]["verdict"] != PASS)
        add(
            f"Screening (Latin hypercube over the full ranges, seed {seeds[0]}), controller '{c}': "
            f"{bad} of {len(ids)} runs are not-PASS; the largest lower-half vs upper-half difference in "
            f"not-PASS rate is {best}, shared by {', '.join(tied)}.",
            {"not_pass": bad, "runs": len(ids), "largest_contrast": best, "params_with_largest_contrast": tied},
            ids,
        )

    by_id = {r["id"]: r for r in runs}
    for rf in result.get("refined") or []:
        counts = [(x, sum(by_id[i]["eval"]["verdict"] == PASS for i in rf["run_ids"][str(x)]), len(rf["run_ids"][str(x)]))
                  for x in rf["grid"]]
        res = boundary_from_rates(counts, rf["pass_side"])
        interval_text = (f"Wilson 95% band {res['band']}, 50% crossing of the isotonic fit x50={res['x50']}"
                         if legacy_wording else
                         f"per-point Wilson 95% intervals; exploratory transition bracket {res['band']} "
                         f"(not a simultaneous 95% boundary interval), isotonic x50={res['x50']}; "
                         f"monotonic boundary supported={res['band_closed'] and res['monotone_within_ci']}")
        add(
            f"Refined boundary, controller '{rf['controller']}' along '{rf['param']}' ({PARAMS[rf['param']].unit}): "
            f"pass rate over {len(rf['seeds'])} paired seeds at {len(counts)} values; {interval_text} "
            f"(5-seed bisection gave {rf['bisection']}).",
            {"controller": rf["controller"], "param": rf["param"], "bisection": rf["bisection"],
             "band": res["band"], "x50": res["x50"], "band_closed": res["band_closed"],
             "monotone_within_ci": res["monotone_within_ci"], "points": res["points"]},
            [i for x in rf["grid"] for i in rf["run_ids"][str(x)]],
        )

    mo_res = result.get("morris") or {}
    for c in result["config"]["controllers"]:
        if c not in mo_res.get("by_controller", {}):
            continue
        nom = Scenario.from_dict(nominal)
        summ = morris_summary(by_id, mo_res["trajectories"], mo_res["ranges"], c, mo_res["seeds"], nom)
        ids = sorted({nom.with_(controller=c, seed=s, **pt).id
                      for pts in mo_res["trajectories"] for pt in pts for s in mo_res["seeds"]})
        add(
            f"Morris screening (run margin; r={mo_res['r']} trajectories, {mo_res['levels']} levels, "
            f"paired seeds {mo_res['seeds']}, calibrated ranges), controller '{c}': "
            f"ranking by mu* {summ['ranking']}.",
            {"ranking": summ["ranking"], "stats": summ["stats"], "runs": summ["runs"],
             "not_pass_runs": summ["not_pass_runs"], "invalid_runs": summ["invalid_runs"]},
            ids,
        )

    by_crit = {c.kpi: [r["id"] for r in runs if c.kpi in r["eval"]["failed"]] for c in CRITERIA}
    add("Failure modes over all runs: number of runs violating each criterion.",
        {k: len(v) for k, v in by_crit.items()} | {"runs": len(runs)}, sorted({i for v in by_crit.values() for i in v}))
    inv = [r for r in runs if r["eval"]["verdict"] == INVALID]
    add("Validity: runs with teleports or collisions (excluded from PASS/FAIL, counted as not-PASS).",
        {"invalid_runs": len(inv), "runs": len(runs),
         "teleports": sum(r["kpis"]["teleports"] for r in runs),
         "collisions": sum(r["kpis"]["collisions"] for r in runs),
         "collision_lanes": dict(sorted(Counter(l for r in runs for l in r["kpis"].get("collision_lanes", [])).items())),
         "invalid_by_phase": dict(sorted(Counter(r["phase"] for r in inv).items())),
         "invalid_with_incident": sum(1 for r in inv if r["scenario"]["incident_duration"] > 0)},
        [r["id"] for r in inv])
    return claims


def build_report(result: dict, meta: dict) -> dict:
    problems = evidence_problems(result, meta)
    if problems:
        raise ValueError('; '.join(problems))
    rep = {k: v for k, v in result.items() if k != "runs"}
    rep["meta"] = meta
    rep['claims_schema'] = 2
    rep['evidence_integrity'] = evidence_status(result['runs'])
    rep["criteria"] = [{"kpi": c.kpi, "op": c.op, "limit": c.limit, "why": c.why} for c in CRITERIA]
    rep["verdict_counts"] = {v: sum(r["eval"]["verdict"] == v for r in result["runs"])
                             for v in (PASS, criteria.FAIL, INVALID)}
    rep["claims"] = build_claims(result)
    return rep


def write_all(result: dict, meta: dict, out_dir: Path) -> dict:
    rep = build_report(result, meta)  # Validate before creating or overwriting any output.
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "runs.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for r in result["runs"]:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    (out / "report.json").write_text(json.dumps(rep, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    (out / "REPORT.md").write_text(render_markdown(rep), encoding="utf-8", newline="\n")
    return rep


RESULT_KEYS = ("config", "nominal", "policy", "stop_reason", "runs_executed", "batches", "actions",
               "screen", "oat", "boundaries", "refined", "morris")


def rebuild(results_dir: Path) -> dict:
    """Re-render report.json / REPORT.md from runs.jsonl + the stored agent trace (no SUMO)."""
    d = Path(results_dir)
    rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
    result = {k: rep[k] for k in RESULT_KEYS} | {"runs": load_runs(d / "runs.jsonl")}
    return write_all(result, rep["meta"], d)


def load_runs(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def verify(results_dir: Path) -> list[str]:
    """Return a list of problems (empty = report consistent with runs.jsonl)."""
    d = Path(results_dir)
    runs = load_runs(d / "runs.jsonl")
    rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
    problems = []
    result = {k: rep.get(k) for k in RESULT_KEYS} | {'runs': runs}
    if rep.get('evidence_integrity', evidence_status(runs)) != evidence_status(runs):
        problems.append('report identity status disagrees with record provenance')
    try:
        problems += evidence_problems(result, rep.get('meta'))
    except (ValueError, KeyError, TypeError) as exc:
        problems.append(f'evidence identity/cohort invalid: {exc}')
    if problems:
        return problems
    ids = {r["id"] for r in runs}
    for r in runs:
        try:
            again = criteria.evaluate(r["kpis"])
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(f"run {r['id']}: invalid KPI evidence: {exc}")
            continue
        if again != r["eval"]:
            problems.append(f"run {r['id']}: stored eval differs from criteria applied to its KPIs")
    result = {k: rep.get(k) for k in ("config", "nominal", "oat", "boundaries", "screen", "refined", "morris")} | {"runs": runs}
    problems += verify_design(rep)
    try:
        fresh = build_claims(result, legacy_wording=rep.get('claims_schema') is None)
        if fresh != rep["claims"]:
            problems.append("claims in report.json differ from claims rebuilt from runs.jsonl")
    except (ValueError, KeyError, TypeError) as exc:
        problems.append(f'claims cannot be rebuilt from evidence: {exc}')
    for c in rep["claims"]:
        missing = [e for e in c["evidence"] if e not in ids]
        if missing:
            problems.append(f"{c['id']}: evidence ids not in runs.jsonl: {missing[:3]}")
    for b in rep["boundaries"]:
        for st in b["steps"]:
            vs = [next(r for r in runs if r["id"] == i)["eval"]["verdict"] for i in st["run_ids"]]
            if vs != st["verdicts"] or majority_fail(vs) != st["failed"]:
                problems.append(f"boundary {b['controller']}/{b['param']} step {st['value']}: verdicts mismatch")
    return problems


def verify_design(rep: dict) -> list[str]:
    """The stored refinement / Morris design must follow from the stored boundaries and config."""
    from .morris import calibrated_ranges, scale, trajectories

    problems = []
    for rf in rep.get("refined") or []:
        b = next((b for b in rep["boundaries"] if b["controller"] == rf["controller"] and b["param"] == rf["param"]), None)
        if b is None or [b["last_pass"], b["first_fail"]] != rf["bisection"]:
            problems.append(f"refined {rf['controller']}/{rf['param']}: no matching bisection boundary")
    mo_res = rep.get("morris") or {}
    if mo_res:
        cfg = rep["config"]
        ranges = calibrated_ranges(rep["nominal"], rep["boundaries"], oat=rep.get("oat"))
        traj = [[scale(u, ranges) for u in pts]
                for pts in trajectories(list(PARAMS), cfg["morris_r"], cfg["morris_levels"], seed=cfg["agent_seed"])]
        if ranges != mo_res["ranges"]:
            problems.append("Morris ranges differ from calibrated_ranges(nominal, boundaries)")
        if traj != mo_res["trajectories"]:
            problems.append("Morris trajectories differ from the design implied by the config")
    return problems


# ---------------------------------------------------------------------- markdown
def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, list):
        return "/".join(str(x) for x in v)
    return str(v)


def render_markdown(rep: dict) -> str:
    m = rep["meta"]
    L = [
        "# Simulation-evaluation report",
        "",
        f"SUMO {m['sumo_version']} | net sha256 `{m['net_sha256'][:16]}` | policy `{rep['policy']}` | "
        f"{rep['runs_executed']} runs, budget {rep['config']['budget']} | wall time {m['wall_time_s']} s "
        f"({m['jobs']} worker processes) | generated {m['date']}",
        "",
        f"Stop reason: {rep['stop_reason']}.",
        "",
        "Verdict counts: " + ", ".join(f"{k} {v}" for k, v in rep["verdict_counts"].items()) + ".",
        "",
        "## Pass/fail criteria (project-defined)",
        "",
        "| KPI | limit | meaning |",
        "|---|---|---|",
    ]
    L += [f"| `{c['kpi']}` | {c['op']} {c['limit']:g} | {c['why']} |" for c in rep["criteria"]]
    L += ["", "Validity: `teleports` = 0 and `collisions` = 0, otherwise the run is INVALID.", ""]
    L += [f"Evidence identity: {rep.get('evidence_integrity', 'legacy_unknown')}. "
          "Internal consistency is not independent attestation of the original simulation.", ""]

    L += ["## Boundaries found (bisection, other parameters nominal, majority of seeds)", "",
          "| controller | parameter | last PASS | first not-PASS | width | tol | converged | monotone | steps |",
          "|---|---|---|---|---|---|---|---|---|"]
    for b in rep["boundaries"]:
        L.append(f"| {b['controller']} | {b['param']} | {_fmt(b['last_pass'])} | {_fmt(b['first_fail'])} | "
                 f"{_fmt(b['width'])} | {_fmt(b['tol'])} | {b['converged']} | {b['monotonicity']['monotone']} | "
                 f"{len(b['steps'])} |")
    if not rep["boundaries"]:
        L.append("| - | - | - | - | - | - | - | - | - |")

    if rep.get("refined"):
        L += ["", "## Refined boundaries (paired seeds, per-point Wilson 95% intervals)", "",
              "Rule: a value is confidently PASS if the interval's lower end > 0.5, confidently not-PASS if its "
              "upper end < 0.5. The band runs from the last confidently-PASS value to the first confidently-not-PASS "
              "value; this exploratory bracket has no simultaneous 95% coverage guarantee. "
              "x50 is where the isotonic fit crosses 0.5. If monotone_within_ci is false, "
              "neither the fitted crossing nor a closed bracket supports a monotonic boundary claim.", ""]
        for c in rep["claims"]:
            if not c["text"].startswith("Refined boundary"):
                continue
            v = c["values"]
            L += [f"### {v['controller']} / {v['param']}: band {v['band']}, x50 {v['x50']} (bisection {v['bisection']})", "",
                  "| value | passes / n | rate | Wilson 95% | class |", "|---|---|---|---|---|"]
            L += [f"| {_fmt(pt['x'])} | {pt['passes']}/{pt['n']} | {pt['rate']:.2f} | "
                  f"{pt['wilson95'][0]:.2f}-{pt['wilson95'][1]:.2f} | {pt['class']} |" for pt in v["points"]]
            L.append("")
    if rep.get("morris"):
        mo_res = rep["morris"]
        L += ["", "## Morris screening (elementary effects of the run margin, per unit of calibrated range)", "",
              "| parameter | range | rule |", "|---|---|---|"]
        L += [f"| {k} | {_fmt(v['lo'])}..{_fmt(v['hi'])} | {v['rule']} |" for k, v in mo_res["ranges"].items()]
        for c in rep["claims"]:
            if not c["text"].startswith("Morris screening"):
                continue
            v = c["values"]
            name = c["text"].split("'")[1]
            L += ["", f"### controller `{name}` ({v['runs']} runs, {v['not_pass_runs']} not-PASS, {v['invalid_runs']} INVALID)", "",
                  "| parameter | mu* | mu | sigma | sigma_seed | n |", "|---|---|---|---|---|---|"]
            L += [f"| {f} | {v['stats'][f]['mu_star']:.4f} | {v['stats'][f]['mu']:.4f} | {v['stats'][f]['sigma']:.4f} | "
                  f"{v['stats'][f]['sigma_seed']:.4f} | {v['stats'][f]['n']} |" for f in v["ranking"]]
        L.append("")

    L += ["", "## One-at-a-time sensitivity (paired seeds; delta of run margin vs nominal)", ""]
    for c in rep["config"]["controllers"]:
        rows = rep["oat"].get(c, [])
        L += [f"### controller `{c}`", "",
              "| parameter | lo value | mean delta (lo) | verdicts (lo) | hi value | mean delta (hi) | verdicts (hi) | influence | flip |",
              "|---|---|---|---|---|---|---|---|---|"]
        for r in rows:
            lo, hi = r["levels"].get("lo", {}), r["levels"].get("hi", {})
            L.append(f"| {r['param']} | {_fmt(lo.get('value'))} | {_fmt(lo.get('mean_delta_margin'))} | "
                     f"{_fmt(lo.get('verdicts'))} | {_fmt(hi.get('value'))} | {_fmt(hi.get('mean_delta_margin'))} | "
                     f"{_fmt(hi.get('verdicts'))} | {_fmt(r['influence'])} | {_fmt(r['flip_levels']) or '-'} |")
        L.append("")

    if rep["screen"]:
        L += ["## Screening: stratified not-PASS rate (lower vs upper half of each range)", "",
              "| controller | parameter | split | n low | rate low | n high | rate high |", "|---|---|---|---|---|---|---|"]
        for s in rep["screen"]["stratified"]:
            L.append(f"| {s['controller']} | {s['param']} | {_fmt(s['split_at'])} | {s['n_low']} | "
                     f"{_fmt(s['fail_rate_low'])} | {s['n_high']} | {_fmt(s['fail_rate_high'])} |")
        L.append("")

    L += ["## Agent decisions", "", "| # | action | policy | runs before | why |", "|---|---|---|---|---|"]
    for i, a in enumerate(rep["actions"], 1):
        L.append(f"| {i} | `{a['action']}` | {a['policy']} | {a['runs_so_far']} | {a['why']} |")

    L += ["", "## Claims and evidence", "",
          "Each claim's numbers are recomputed from the listed runs in `runs.jsonl` by "
          "`python scripts/verify_results.py`.", ""]
    for c in rep["claims"]:
        ev = ", ".join(f"`{e}`" for e in c["evidence"][:12])
        more = f" (+{len(c['evidence']) - 12} more)" if len(c["evidence"]) > 12 else ""
        L += [f"**{c['id']}.** {c['text']}", "",
              "values: `" + json.dumps(c["values"], sort_keys=True) + "`", "",
              f"evidence ({len(c['evidence'])} runs): {ev}{more}", ""]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------------- experiments
def _llm_evidence(stored, records, base_report):
    """Campaigns may reuse a run; a within-point seed cohort may not duplicate it."""
    from .attribution import validate_seeds
    problems, by_id = [], {}
    for record in records:
        validate_record(record)
        if record['id'] in by_id:
            raise ValueError('duplicate LLM/base record identity')
        by_id[record['id']] = record
    for campaign in stored['campaigns']:
        config = campaign.get('config', base_report['config'])
        seeds = validate_seeds(config['seeds'])
        nominal = Scenario.from_dict(campaign.get('nominal', base_report['nominal']))
        identity = campaign.get('simulation_identity')
        if identity is not None:
            if identity != stored['meta'].get('simulation_identity') or identity.get('sim_options') != stored['meta'].get('sim_options'):
                problems.append(f"llm {campaign['name']}: metadata simulation identity/options mismatch")
            ids = campaign['run_ids']
            if len(ids) != len(set(ids)) or len(ids) != campaign['runs_used'] or not set(ids) <= by_id.keys():
                problems.append(f"llm {campaign['name']}: duplicate/incomplete used run cohort")
                continue
            unknown = [i for i in ids if by_id[i].get('simulation_identity') is None]
            if sorted(unknown) != sorted(campaign.get('legacy_run_ids', [])):
                problems.append(f"llm {campaign['name']}: legacy identity status does not match records")
            if unknown and (campaign.get('evidence_integrity') != 'legacy_unknown' or stored['meta'].get('replay_policy') != 'legacy_unknown_allowed'):
                problems.append(f"llm {campaign['name']}: legacy evidence silently upgraded")
            for rid in ids:
                actual = by_id[rid].get('simulation_identity')
                if actual is not None and actual != identity:
                    problems.append(f"llm {campaign['name']}: record simulation identity mismatch")
                if 'sim_options' in by_id[rid] and by_id[rid]['sim_options'] != identity['sim_options']:
                    problems.append(f"llm {campaign['name']}: record options mismatch")
        for boundary in campaign['boundaries']:
            for step in boundary['steps']:
                expected = {nominal.with_(controller=boundary['controller'], seed=seed,
                                         **{boundary['param']: step['value']}).id for seed in seeds}
                ids = step['run_ids']
                if len(ids) != len(set(ids)) or set(ids) != expected or not set(ids) <= by_id.keys():
                    problems.append(f"llm {campaign['name']}: duplicate/incomplete boundary scenario/seed cohort")
    return problems


def verify_experiments(results_dir: Path) -> list[str]:
    """Recompute results/diagnosis and results/llm summaries from their run/log files."""
    from .diagnosis import build_summary
    from .llm_compare import summarize_campaigns

    d = Path(results_dir)
    problems = []
    diag = d / "diagnosis"
    if (diag / "summary.json").exists():
        stored = json.loads((diag / "summary.json").read_text(encoding="utf-8"))
        recs = load_runs(diag / "runs.jsonl")
        seen = set()
        for record in recs:
            try:
                validate_record(record)
                key = (record['config'], record['id'])
                if key in seen:
                    raise ValueError('duplicate diagnosis record identity')
                seen.add(key)
            except (ValueError, KeyError, TypeError) as exc:
                problems.append(f'diagnosis record identity: {exc}')
        if problems:
            return problems
        fresh = build_summary(recs, load_runs(d / "v1" / "runs.jsonl"), stored["compare_ids"], stored["invalid_ids"])
        if {k: v for k, v in stored.items() if k != "meta"} != fresh:
            problems.append("diagnosis/summary.json differs from the summary rebuilt from diagnosis/runs.jsonl")
        for r in recs:
            if r["kpis"]["collisions"] != len(r["log"]["collisions"]):
                problems.append(f"diagnosis run {r['config']}/{r['id']}: collision count differs from the SUMO log")
    llm = d / "llm"
    if (llm / "summary.json").exists():
        prior_problems = len(problems)
        stored = json.loads((llm / "summary.json").read_text(encoding="utf-8"))
        logs = load_runs(llm / "llm_log.jsonl")
        try:
            fresh = summarize_campaigns(stored["campaigns"], logs)
            records = load_runs(d / 'runs.jsonl')
            records += load_runs(llm / 'runs_extra.jsonl') if (llm / 'runs_extra.jsonl').exists() else []
            base = json.loads((d / 'report.json').read_text(encoding='utf-8'))
            problems += _llm_evidence(stored, records, base)
            hashes = stored.get('meta', {}).get('base_files_sha256')
            if hashes is not None:
                actual = {name: hashlib.sha256((d / name).read_text(encoding='utf-8').replace('\r\n', '\n')
                                              .encode('utf-8')).hexdigest() for name in ('report.json', 'runs.jsonl')}
                if hashes != actual:
                    problems.append('llm base file provenance hashes changed')
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(f'llm identity/evidence invalid: {exc}')
            return problems
        if len(problems) > prior_problems:
            return problems
        if fresh["per_campaign"] != stored["per_campaign"] or fresh["totals"] != stored["totals"]:
            problems.append("llm/summary.json differs from the summary rebuilt from llm/llm_log.jsonl")
        runs = {r["id"]: r for r in load_runs(d / "runs.jsonl")}
        runs |= {r["id"]: r for r in load_runs(llm / "runs_extra.jsonl")} if (llm / "runs_extra.jsonl").exists() else {}
        for c in stored["campaigns"]:
            for b in c["boundaries"]:
                for st in b["steps"]:
                    missing = [i for i in st["run_ids"] if i not in runs]
                    if missing:
                        problems.append(f"llm {c['name']} {b['controller']}/{b['param']}: runs {missing[:2]} not on record")
                        continue
                    vs = [criteria.evaluate(runs[i]["kpis"])["verdict"] for i in st["run_ids"]]
                    if vs != st["verdicts"] or majority_fail(vs) != st["failed"]:
                        problems.append(f"llm {c['name']} {b['controller']}/{b['param']} step {st['value']}: verdicts mismatch")
        for e in logs:
            if e["accepted"] != (e["rejection"] is None) or (e["accepted"] and e["used"] != e["parsed"]):
                problems.append(f"llm log {e['campaign']}#{e['step']}: accepted/used inconsistent")
    return problems
