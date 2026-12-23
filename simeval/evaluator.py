"""Evaluators map scenarios to run records. The agent only sees this interface.

``SumoEvaluator`` runs SUMO headless in parallel worker processes and caches by
scenario id; ``FunctionEvaluator`` wraps a pure function (used by tests / mocks).
"""
from __future__ import annotations

import hashlib
import json
import shutil
from copy import deepcopy
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Callable, Iterable

from .scenario import Scenario


def validate_record(record: dict) -> None:
    """An id is meaningful only when it identifies the complete canonical scenario."""
    try:
        scenario = Scenario.from_dict(record['scenario'])
        canonical = scenario.canonical()
        if (record['id'] != scenario.id or
                json.dumps(record['scenario'], sort_keys=True, allow_nan=False) !=
                json.dumps(canonical, sort_keys=True, allow_nan=False)):
            raise ValueError('record id/scenario identity mismatch')
    except (KeyError, TypeError) as exc:
        raise ValueError('invalid record scenario identity') from exc


def simulation_identity(net, options) -> dict:
    """Content identity, not a signed claim that an external simulation occurred."""
    from .runner import SimOptions
    from .sumo_env import sumo_version
    files = ('scenario.py', 'runner.py', 'controller.py', 'network.py', 'kpi.py',
             'criteria.py', 'sumo_env.py', 'evaluator.py', 'diagnosis.py')
    source = {name: hashlib.sha256((Path(__file__).parent / name).read_text(encoding='utf-8')
                                  .replace('\r\n', '\n').encode('utf-8')).hexdigest() for name in files}
    return dict(schema=1, kind='sumo', sim_options=SimOptions(**options).as_dict(),
                network_sha256=hashlib.sha256(Path(net).read_bytes()).hexdigest(),
                sumo_version=sumo_version(), source_sha256=source)


def _compatible(record, identity, options=None, *, allow_legacy=False):
    validate_record(record)
    if options is not None and 'sim_options' in record and record['sim_options'] != options:
        raise ValueError('record simulation options mismatch')
    actual = record.get('simulation_identity')
    if actual is not None:
        if actual != identity:
            raise ValueError('record simulation identity mismatch')
        if actual.get('kind') == 'sumo' and record.get('sim_options') != actual.get('sim_options'):
            raise ValueError('record options disagree with simulation identity')
    elif not allow_legacy:
        raise ValueError('legacy record has no simulation identity; explicit legacy replay is required')
    return actual is not None


def _body_sha256(path: Path) -> str:
    text = Path(path).read_text(encoding="utf-8")
    body = text.split("-->", 1)[1] if "-->" in text else text  # drop config/timestamp header
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _run_one(args: tuple) -> dict:
    """args = (scenario dict, net path, work dir, keep raw[, SimOptions dict])."""
    from .kpi import compute_kpis
    from .runner import DEFAULT_OPTIONS, SimOptions, run_scenario

    sdict, net, work, keep = args[:4]
    opts = SimOptions(**args[4]) if len(args) > 4 and args[4] else DEFAULT_OPTIONS
    identity = simulation_identity(net, opts.as_dict())
    s = Scenario.from_dict(sdict)
    run_dir = Path(work) / s.id
    meta = run_scenario(s, Path(net), run_dir, opts=opts)
    kpis = compute_kpis(run_dir)
    rates = [r for _, r in meta["rates"]]
    rec = {
        "id": s.id,
        "scenario": s.canonical(),
        "kpis": kpis,
        "meter_rate_mean_veh_h": round(sum(rates) / len(rates), 1),
        "tripinfo_sha256": _body_sha256(run_dir / "tripinfo.xml"),
        "wall_s": meta["wall_s"],
        "sim_options": opts.as_dict(),
        "simulation_identity": identity,
    }
    if opts.log_warnings:
        from .diagnosis import summarize

        rec["log"] = summarize((run_dir / "sumo_log.txt").read_text(encoding="utf-8", errors="replace"))
    if not keep:
        shutil.rmtree(run_dir, ignore_errors=True)
    if simulation_identity(net, opts.as_dict()) != identity:
        raise ValueError('simulation inputs changed during execution')
    return rec


class SumoEvaluator:
    def __init__(self, net: Path, work_dir: Path, jobs: int = 4, keep_raw: bool = False,
                 options: dict | None = None):
        self.net, self.work_dir, self.jobs, self.keep_raw = Path(net), Path(work_dir), jobs, keep_raw
        from .runner import SimOptions
        self.options = SimOptions(**(options or {})).as_dict()
        self.identity = simulation_identity(self.net, self.options)
        self.cache: dict[str, dict] = {}
        self.runs_executed = 0
        self._pool: ProcessPoolExecutor | None = None

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown()
            self._pool = None

    def validate_identity(self):
        if simulation_identity(self.net, self.options) != self.identity:
            raise ValueError('simulation identity changed; create a new evaluator')

    def evaluate(self, scenarios: Iterable[Scenario]) -> list[dict]:
        self.validate_identity()
        scenarios = list(scenarios)
        todo = []
        seen = set()
        for s in scenarios:
            if s.id not in self.cache and s.id not in seen:
                todo.append(s)
                seen.add(s.id)
        if todo:
            args = [(s.canonical(), str(self.net), str(self.work_dir), self.keep_raw, self.options) for s in todo]
            if self.jobs <= 1:
                recs = [_run_one(a) for a in args]
            else:
                if self._pool is None:
                    self._pool = ProcessPoolExecutor(max_workers=self.jobs)
                recs = list(self._pool.map(_run_one, args))
            for r in recs:
                _compatible(r, self.identity, self.options)
                self.cache[r["id"]] = r
            self.runs_executed += len(recs)
        for s in scenarios:
            _compatible(self.cache[s.id], self.identity, self.options)
        return [deepcopy(self.cache[s.id]) for s in scenarios]


class FunctionEvaluator:
    """Deterministic stand-in: ``fn(scenario) -> kpis``."""

    def __init__(self, fn: Callable[[Scenario], dict]):
        self.fn = fn
        self.cache: dict[str, dict] = {}
        self.runs_executed = 0
        self.identity = {'schema': 1, 'kind': 'mock'}

    def evaluate(self, scenarios: Iterable[Scenario]) -> list[dict]:
        out = []
        for s in scenarios:
            if s.id not in self.cache:
                self.cache[s.id] = {"id": s.id, "scenario": s.canonical(), "kpis": self.fn(s), "wall_s": 0.0,
                                    "simulation_identity": dict(self.identity)}
                self.runs_executed += 1
            _compatible(self.cache[s.id], self.identity)
            out.append(deepcopy(self.cache[s.id]))
        return out


class ReplayEvaluator:
    """Serves runs already on record (e.g. results/runs.jsonl) and simulates only the rest.

    ``runs_executed`` counts every distinct scenario this campaign asked for, cached or not,
    so budgets mean the same thing as in a fresh campaign; ``simulated`` counts real SUMO runs.
    """

    def __init__(self, records: Iterable[dict], fallback, *, allow_legacy=False):
        self.identity = deepcopy(getattr(fallback, 'identity', None))
        self.options = deepcopy(getattr(fallback, 'options', None))
        self.allow_legacy = allow_legacy
        self.cache: dict[str, dict] = {}
        for record in records:
            proven = _compatible(record, self.identity, self.options, allow_legacy=allow_legacy)
            if record['id'] in self.cache:
                raise ValueError('duplicate record id in replay input')
            copied = deepcopy(record)
            for key in ('eval', 'phase', 'batch'):
                copied.pop(key, None)
            if not proven:
                copied['replay_identity'] = {'status': 'legacy_unknown'}
            self.cache[record['id']] = copied
        self.fallback = fallback
        self.runs_executed = 0
        self.simulated = 0
        self.new_records: list[dict] = []
        self._seen: set[str] = set()

    def evaluate(self, scenarios: Iterable[Scenario]) -> list[dict]:
        scenarios = list(scenarios)
        if hasattr(self.fallback, 'validate_identity'):
            self.fallback.validate_identity()
        if getattr(self.fallback, 'identity', None) != self.identity or getattr(self.fallback, 'options', None) != self.options:
            raise ValueError('fallback simulation identity changed')
        missing, seen = [], set()
        for s in scenarios:
            if s.id not in self.cache and s.id not in seen:
                missing.append(s)
                seen.add(s.id)
        if missing:
            recs = self.fallback.evaluate(missing)
            ids = [r.get('id') for r in recs]
            if len(ids) != len(set(ids)) or set(ids) != {s.id for s in missing}:
                raise ValueError('fallback record cohort differs from requested scenarios')
            for r in recs:
                _compatible(r, self.identity, self.options)
            for r in recs:
                self.cache[r["id"]] = deepcopy(r)
                self.new_records.append(deepcopy(r))
            self.simulated += len(recs)
        for s in scenarios:
            if s.id not in self._seen:
                self._seen.add(s.id)
                self.runs_executed += 1
        for s in scenarios:
            _compatible(self.cache[s.id], self.identity, self.options, allow_legacy=self.allow_legacy)
        return [deepcopy(self.cache[s.id]) for s in scenarios]
