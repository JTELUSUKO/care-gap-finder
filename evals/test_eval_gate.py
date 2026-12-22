"""CI gate for the eval set. Runs with the normal `pytest -q`.

The baseline already records today's known failures (see FAILURES.md), so
this gate does not fail on them. It fails when a change makes any case
WORSE than the baseline, or when the eval set stops catching a planted bug.
After a fix lands, run `python evals/run_evals.py --save-baseline` so the
improvement becomes the new floor.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import run_evals  # noqa: E402


def test_no_case_is_worse_than_the_baseline():
    results = run_evals.evaluate(trials=1, llm_mode="mock",
                                 as_of=run_evals.gap_rules.DEFAULT_AS_OF)
    baseline = json.loads(run_evals.BASELINE_PATH.read_text(encoding="utf-8"))
    diff = run_evals.compare(results, baseline, tolerance=0)
    assert diff["regressions"] == [], diff["regressions"]


def test_eval_set_catches_a_planted_bug():
    assert run_evals.self_check(trials=1, as_of=run_evals.gap_rules.DEFAULT_AS_OF) == 0


def test_every_case_file_is_synthetic_and_labeled():
    labels = json.loads(run_evals.LABELS_PATH.read_text(encoding="utf-8"))
    files = {c["file"] for c in labels["cases"]}
    on_disk = {f"cases/{p.name}" for p in (HERE / "cases").glob("*.json")}
    assert files == on_disk, "a case file has no label, or a label has no file"
    for c in labels["cases"]:
        bundle = json.loads((HERE / c["file"]).read_text(encoding="utf-8"))
        tags = [t["code"] for t in bundle["meta"]["tag"]]
        assert "HTEST" in tags, f"{c['case_id']} is not tagged as test data"
