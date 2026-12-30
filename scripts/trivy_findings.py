#!/usr/bin/env python3
"""Render and annotate a Trivy JSON result for the vllm-ray image gates.

Usage:
  trivy_findings.py render <result.json>    print every finding to the step log
  trivy_findings.py annotate <result.json>  emit ::error annotations, grouped (max 10 per step)

Secret findings print rule id and path only; the matched text is never read into output.
A missing, unreadable or malformed result file is an error (exit 1), never a pass.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MAX_ANNOTATIONS = 10
MAX_ANNOTATION_CHARS = 3800  # GitHub caps one annotation at 4000 characters.


class ResultError(Exception):
    """The result file cannot be used to decide the gate."""


def load_findings(path: str) -> list[dict[str, str]]:
    """Return every finding in the Trivy JSON file, or raise ResultError."""
    p = Path(path)
    if not p.is_file():
        raise ResultError(
            f"Trivy wrote no result file at {path}: the scan produced no result, "
            "so the gate cannot pass"
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResultError(
            f"Trivy result file {path} is not valid JSON ({exc.__class__.__name__})"
        ) from exc
    if not isinstance(data, dict):
        raise ResultError(f"Trivy result file {path} has an unexpected top-level type")
    results = data.get("Results") or []
    if not isinstance(results, list):
        raise ResultError(f"Trivy result file {path} has a non-list Results field")

    findings: list[dict[str, str]] = []
    for result in results:
        if not isinstance(result, dict):
            raise ResultError(f"Trivy result file {path} has a non-object entry in Results")
        target = str(result.get("Target") or "?")
        for vuln in result.get("Vulnerabilities") or []:
            findings.append(
                {
                    "kind": "vuln",
                    "id": str(vuln.get("VulnerabilityID") or "?"),
                    "package": str(vuln.get("PkgName") or "?"),
                    "installed": str(vuln.get("InstalledVersion") or "?"),
                    "fixed": str(vuln.get("FixedVersion") or "no fix listed"),
                    "severity": str(vuln.get("Severity") or "?"),
                    "path": target,
                }
            )
        for secret in result.get("Secrets") or []:
            # Match (the secret text) is deliberately never copied.
            findings.append(
                {
                    "kind": "secret",
                    "id": str(secret.get("RuleID") or "?"),
                    "path": target,
                    "line": str(secret.get("StartLine") or "?"),
                    "severity": str(secret.get("Severity") or "?"),
                }
            )
        for misconf in result.get("Misconfigurations") or []:
            findings.append(
                {
                    "kind": "misconfig",
                    "id": str(misconf.get("ID") or "?"),
                    "severity": str(misconf.get("Severity") or "?"),
                    "path": target,
                }
            )
    return findings


def describe(f: dict[str, str]) -> str:
    """Return a one-line description of a finding (secrets never include match text)."""
    if f["kind"] == "vuln":
        return (
            f"VULN {f['id']} pkg={f['package']} installed={f['installed']} "
            f"fixed={f['fixed']} severity={f['severity']} path={f['path']}"
        )
    if f["kind"] == "secret":
        return f"SECRET rule={f['id']} path={f['path']} line={f['line']} severity={f['severity']}"
    return f"MISCONFIG {f['id']} severity={f['severity']} path={f['path']}"


def summary(findings: list[dict[str, str]]) -> str:
    """Return the finding totals as a short phrase."""
    counts = {"vuln": 0, "secret": 0, "misconfig": 0}
    for f in findings:
        counts[f["kind"]] += 1
    return (
        f"{len(findings)} findings ({counts['vuln']} vulnerabilities, "
        f"{counts['secret']} secrets, {counts['misconfig']} misconfigurations)"
    )


def escape(text: str) -> str:
    """Escape workflow-command message data: % first, then CR and LF."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def chunk(lines: list[str]) -> list[list[str]]:
    """Group lines so each escaped annotation body stays under the character cap."""
    groups: list[list[str]] = []
    current: list[str] = []
    size = 0
    for line in lines:
        cost = len(escape(line)) + 3  # "%0A" joins lines once escaped
        if current and size + cost > MAX_ANNOTATION_CHARS:
            groups.append(current)
            current, size = [], 0
        current.append(line)
        size += cost
    if current:
        groups.append(current)
    return groups


def render(path: str) -> int:
    """Print every finding to stdout; return 1 when the result file is unusable."""
    try:
        findings = load_findings(path)
    except ResultError as exc:
        print(f"::error::{exc}")
        return 1
    print(f"Trivy result {path}: {summary(findings)}")
    for f in findings:
        print(describe(f))
    return 0


def annotate(path: str) -> int:
    """Emit grouped ::error annotations; return 1 (the gate failed or the file is unusable)."""
    try:
        findings = load_findings(path)
    except ResultError as exc:
        print(f"::error title=Trivy gate::{escape(str(exc))}")
        return 1
    if not findings:
        print(
            "::error title=Trivy gate::Trivy gate failed but its result file lists 0 findings; "
            "read the scan step log for the real error"
        )
        return 1

    groups = chunk([describe(f) for f in findings])
    if len(groups) <= MAX_ANNOTATIONS:
        for i, group in enumerate(groups):
            head = f"Trivy gate: {summary(findings)}. " if i == 0 else ""
            print(f"::error title=Trivy gate::{escape(head + chr(10).join(group))}")
        return 1

    # More groups than annotations allowed: the last slot states what was not shown.
    shown_groups = groups[: MAX_ANNOTATIONS - 1]
    shown = sum(len(g) for g in shown_groups)
    for i, group in enumerate(shown_groups):
        head = f"Trivy gate: {summary(findings)}. " if i == 0 else ""
        print(f"::error title=Trivy gate::{escape(head + chr(10).join(group))}")
    print(
        f"::error title=Trivy gate::Trivy gate: {len(findings)} findings in total; "
        f"{shown} shown in annotations, {len(findings) - shown} not shown. "
        "Every finding is listed in the Print Trivy results step log."
    )
    return 1


def main(argv: list[str]) -> int:
    """Dispatch render or annotate on the command line; return the exit code."""
    if len(argv) != 3 or argv[1] not in {"render", "annotate"}:
        print(__doc__, file=sys.stderr)
        return 2
    action = render if argv[1] == "render" else annotate
    return action(argv[2])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
