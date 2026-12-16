"""熔断与产出统计只对写下它的那份构建成立；状态落盘不跟符号链接走。"""

from __future__ import annotations

import json
import os
import stat
import time

import pytest

from dhole_mcp import engine_yield
from dhole_mcp import paths
from dhole_mcp import search_metasearch as ms

pytestmark = pytest.mark.smoke


def _write(path, payload) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def _future(seconds: float = 600.0) -> float:
    return time.time() + seconds


def test_a_cooldown_written_by_another_build_is_not_restored(tmp_path):
    path = tmp_path / "circuit_breaker.json"
    _write(path, {"version": engine_yield.STATE_VERSION,
                  "fingerprint": "another-build",
                  "entries": {"yahoo": _future()}})
    ms._load_circuit_state()
    assert ms._BACKEND_HEALTH == {}


def test_a_legacy_flat_circuit_file_is_not_restored(tmp_path):
    path = tmp_path / "circuit_breaker.json"
    _write(path, {"yahoo": _future()})
    ms._load_circuit_state()
    assert ms._BACKEND_HEALTH == {}


def test_a_cooldown_saved_by_this_build_round_trips_with_its_fingerprint():
    ms._BACKEND_HEALTH["yahoo"] = _future()
    ms._save_circuit_state()
    data = json.load(open(ms._circuit_state_file(), encoding="utf-8"))
    assert data["fingerprint"] == engine_yield.state_fingerprint()
    assert data["version"] == engine_yield.STATE_VERSION
    assert list(data["entries"]) == ["yahoo"]

    ms._BACKEND_HEALTH.clear()
    ms._load_circuit_state()
    assert list(ms._BACKEND_HEALTH) == ["yahoo"]


def test_engine_stats_from_another_build_are_dropped(tmp_path):
    path = tmp_path / "engine_stats.json"
    _write(path, {"version": engine_yield.STATE_VERSION,
                  "fingerprint": "another-build",
                  "entries": {"bing": {"status": "ok", "last_nodes": 8, "last": 8}}})
    ms._load_engine_stats()
    assert ms._ENGINE_YIELD == {}


def test_engine_stats_saved_by_this_build_round_trip():
    ms._ENGINE_YIELD["bing"] = {"status": "ok", "last_nodes": 8, "last": 8}
    ms._engine_stats_last_save = 0.0
    ms._save_engine_stats()
    data = json.load(open(ms._engine_stats_file(), encoding="utf-8"))
    assert data["fingerprint"] == engine_yield.state_fingerprint()
    ms._ENGINE_YIELD.clear()
    ms._load_engine_stats()
    assert ms._ENGINE_YIELD["bing"]["last_nodes"] == 8


def test_updater_ignores_state_written_by_another_build(tmp_path, monkeypatch):
    from dhole_mcp import updater

    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    _write(tmp_path / "circuit_breaker.json",
           {"version": engine_yield.STATE_VERSION, "fingerprint": "old-build",
            "entries": {"brave": _future()}})
    _write(tmp_path / "engine_stats.json",
           {"version": engine_yield.STATE_VERSION, "fingerprint": "old-build",
            "entries": {"bing": {"status": "empty", "last_nodes": 8, "last": 0,
                                 "mean": 0, "drift": 2, "zero": 0, "ts": time.time()}}})
    assert updater._engine_cooldowns() == {}
    assert updater._engine_yield_row()[1] == "no data yet (run a search first)"


def test_fingerprint_changes_when_the_version_changes(monkeypatch):
    import dhole_mcp

    original = engine_yield.state_fingerprint()
    monkeypatch.setattr(dhole_mcp, "__version__", "0.0-fingerprint-probe")
    engine_yield.state_fingerprint.cache_clear()
    try:
        assert engine_yield.state_fingerprint() != original
    finally:
        monkeypatch.undo()
        engine_yield.state_fingerprint.cache_clear()
    assert engine_yield.state_fingerprint() == original


def _symlink_or_skip(link, target) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable on this machine: {exc}")


def test_a_symlinked_circuit_file_is_not_followed_on_load(tmp_path):
    real = tmp_path / "real.json"
    _write(real, engine_yield.state_envelope({"yahoo": _future()}))
    link = tmp_path / "circuit_breaker.json"
    _symlink_or_skip(link, real)
    ms._load_circuit_state()
    assert ms._BACKEND_HEALTH == {}


def test_a_symlinked_circuit_file_is_not_overwritten_on_save(tmp_path):
    real = tmp_path / "real.json"
    real.write_text("do not touch", encoding="utf-8")
    link = tmp_path / "circuit_breaker.json"
    _symlink_or_skip(link, real)
    ms._BACKEND_HEALTH["yahoo"] = _future()
    ms._save_circuit_state()
    assert real.read_text(encoding="utf-8") == "do not touch"


def test_a_symlinked_engine_stats_file_is_not_followed_on_load(tmp_path):
    real = tmp_path / "real.json"
    _write(real, engine_yield.state_envelope(
        {"bing": {"status": "ok", "last_nodes": 8, "last": 8}}))
    link = tmp_path / "engine_stats.json"
    _symlink_or_skip(link, real)
    ms._load_engine_stats()
    assert ms._ENGINE_YIELD == {}


def test_replace_retries_a_transient_windows_permission_error(tmp_path, monkeypatch):
    src = tmp_path / "a.tmp"
    dst = tmp_path / "a.json"
    src.write_text("payload", encoding="utf-8")
    real_replace = os.replace
    calls = []

    def flaky_replace(a, b):
        calls.append((a, b))
        if len(calls) < 3:
            raise PermissionError("another process holds the target")
        return real_replace(a, b)

    monkeypatch.setattr(paths.sys, "platform", "win32")
    monkeypatch.setattr(paths.time, "sleep", lambda _s: None)
    monkeypatch.setattr(paths.os, "replace", flaky_replace)
    paths.replace_file(src, dst)
    assert len(calls) == 3
    assert dst.read_text(encoding="utf-8") == "payload"


def test_state_lock_can_be_taken_and_released(tmp_path):
    target = tmp_path / "state.json"
    with paths.file_lock(target):
        assert (tmp_path / "state.json.lock").exists()
    with paths.file_lock(target):
        pass


def test_ensure_no_symlink_path_rejects_a_link_component(tmp_path, monkeypatch):
    target = tmp_path / "home" / "circuit_breaker.json"
    real_lstat = os.lstat

    def fake_lstat(path):
        if os.path.basename(os.fspath(path)) == "home":
            return os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9)
        return real_lstat(path)

    monkeypatch.setattr(paths.os, "lstat", fake_lstat)
    with pytest.raises(paths.PrivatePathError):
        paths.ensure_no_symlink_path(target)


def test_ensure_no_symlink_path_allows_missing_components(tmp_path):
    target = tmp_path / "a" / "b.json"
    assert paths.ensure_no_symlink_path(target) == target
