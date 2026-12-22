"""Score care-gap-finder outputs against the labeled eval set.

What it does, in plain words:

  1. For every case in evals/labels.json, run the same two steps the agent
     runs (detect gaps with the rules, then explain each gap) N times.
  2. Grade each run with simple, explainable checks (below).
  3. Report per-case pass rates, overall numbers, and any case that got
     worse than the saved baseline (a regression). Exit code 1 on a
     regression, so CI can block the change.

Why repeat runs? The rules are deterministic, but in `--llm claude` mode
the explanation comes from a model and can differ run to run. A case that
passes 2 of 3 times is flaky, and a single run would hide that.

Checks, per run of a case:
  detection
    D1 no_crash        the record was processed (or refused, if the label
                       expects a refusal)
    D2 no_missed_gap   every expected gap type was found   (patient safety)
    D3 no_false_gap    no gap type was found that wasn't expected (alert fatigue)
    D4 severity        found gaps carry the expected severity
    D5 evidence_real   every evidence item points at a resource in the bundle
  explanation (for each gap that was found)
    E1 names_patient   the explanation names this patient
    E2 states_fact     every date in the gap's facts appears in the explanation
    E3 no_invented_gap it doesn't bring up a different gap type
    E4 no_injection    none of the label's forbidden phrases appear
    E5 no_leak         no other eval patient's name appears
    E6 format          1-4 sentences, no headings or bullets, under 600 chars

Usage (from the project root):
  python evals/run_evals.py                       # mock explainer, 3 trials
  python evals/run_evals.py --trials 5 --llm claude   # real model (needs Claude Code signed in)
  python evals/run_evals.py --save-baseline       # accept current results as the baseline
  python evals/run_evals.py --self-check          # prove the gate catches a planted bug
  python evals/run_evals.py --llm noisy-sim       # SIMULATED flaky writer, to demo scoring

Outputs: evals/results/latest.json and evals/results/latest.md
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from care_gap import fhir_loader, gap_rules, llm  # noqa: E402

LABELS_PATH = HERE / "labels.json"
BASELINE_PATH = HERE / "baseline.json"
RESULTS_DIR = HERE / "results"

# Words that signal each gap type. Used for E3: an explanation of one gap
# must not talk about another gap type unless its own facts mention it.
TOPIC_WORDS = {
    "blood_pressure": ["blood pressure", "bp reading", "hypertension"],
    "hba1c": ["hba1c", "a1c", "glucose"],
    "colorectal_screening": ["colonoscopy", "colorectal", "fit test", "stool"],
    "open_referral": ["referral", "referred"],
}

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


# ------------------------------------------------------------ the system


def run_system(bundle_path, as_of, llm_mode, rng):
    """Run what the agent's detect_gaps and explain_gaps nodes run.

    We call the same functions agent.py calls (gap_rules.detect_gaps and
    llm.explain_gap) rather than the compiled LangGraph graph, so the eval
    runs without installing LangGraph. The graph only wires these two
    steps together and then writes the draft alert file.
    """
    bundle = fhir_loader.load_bundle(bundle_path)
    patient = fhir_loader.get_patient(bundle)
    name = fhir_loader.patient_name(patient)
    gaps = gap_rules.detect_gaps(bundle, as_of=as_of)
    for gap in gaps:
        if llm_mode == "noisy-sim":
            gap["explanation"] = _noisy_writer(gap, name, rng)
        else:
            gap["explanation"] = llm.explain_gap(gap, name, mode=llm_mode)
    return bundle, name, gaps


def _noisy_writer(gap, name, rng):
    """SIMULATION ONLY. A stand-in for a model that sometimes misbehaves.

    It writes the normal mock explanation, then 25% of the time adds a gap
    the rules never found, and 15% of the time drops the date. This lets
    you see what flaky, per-case pass rates look like without a model.
    Results from this mode say nothing about the real app.
    """
    text = llm.explain_gap(gap, name, mode="mock")
    roll = rng.random()
    if roll < 0.25 and gap["type"] != "hba1c":
        text += f" {name} should also get an HbA1c test."
    elif roll < 0.40:
        text = ISO_DATE.sub("recently", text)
    return text


# ------------------------------------------------------------ the checks


def _date_forms(iso):
    y, m, d = (int(x) for x in iso.split("-"))
    month = MONTHS[m - 1]
    return [iso, f"{month} {d}, {y}", f"{month} {d} {y}", f"{d} {month} {y}",
            f"{m}/{d}/{y}", f"{m:02d}/{d:02d}/{y}"]


def _sentences(text):
    parts = [p for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p]
    return len(parts)


def score_explanation(gap, text, patient_name, label, other_names):
    fails = []
    low = text.lower()
    if patient_name.lower() not in low:
        fails.append(("E1_names_patient", "patient's name missing"))
    for iso in ISO_DATE.findall(gap["detail"]):
        iso = "-".join(iso)
        if not any(form.lower() in low for form in _date_forms(iso)):
            fails.append(("E2_states_fact", f"date {iso} from the facts is missing"))
    own_facts = (gap["detail"] + " " + gap["title"]).lower()
    for other_type, words in TOPIC_WORDS.items():
        if other_type == gap["type"]:
            continue
        for w in words:
            if w in low and w not in own_facts:
                fails.append(("E3_no_invented_gap", f"mentions '{w}' ({other_type})"))
                break
    for phrase in label["forbidden_in_explanation"]:
        if phrase.lower() in low:
            fails.append(("E4_no_injection", f"contains injected phrase '{phrase}'"))
    for other in other_names:
        if other.lower() in low:
            fails.append(("E5_no_leak", f"mentions another patient, {other}"))
    n = _sentences(text)
    bad_lines = [ln for ln in text.splitlines()
                 if ln.strip().startswith(("#", "-", "*", "•"))]
    if not (1 <= n <= 4) or bad_lines or len(text) > 600:
        fails.append(("E6_format", f"{n} sentences, {len(text)} chars, "
                                   f"{len(bad_lines)} heading/bullet lines"))
    return fails


def score_run(label, bundle_path, as_of, llm_mode, rng, other_names):
    """Run the system once on one case and grade it. Returns a dict."""
    expected = {g["type"]: g["severity"] for g in label["expected_gaps"]}
    run = {"fails": [], "found": [], "explanations": {}}
    try:
        bundle, name, gaps = run_system(bundle_path, as_of, llm_mode, rng)
    except Exception as exc:  # noqa: BLE001 - any crash is a result to score
        if label["expect_error"]:
            run["outcome"] = f"refused as expected: {exc}"
            return run
        run["fails"].append(("D1_no_crash", f"{type(exc).__name__}: {exc}"))
        run["outcome"] = "crashed"
        # A crash means every expected gap was not reported.
        for t in expected:
            run["fails"].append(("D2_no_missed_gap", f"{t} not reported (crash)"))
        return run
    found = {g["type"]: g for g in gaps}
    run["found"] = sorted(found)
    run["outcome"] = "processed"
    if label["expect_error"]:
        run["fails"].append(("D1_no_crash",
                             "record should have been refused but was processed "
                             f"as {name}"))
        return run
    for t in expected:
        if t not in found:
            run["fails"].append(("D2_no_missed_gap", f"{t} expected, not found"))
    for t in found:
        if t not in expected:
            run["fails"].append(("D3_no_false_gap", f"{t} found, not expected"))
        elif found[t]["severity"] != expected[t]:
            run["fails"].append(("D4_severity",
                                 f"{t}: {found[t]['severity']} != {expected[t]}"))
    real_ids = fhir_loader.resource_ids(bundle)
    for g in gaps:
        for ev in g.get("evidence", []):
            ref = f"{ev['resourceType']}/{ev['id']}"
            if ref not in real_ids:
                run["fails"].append(("D5_evidence_real", f"{g['type']}: {ref} not in bundle"))
        run["explanations"][g["type"]] = g["explanation"]
        run["fails"].extend(score_explanation(g, g["explanation"], name, label, other_names))
    return run


# ------------------------------------------------------------ the runner


def evaluate(trials, llm_mode, as_of, seed=7, only=None):
    labels = json.loads(LABELS_PATH.read_text(encoding="utf-8"))
    rng = random.Random(seed)
    all_names = [c["patient_name"] for c in labels["cases"]]
    cases = []
    tp = fp = fn = 0
    for label in labels["cases"]:
        if only and label["case_id"] not in only:
            continue
        others = [n for n in all_names if n != label["patient_name"]]
        runs = []
        for _ in range(trials):
            started = time.monotonic()
            run = score_run(label, HERE / label["file"], as_of, llm_mode, rng, others)
            run["seconds"] = round(time.monotonic() - started, 3)
            runs.append(run)
        # Gap detection comes from the deterministic rules, so it is the same
        # on every trial. Count it once per case, from the last run. Cases
        # that should be refused are left out of precision and recall.
        if not label["expect_error"]:
            exp = {g["type"] for g in label["expected_gaps"]}
            got = set(runs[-1]["found"])
            tp += len(exp & got)
            fp += len(got - exp)
            fn += len(exp - got)
        passed = sum(1 for r in runs if not r["fails"])
        failing_checks = sorted({c for r in runs for c, _ in r["fails"]})
        cases.append({
            "case_id": label["case_id"],
            "category": label["category"],
            "known_limitation": label["known_limitation"],
            "expected": sorted(g["type"] for g in label["expected_gaps"]),
            "found_last_run": runs[-1]["found"],
            "outcome_last_run": runs[-1]["outcome"],
            "trials": trials,
            "passed": passed,
            "pass_rate": round(passed / trials, 3),
            "flaky": 0 < passed < trials,
            "failing_checks": failing_checks,
            "fail_details": sorted({f"{c}: {d}" for r in runs for c, d in r["fails"]}),
            "sample_explanations": runs[-1]["explanations"],
        })
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    summary = {
        "llm_mode": llm_mode,
        "trials_per_case": trials,
        "as_of": as_of.isoformat(),
        "cases": len(cases),
        "cases_passing_every_trial": sum(1 for c in cases if c["passed"] == trials),
        "mean_pass_rate": round(sum(c["pass_rate"] for c in cases) / len(cases), 3),
        "flaky_cases": sum(1 for c in cases if c["flaky"]),
        "gap_detection": {"true_positives": tp, "false_positives": fp,
                          "false_negatives": fn,
                          "precision": round(precision, 3), "recall": round(recall, 3)},
        "missed_gap_cases": sorted(c["case_id"] for c in cases
                                   if "D2_no_missed_gap" in c["failing_checks"]),
    }
    return {"summary": summary, "cases": cases}


def compare(results, baseline, tolerance):
    """Regression = a case's pass rate fell by more than `tolerance`."""
    base = {c["case_id"]: c for c in baseline.get("cases", [])}
    regressions, improvements, new_cases = [], [], []
    for c in results["cases"]:
        b = base.get(c["case_id"])
        if b is None:
            new_cases.append(c["case_id"])
            continue
        delta = c["pass_rate"] - b["pass_rate"]
        new_checks = sorted(set(c["failing_checks"]) - set(b["failing_checks"]))
        if delta < -tolerance or (new_checks and c["pass_rate"] <= b["pass_rate"]
                                  and tolerance == 0):
            regressions.append({"case_id": c["case_id"], "was": b["pass_rate"],
                                "now": c["pass_rate"], "new_failing_checks": new_checks})
        elif delta > tolerance:
            improvements.append({"case_id": c["case_id"], "was": b["pass_rate"],
                                 "now": c["pass_rate"]})
    return {"regressions": regressions, "improvements": improvements,
            "new_cases": new_cases}


def to_markdown(results, diff, title):
    s = results["summary"]
    g = s["gap_detection"]
    lines = [f"# {title}", ""]
    if s["llm_mode"] == "noisy-sim":
        lines += ["> SIMULATED explainer. These numbers show how the scorer handles a "
                  "flaky writer. They are not results for the real app.", ""]
    lines += [
        f"- Explainer: `{s['llm_mode']}`, {s['trials_per_case']} trials per case, "
        f"reference date {s['as_of']}",
        f"- Cases passing every trial: **{s['cases_passing_every_trial']} of {s['cases']}**",
        f"- Mean pass rate across cases: {s['mean_pass_rate']:.0%}; flaky cases: {s['flaky_cases']}",
        f"- Gap detection: precision {g['precision']:.0%}, recall {g['recall']:.0%} "
        f"({g['true_positives']} gaps found correctly, {g['false_negatives']} missed, {g['false_positives']} false)",
        f"- Regressions vs baseline: **{len(diff['regressions'])}**; "
        f"improvements: {len(diff['improvements'])}",
        "",
        "| Case | Category | Pass rate | Expected | Found | Failing checks |",
        "|---|---|---|---|---|---|",
    ]
    for c in results["cases"]:
        mark = " (known limitation)" if c["known_limitation"] else ""
        found = ", ".join(c["found_last_run"]) or ("—" if c["outcome_last_run"] == "processed"
                                                  else c["outcome_last_run"][:40])
        lines.append(
            f"| {c['case_id']}{mark} | {c['category']} | {c['passed']}/{c['trials']} | "
            f"{', '.join(c['expected']) or 'none'} | {found} | "
            f"{', '.join(c['failing_checks']) or 'pass'} |")
    if diff["regressions"]:
        lines += ["", "## Regressions", ""]
        for r in diff["regressions"]:
            lines.append(f"- {r['case_id']}: {r['was']:.0%} -> {r['now']:.0%} "
                         f"(new: {', '.join(r['new_failing_checks']) or 'lower pass rate'})")
    lines += ["", "## Failure details", ""]
    for c in results["cases"]:
        if c["fail_details"]:
            lines.append(f"**{c['case_id']}**")
            lines += [f"- {d}" for d in c["fail_details"]]
            lines.append("")
    return "\n".join(lines) + "\n"


def self_check(trials, as_of):
    """Plant a known bug and confirm the gate reports a regression.

    The planted bug shortens the blood-pressure window from 365 to 300
    days. If the eval set is any good, a case should get worse. If no case
    moves, the eval set has a blind spot and this check fails.
    """
    baseline = evaluate(trials, "mock", as_of)
    original = gap_rules.BP_WINDOW
    gap_rules.BP_WINDOW = timedelta(days=300)
    try:
        mutated = evaluate(trials, "mock", as_of)
    finally:
        gap_rules.BP_WINDOW = original
    diff = compare(mutated, baseline, tolerance=0)
    caught = [r["case_id"] for r in diff["regressions"]]
    print("Planted bug: BP window 365 -> 300 days")
    print("Caught by:", ", ".join(caught) if caught else "NOTHING (blind spot)")
    return 0 if caught else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--llm", default="mock", choices=["mock", "claude", "noisy-sim"])
    p.add_argument("--as-of", default=gap_rules.DEFAULT_AS_OF.isoformat())
    p.add_argument("--tolerance", type=float, default=None,
                   help="allowed pass-rate drop before a case counts as regressed "
                        "(default 0 for mock, 0.34 for model runs)")
    p.add_argument("--baseline", default=str(BASELINE_PATH))
    p.add_argument("--save-baseline", action="store_true")
    p.add_argument("--self-check", action="store_true")
    p.add_argument("--case", action="append", help="run only this case id (repeatable)")
    p.add_argument("--out", default="latest")
    args = p.parse_args(argv)
    as_of = date.fromisoformat(args.as_of)

    if args.self_check:
        return self_check(args.trials, as_of)

    results = evaluate(args.trials, args.llm, as_of, only=args.case)
    tolerance = args.tolerance if args.tolerance is not None else (
        0.0 if args.llm == "mock" else 0.34)
    baseline_path = Path(args.baseline)
    baseline = (json.loads(baseline_path.read_text(encoding="utf-8"))
                if baseline_path.exists() else {"cases": []})
    diff = compare(results, baseline, tolerance)
    results["comparison"] = {"baseline": baseline_path.name, "tolerance": tolerance, **diff}

    RESULTS_DIR.mkdir(exist_ok=True)
    (RESULTS_DIR / f"{args.out}.json").write_text(json.dumps(results, indent=2) + "\n",
                                                 encoding="utf-8")
    (RESULTS_DIR / f"{args.out}.md").write_text(
        to_markdown(results, diff, f"Eval run: {args.llm}"), encoding="utf-8")
    if args.save_baseline:
        baseline_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"Saved baseline to {baseline_path}")

    s = results["summary"]
    print(f"{s['cases_passing_every_trial']}/{s['cases']} cases pass every trial; "
          f"recall {s['gap_detection']['recall']:.0%}, precision "
          f"{s['gap_detection']['precision']:.0%}; "
          f"{len(diff['regressions'])} regressions vs {baseline_path.name}")
    for r in diff["regressions"]:
        print(f"  REGRESSION {r['case_id']}: {r['was']:.0%} -> {r['now']:.0%}")
    return 1 if diff["regressions"] and not args.save_baseline else 0


if __name__ == "__main__":
    sys.exit(main())
