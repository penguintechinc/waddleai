"""Tests for scripts/trivy_findings.py (renders and annotates Trivy JSON for the vllm-ray gates)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "trivy_findings.py"
_spec = importlib.util.spec_from_file_location("trivy_findings", _SCRIPT)
assert _spec is not None and _spec.loader is not None
tf = importlib.util.module_from_spec(_spec)
sys.modules["trivy_findings"] = tf
_spec.loader.exec_module(tf)

FAKE_MATCH_TEXT = "sentinel-match-text-do-not-print"


def _vuln(i: int, severity: str = "HIGH") -> dict:
    return {
        "VulnerabilityID": f"CVE-2099-{i:05d}",
        "PkgName": f"libfake{i}",
        "InstalledVersion": "1.0.0-1",
        "FixedVersion": "1.0.1-1",
        "Severity": severity,
        "Title": "fabricated",
    }


def _write(tmp_path: Path, data: object, name: str = "trivy.json") -> str:
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return str(path)


def _doc(vulns: list[dict] | None = None, secrets: list[dict] | None = None) -> dict:
    results = []
    if vulns:
        results.append(
            {"Target": "ubuntu (ubuntu 24.04)", "Class": "os-pkgs", "Vulnerabilities": vulns}
        )
    if secrets:
        results.append({"Target": "opt/app/secrets.py", "Class": "secret", "Secrets": secrets})
    return {"SchemaVersion": 2, "Results": results}


def _annotations(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("::error")]


def test_zero_findings_render_reports_zero_and_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty Trivy result renders as zero findings and passes."""
    path = _write(tmp_path, {"SchemaVersion": 2})
    assert tf.main(["x", "render", path]) == 0
    assert "0 findings" in capsys.readouterr().out


def test_zero_findings_annotate_still_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed gate whose file lists nothing still fails loudly."""
    # A gate that failed while its file lists nothing must not be reported as clean.
    path = _write(tmp_path, {"SchemaVersion": 2, "Results": None})
    assert tf.main(["x", "annotate", path]) == 1
    assert "lists 0 findings" in capsys.readouterr().out


def test_one_finding_renders_and_annotates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One vulnerability renders its details and makes one annotation."""
    path = _write(tmp_path, _doc(vulns=[_vuln(1)]))
    assert tf.main(["x", "render", path]) == 0
    out = capsys.readouterr().out
    assert "CVE-2099-00001 pkg=libfake1 installed=1.0.0-1 fixed=1.0.1-1 severity=HIGH" in out
    assert tf.main(["x", "annotate", path]) == 1
    notes = _annotations(capsys.readouterr().out)
    assert len(notes) == 1
    assert "1 findings (1 vulnerabilities, 0 secrets, 0 misconfigurations)" in notes[0]


def test_200_findings_all_in_annotations_under_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """200 findings fit within 10 annotations, each under 4000 characters."""
    path = _write(tmp_path, _doc(vulns=[_vuln(i) for i in range(200)]))
    assert tf.main(["x", "annotate", path]) == 1
    notes = _annotations(capsys.readouterr().out)
    assert 1 <= len(notes) <= tf.MAX_ANNOTATIONS
    assert all(len(n) < 4000 for n in notes)
    joined = "\n".join(notes)
    assert "200 findings" in joined
    assert all(f"CVE-2099-{i:05d}" in joined for i in range(200))


def test_1000_findings_overflow_states_total_and_hidden_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Overflow keeps 10 annotations and states the total and hidden count."""
    path = _write(tmp_path, _doc(vulns=[_vuln(i) for i in range(1000)]))
    assert tf.main(["x", "annotate", path]) == 1
    notes = _annotations(capsys.readouterr().out)
    assert len(notes) == tf.MAX_ANNOTATIONS
    assert all(len(n) < 4000 for n in notes)
    last = notes[-1]
    assert "1000 findings in total" in last
    shown_line = [part for part in last.split(";") if "shown in annotations" in part][0]
    shown = int(shown_line.split("shown in annotations")[0].split()[-1])
    hidden = int(shown_line.split(", ")[1].split()[0])
    assert shown + hidden == 1000
    assert hidden > 0


def test_secret_prints_rule_and_path_never_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Secret findings print rule id and path but never the matched text."""
    secret = {
        "RuleID": "aws-access-key-id",
        "Severity": "CRITICAL",
        "StartLine": 12,
        "Match": FAKE_MATCH_TEXT,
    }
    path = _write(tmp_path, _doc(secrets=[secret]))
    assert tf.main(["x", "render", path]) == 0
    assert tf.main(["x", "annotate", path]) == 1
    out = capsys.readouterr().out
    assert "SECRET rule=aws-access-key-id path=opt/app/secrets.py line=12" in out
    assert FAKE_MATCH_TEXT not in out


def test_missing_file_fails_both_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A missing result file fails both render and annotate."""
    missing = str(tmp_path / "absent.json")
    assert tf.main(["x", "render", missing]) == 1
    assert tf.main(["x", "annotate", missing]) == 1
    assert "wrote no result file" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", json.dumps({"Results": "nope"})])
def test_invalid_json_or_shape_fails(
    tmp_path: Path, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Malformed JSON or a malformed shape fails both modes."""
    path = _write(tmp_path, bad)
    assert tf.main(["x", "render", path]) == 1
    assert tf.main(["x", "annotate", path]) == 1
    assert "::error" in capsys.readouterr().out


def test_message_data_is_escaped() -> None:
    """Percent, CR and LF are escaped in annotation message data."""
    assert tf.escape("100% bad\r\nnext") == "100%25 bad%0D%0Anext"


def test_usage_error_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    """An unknown command exits with usage status 2."""
    assert tf.main(["x", "bogus", "f"]) == 2
