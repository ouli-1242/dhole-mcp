"""发布验收台账：必测集合来自注册表；证据要新、要过、要属于当前源码。"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.smoke
_spec = importlib.util.spec_from_file_location(
    "release_acceptance", REPO / "evals" / "release_acceptance.py")
ra = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ra)

DIGEST = "a" * 64
REQUIRED = {("search", "baidu"), ("vertical", "x")}


def _row(channel="search", action="baidu", *, at=None, passed=True, item_count=1,
         digest=DIGEST, method="live", backend="backend", os_name="Windows",
         error=None):
    return {"channel": channel, "action": action, "method": method,
            "backend": backend, "item_count": item_count,
            "at": at or ra._utc_now(), "os": os_name,
            "source_sha256": digest, "passed": passed, "error": error}


def _manifest(rows, *, waived=(), pending=(), ready=True, digest=DIGEST):
    return {"source_sha256": digest, "release_ready": ready,
            "pending": list(pending), "waived": list(waived),
            "results": list(rows)}


def test_required_probes_cover_every_registered_engine_and_vertical_backend():
    from dhole_mcp import search_metasearch as ms
    from dhole_mcp import search_verticals as sv

    probes = ra.required_probes()
    engines = {("search", n) for n in ms._DHOLE_TO_BACKEND if n in ms._TEXT_ENGINES}
    verticals = {(kind, backend)
                 for kind, adapters in sv._KIND_ADAPTERS.items()
                 for backend, _adapter in adapters}
    assert engines <= set(probes)
    assert verticals <= set(probes)
    assert all(probe["query"] for probe in probes.values())


def test_a_fresh_pass_for_every_required_action_clears_the_release():
    rows = [_row("search", "baidu"), _row("vertical", "x")]
    assert ra.validate(_manifest(rows), REQUIRED, DIGEST) == []


def test_a_manifest_from_different_source_is_rejected():
    other = "b" * 64
    rows = [_row("search", "baidu", digest=other),
            _row("vertical", "x", digest=other)]
    errors = ra.validate(_manifest(rows, digest=other), REQUIRED, DIGEST)
    assert any("different source" in e for e in errors)
    assert any("search/baidu" in e for e in errors)


def test_a_row_older_than_seven_days_does_not_count():
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(days=7, seconds=1)).isoformat()
    fresh = (now - dt.timedelta(days=6)).isoformat()
    rows = [_row("search", "baidu", at=old), _row("vertical", "x", at=fresh)]
    errors = ra.validate(_manifest(rows), REQUIRED, DIGEST, now=now.timestamp())
    assert errors == ["Missing real acceptance: search/baidu"]


def test_a_future_row_does_not_count():
    future = (dt.datetime.now(dt.timezone.utc)
              + dt.timedelta(minutes=5)).isoformat()
    rows = [_row("search", "baidu", at=future), _row("vertical", "x")]
    errors = ra.validate(_manifest(rows), REQUIRED, DIGEST)
    assert "Missing real acceptance: search/baidu" in errors


def test_a_zero_item_row_is_not_a_pass():
    rows = [_row("search", "baidu", item_count=0), _row("vertical", "x")]
    errors = ra.validate(_manifest(rows), REQUIRED, DIGEST)
    assert errors == ["Missing real acceptance: search/baidu"]


def test_a_failed_row_does_not_count_even_if_marked_passed_false():
    rows = [_row("search", "baidu", passed=False, error="timeout"),
            _row("vertical", "x")]
    errors = ra.validate(_manifest(rows), REQUIRED, DIGEST)
    assert errors == ["Missing real acceptance: search/baidu"]


def test_waiver_with_a_reason_covers_an_unpassed_action():
    rows = [_row("search", "baidu")]
    waived = [{"channel": "vertical", "action": "x", "reason": "blocked here"}]
    assert ra.validate(_manifest(rows, waived=waived), REQUIRED, DIGEST) == []


def test_waiver_without_a_reason_is_rejected():
    rows = [_row("search", "baidu")]
    waived = [{"channel": "vertical", "action": "x", "reason": "  "}]
    errors = ra.validate(_manifest(rows, waived=waived), REQUIRED, DIGEST)
    assert any("Invalid waiver" in e for e in errors)
    assert "Missing real acceptance: vertical/x" in errors


def test_unknown_result_or_waiver_key_is_reported():
    rows = [_row("search", "baidu"), _row("vertical", "x"),
            _row("search", "retired")]
    waived = [{"channel": "search", "action": "ghost", "reason": "x"}]
    errors = ra.validate(_manifest(rows, waived=waived), REQUIRED, DIGEST)
    assert any("Unknown acceptance action" in e for e in errors)
    assert any("Invalid waiver" in e for e in errors)


def test_pending_blocks_release():
    rows = [_row("search", "baidu"), _row("vertical", "x")]
    pending = [{"channel": "vertical", "action": "x", "reason": "timeout"}]
    errors = ra.validate(_manifest(rows, pending=pending), REQUIRED, DIGEST)
    assert any("pending" in e for e in errors)


def test_merge_keeps_other_rows_when_rechecking_one_action():
    old = _manifest([_row("search", "baidu")],
                    pending=[{"channel": "vertical", "action": "x",
                              "reason": "timeout"}], ready=False)
    merged = ra._merge_manifest(old, {("vertical", "x")},
                                [_row("vertical", "x")], REQUIRED, DIGEST)
    assert merged["release_ready"] is True
    assert merged["pending"] == []
    assert {(r["channel"], r["action"]) for r in merged["results"]} == REQUIRED
    assert ra.validate(merged, REQUIRED, DIGEST) == []


def test_merge_drops_old_rows_when_the_source_changed():
    old = _manifest([_row("search", "baidu")], digest="b" * 64)
    merged = ra._merge_manifest(old, {("vertical", "x")},
                                [_row("vertical", "x")], REQUIRED, DIGEST)
    assert [(r["channel"], r["action"]) for r in merged["results"]] == [
        ("vertical", "x")]
    assert merged["release_ready"] is False


def test_merge_does_not_mark_release_ready_from_a_stale_row():
    stale_at = (dt.datetime.now(dt.timezone.utc)
                - dt.timedelta(days=8)).isoformat()
    old = _manifest([_row("search", "baidu", at=stale_at)])
    merged = ra._merge_manifest(old, {("vertical", "x")},
                                [_row("vertical", "x")], REQUIRED, DIGEST)
    assert merged["release_ready"] is False
    assert any(p["channel"] == "search" and p["action"] == "baidu"
               for p in merged["pending"])


def test_a_failed_recheck_replaces_the_old_pass_and_reopens_pending():
    old = _manifest([_row("search", "baidu"), _row("vertical", "x")])
    merged = ra._merge_manifest(
        old, {("vertical", "x")},
        [_row("vertical", "x", passed=False, error="timeout")],
        REQUIRED, DIGEST)
    assert merged["release_ready"] is False
    assert merged["pending"] == [{"channel": "vertical", "action": "x",
                                  "reason": "timeout"}]


def test_waived_entries_survive_re_record():
    waived = [{"channel": "vertical", "action": "x", "reason": "blocked here"}]
    old = _manifest([_row("search", "baidu")], waived=waived)
    merged = ra._merge_manifest(
        old, {("vertical", "x")},
        [_row("vertical", "x", passed=False, error="timeout")],
        REQUIRED, DIGEST)
    assert merged["waived"] == waived
    assert merged["pending"] == []
    assert merged["release_ready"] is True


def test_check_command_exits_nonzero_for_a_missing_manifest(tmp_path, capsys):
    assert ra.main(["check", "--manifest", str(tmp_path / "missing.json")]) == 1
    assert "Release blocked" in capsys.readouterr().out


def test_check_command_accepts_a_complete_manifest_for_this_source(tmp_path, capsys):
    probes = ra.required_probes()
    digest = ra.source_digest()
    rows = [_row(channel, action, digest=digest) for channel, action in probes]
    manifest = _manifest(rows, digest=digest)
    path = tmp_path / "acceptance.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert ra.main(["check", "--manifest", str(path)]) == 0
    assert capsys.readouterr().out == ""
