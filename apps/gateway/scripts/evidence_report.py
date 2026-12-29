#!/usr/bin/env python3
"""Run the D2/D3 scenario tests and write the test report (docs/evidence/D3_TEST_REPORT.md).

The report is generated, never edited by hand, so every result in it comes from a real run:
  1. read the scenario catalogue (docs/evidence/scenarios.yaml) and the Lesotho results
     (docs/evidence/lesotho-results.yaml);
  2. run each scenario test and its supporting tests with pytest against the mock Primero API,
     writing a JUnit XML file;
  3. take the steps and the expected result of each scenario from its test's docstring, and the
     actual result from the JUnit file;
  4. write the report with the run date, the code version and the environment.

Run from apps/gateway inside the gateway container (it needs the test database):
  docker compose exec backend python scripts/evidence_report.py --code-version "$(git rev-parse --short HEAD)"

Options:
  --code-version   commit to print in the report (default: git rev-parse, else "unknown")
  --tester         who ran the tests, printed on every scenario (default: "Automated test suite (pytest)")
  --junit FILE     reuse an existing JUnit XML file instead of running the tests
  --out FILE       report path (default docs/evidence/D3_TEST_REPORT.md)
"""

import argparse
import ast
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = ROOT / "docs" / "evidence"
DEFAULT_JUNIT = Path("/tmp/d3-evidence-junit.xml")
MOCK_ENVIRONMENT = "Mock Primero API v2 (in-process), PostgreSQL 16, gateway test settings: evidence level 2"
DEFAULT_TESTER = "Automated test suite (pytest)"
SEVERITIES = ("Critical", "High", "Medium", "Low")
STATUS_TEXT = {"passed": "Passed", "failed": "Failed", "skipped": "Skipped", "missing": "Not run"}


def code_version(given: str | None) -> str:
    if given:
        return given
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True)
        if out.returncode == 0:
            return out.stdout.strip()
    except OSError:
        pass
    return os.environ.get("CODE_VERSION", "unknown")


def node_ids(catalogue: dict) -> list[str]:
    ids = []
    for scenario in catalogue["scenarios"]:
        for node in [scenario["test"], *scenario.get("supporting", [])]:
            if node not in ids:
                ids.append(node)
    return ids


def run_tests(nodes: list[str], junit: Path) -> int:
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={junit}", *nodes]
    print("running", len(nodes), "tests:", " ".join(command[:6]), "...", flush=True)
    return subprocess.run(command, cwd=ROOT).returncode


def junit_results(junit: Path) -> dict[str, dict]:
    """Results keyed by `path::function`; parametrised cases are folded into their function."""
    results: dict[str, dict] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        path = case.get("classname", "").replace(".", "/") + ".py"
        node = f"{path}::{case.get('name', '').split('[')[0]}"
        failure = case.find("failure") if case.find("failure") is not None else case.find("error")
        skipped = case.find("skipped")
        outcome = "failed" if failure is not None else "skipped" if skipped is not None else "passed"
        entry = results.setdefault(node, {"outcome": "passed", "cases": 0, "seconds": 0.0, "message": ""})
        entry["cases"] += 1
        entry["seconds"] += float(case.get("time") or 0)
        if outcome == "failed" or (outcome == "skipped" and entry["outcome"] == "passed"):
            entry["outcome"] = outcome
            detail = failure if failure is not None else skipped
            entry["message"] = (detail.get("message") or "").strip().splitlines()[0][:300] if detail is not None else ""
    return results


def docstrings(nodes: list[str]) -> dict[str, str]:
    found = {}
    for path in {node.split("::")[0] for node in nodes}:
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef):
                found[f"{path}::{fn.name}"] = ast.get_docstring(fn) or ""
    return found


def steps_and_expected(doc: str) -> tuple[str, str, str]:
    """Split a scenario docstring into its Steps, Expected and Note parts."""
    text = " ".join(doc.split())
    steps, _, rest = text.partition("Expected")
    expected, _, note = rest.partition("Note:")
    expected = re.sub(r"^\s*(\(known gap\))?\s*:\s*", "", expected)
    return tuple(sentence(part) for part in (steps.removeprefix("Steps:"), expected, note))


def sentence(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:]


def label(status: str) -> str:
    return status.replace("_", " ")


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render(catalogue, lesotho, results, docs, version, ran_at, tester=DEFAULT_TESTER, defects=()) -> str:
    scenarios = catalogue["scenarios"]
    groups = catalogue["groups"]
    defaults = lesotho.get("defaults", {})
    lesotho_results = lesotho.get("results") or {}

    def mock_outcome(scenario):
        primary = results.get(scenario["test"], {"outcome": "missing"})
        support = [results.get(n, {"outcome": "missing"}) for n in scenario.get("supporting", [])]
        return primary, support

    counts = Counter(mock_outcome(s)[0]["outcome"] for s in scenarios)
    all_nodes = node_ids(catalogue)
    total_cases = sum(results.get(n, {}).get("cases", 0) for n in all_nodes)
    failed_nodes = [n for n in all_nodes if results.get(n, {}).get("outcome") in ("failed", "missing")]
    lesotho_counts = Counter(
        (lesotho_results.get(s["id"]) or {}).get("status", defaults.get("status", "not_run")) for s in scenarios
    )

    lesotho_summary = ", ".join(f"{n} {label(status)}" for status, n in sorted(lesotho_counts.items()))
    out = [
        "# D2/D3 test report: OPENCHS to Primero CPIMS+ gateway",
        "",
        "Generated by `scripts/evidence_report.py` from a real test run. Do not edit by hand: change the",
        "catalogue (`scenarios.yaml`), the tests or the Lesotho results file and run the script again.",
        "",
        "| | |",
        "|---|---|",
        f"| Run date | {ran_at:%Y-%m-%d %H:%M} UTC |",
        f"| Code version | `{version}` |",
        f"| Tester | {cell(tester)} |",
        f"| Environment (mock results) | {MOCK_ENVIRONMENT} |",
        "| Test data | Synthetic only: `docs/evidence/test-data/` (no real child, case, person or system) |",
        f"| Scenarios | {len(scenarios)}: {counts['passed']} passed, {counts['failed']} failed, "
        f"{counts['skipped']} skipped, {counts['missing']} not run (mock) |",
        f"| Tests run for these scenarios | {len(all_nodes)} test functions, {total_cases} test cases |",
        f"| Lesotho (level 3) | {lesotho_summary} |",
        "",
        "**Evidence levels.** Level 2 results come from the mock Primero API, built from the Primero v2.16",
        "source and documentation, with faults injected on purpose. They prove the gateway's behaviour, not",
        "Lesotho's configuration. Level 3 results come from the Lesotho test system and are listed separately",
        "in the Lesotho column and section; a scenario is complete only when both are recorded or the",
        "Lesotho run is shown as simulated only, with its reason.",
        "",
        "## Summary",
        "",
        "| ID | Scenario | Mock (level 2) | Lesotho (level 3) | Covers |",
        "|---|---|---|---|---|",
    ]
    for s in scenarios:
        primary, support = mock_outcome(s)
        ok_support = sum(1 for r in support if r["outcome"] == "passed")
        mock = STATUS_TEXT[primary["outcome"]] + (f" (+{ok_support}/{len(support)} supporting)" if support else "")
        les = (lesotho_results.get(s["id"]) or {}).get("status", defaults.get("status", "not_run"))
        title = s["title"] + (" (known gap)" if s.get("known_gap") else "")
        out.append(f"| {s['id']} | {cell(title)} | {mock} | {label(les)} | {', '.join(s.get('covers', []))} |")

    current = None
    for s in scenarios:
        group = s["id"].split("-")[0]
        if group != current:
            current = group
            out += ["", f"## {groups[group]}"]
        primary, _ = mock_outcome(s)
        steps, expected, note = steps_and_expected(docs.get(s["test"], ""))
        actual = (
            "As expected: every assertion of the expected result held."
            if primary["outcome"] == "passed"
            else f"{STATUS_TEXT[primary['outcome']]}: {primary.get('message') or 'no result recorded'}"
        )
        links = ", ".join(f"[`{name}`](test-data/{name})" for name in s.get("inputs", []))
        inputs = links or s.get("inputs_note", "none")
        les = lesotho_results.get(s["id"]) or {}
        out += [
            "",
            f"### {s['id']}: {s['title']}",
            "",
            "| | |",
            "|---|---|",
            f"| Input data | {inputs} |",
            f"| Steps | {cell(steps)} |",
            f"| Expected | {cell(expected)} |",
            f"| Actual (mock) | {cell(actual)} |",
            f"| Date / code version | {ran_at:%Y-%m-%d} / `{version}` |",
            f"| Tester | {cell(tester)} |",
            "| Environment | Mock Primero (level 2) |",
            f"| Test | `{s['test']}` ({primary.get('seconds', 0):.1f} s) |",
        ]
        if note:
            out.append(f"| Note | {cell(note)} |")
        if s.get("known_gap"):
            out.append(f"| Known gap | {cell(s['known_gap'])} |")
        if s.get("supporting"):
            lines = "<br>".join(
                f"`{n.split('::')[1]}` ({STATUS_TEXT[results.get(n, {'outcome': 'missing'})['outcome']]})"
                for n in s["supporting"]
            )
            out.append(f"| Supporting tests | {lines} |")
        les_status = label(les.get("status", defaults.get("status", "not_run")))
        les_text = les_status + (f": {les.get('actual')}" if les.get("actual") else "")
        reason = les.get("reason") or (defaults.get("reason") if les_status == "not run" else "")
        if reason:
            les_text += f". {' '.join(str(reason).split())}"
        if les.get("date"):
            parts = [str(les["date"])]
            parts += [f"`{les['code_version']}`"] if les.get("code_version") else []
            parts += [str(les[k]) for k in ("tester", "cpims_display_id", "evidence") if les.get(k)]
            les_text += f" ({', '.join(parts)})"
        out.append(f"| Lesotho (level 3) | {cell(les_text)} |")

    out += ["", "## Failed tests and scenarios not tested", ""]
    if failed_nodes:
        out += [f"- `{n}`: {STATUS_TEXT[results.get(n, {'outcome': 'missing'})['outcome']]}" for n in failed_nodes]
    else:
        out.append("- Mock (level 2): none. Every scenario test and every supporting test passed in this run.")
    not_run = [
        s["id"]
        for s in scenarios
        if lesotho_counts
        and (lesotho_results.get(s["id"]) or {}).get("status", defaults.get("status", "not_run")) == "not_run"
    ]
    simulated = [s["id"] for s in scenarios if (lesotho_results.get(s["id"]) or {}).get("status") == "simulated_only"]
    if not_run:
        out.append(
            f"- Lesotho (level 3), not run yet: {', '.join(not_run)}. Reason: "
            f"{' '.join(str(defaults.get('reason', '')).split())}"
        )
    if simulated:
        out.append(f"- Lesotho (level 3), simulated only: {', '.join(simulated)} (reasons in each scenario above).")
    out += ["", "## Defects", ""]
    if defects:
        by_severity = Counter(d["severity"] for d in defects)
        out += [
            "Defects found while producing this evidence. Each has a regression test that fails without its fix.",
            "",
            f"{len(defects)} found: "
            + ", ".join(f"{by_severity[v]} {v}" for v in SEVERITIES if by_severity[v])
            + f"; {sum(1 for d in defects if d['status'] != 'fixed')} open.",
            "",
            "| ID | Defect | Severity | Why this severity | Found by | Fix | Status |",
            "|---|---|---|---|---|---|---|",
        ]
        for d in defects:
            found = "<br>".join(f"`{n}`" for n in d["found_by"])
            fix = d["fix"] if d["status"] == "fixed" else "open"
            fix_text = f"`{fix}`" + (f" ({d['fix_commit']})" if d["status"] == "fixed" else "")
            out.append(
                f"| {d['id']} | {cell(d['title'])} | {d['severity']} | {cell(d['severity_rationale'])} "
                f"| {found} | {cell(fix_text)} | {d['status'].capitalize()} |"
            )
    else:
        out.append("None recorded.")
    out += ["", "## How to repeat this run", "", "See [README.md](README.md) in this folder.", ""]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--code-version")
    parser.add_argument("--tester", default=DEFAULT_TESTER)
    parser.add_argument("--junit", type=Path)
    parser.add_argument("--out", type=Path, default=EVIDENCE / "D3_TEST_REPORT.md")
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "gateway.test_settings")
    catalogue = yaml.safe_load((EVIDENCE / "scenarios.yaml").read_text(encoding="utf-8"))
    lesotho = yaml.safe_load((EVIDENCE / "lesotho-results.yaml").read_text(encoding="utf-8")) or {}
    defects = (yaml.safe_load((EVIDENCE / "defects.yaml").read_text(encoding="utf-8")) or {}).get("defects", [])
    nodes = node_ids(catalogue)
    junit = args.junit
    exit_code = 0
    if junit is None:
        junit = DEFAULT_JUNIT
        exit_code = run_tests(nodes, junit)
    report = render(
        catalogue,
        lesotho,
        junit_results(junit),
        docstrings(nodes),
        code_version(args.code_version),
        datetime.now(UTC),
        args.tester,
        defects,
    )
    args.out.write_text(report, encoding="utf-8", newline="\n")
    print(f"wrote {args.out.relative_to(ROOT)}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
