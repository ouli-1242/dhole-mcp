#!/usr/bin/env python3
"""Release acceptance: real-network evidence for every search surface.

Unit tests and ``dhole doctor`` do not replace real channel acceptance. A tag may
only ship when every registered keyless engine and every registered vertical
backend has a recent, passing live row written from the SAME source tree:

    python evals/release_acceptance.py record            # all surfaces (network)
    python evals/release_acceptance.py record --only search/baidu vertical:news/gdelt
    python evals/release_acceptance.py check             # no network; exit 1 blocks

The manifest stores only codes, counts, backends and timestamps - never query
results, upstream prose, cookies or local paths. Required actions are derived
from the live registries, so a newly added engine or vertical backend joins the
required set automatically and stays pending until it has real evidence (or a
maintainer waiver with a reason in the manifest's ``waived`` list).

Run ``record`` on the maintainer machine after the network is reachable; a
surface that fails stays pending and blocks ``check`` until it passes, is fixed,
or is explicitly waived with a reason.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

MANIFEST = REPO_ROOT / "evals" / "release_acceptance.json"
WINDOW_DAYS = 7
ENGINE_QUERY = "python asyncio"
ENGINE_TIMEOUT = 30.0
VERTICAL_TIMEOUT = 12.0

#: One probe per vertical backend. A backend missing here is reported as
#: ``no_probe_query`` and stays pending - adding a backend must not silently
#: shrink the acceptance set.
VERTICAL_PROBES = {
    ("news", "gdelt"): "climate change",
    ("news", "bing_news"): "technology",
    ("news", "cn_news"): "AI",
    ("academic", "arxiv"): "Attention Is All You Need",
    ("academic", "crossref"): "Attention Is All You Need",
    ("academic", "openalex"): "Attention Is All You Need",
    ("qa", "stackexchange"): "asyncio.TaskGroup",
    ("code", "github"): "fastapi",
    ("community", "hackernews"): "sqlite",
    ("community", "reddit"): "sqlite",
    ("package", "npm"): "react",
    ("package", "pypi"): "requests",
    ("package", "crates"): "serde",
    ("package", "go"): "github.com/gin-gonic/gin",
    ("package", "rubygems"): "rails",
    ("package", "nuget"): "Newtonsoft.Json",
    ("package", "packagist"): "laravel/framework",
    ("repo", "github_repo"): "ouli-1242/dhole-mcp",
    ("reference", "wikipedia"): "Python (programming language)",
}


def source_digest(root: Path = REPO_ROOT) -> str:
    """Hash the shipped source tree, pyproject and lockfile."""
    digest = hashlib.sha256()
    paths = sorted((root / "src" / "dhole_mcp").rglob("*.py"))
    paths += [root / "pyproject.toml", root / "uv.lock"]
    for path in paths:
        if "__pycache__" in path.parts or not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def required_probes() -> dict[tuple[str, str], dict]:
    """Every live surface the release must prove, derived from the registries."""
    from dhole_mcp import search_metasearch as ms
    from dhole_mcp import search_verticals as sv

    probes: dict[tuple[str, str], dict] = {}
    for name in ms._DHOLE_TO_BACKEND:
        if name in ms._TEXT_ENGINES:
            probes[("search", name)] = {
                "kind": "engine", "engine": name, "query": ENGINE_QUERY}
    for kind, adapters in sv._KIND_ADAPTERS.items():
        for backend, _adapter in adapters:
            probes[(kind, backend)] = {
                "kind": "vertical", "vertical_kind": kind, "backend": backend,
                "query": VERTICAL_PROBES.get((kind, backend), "")}
    return probes


def _row_passes(row: dict, digest: str, now_ts: float) -> bool:
    """A row counts only when it is fresh, from this source tree, and non-empty."""
    if (row.get("source_sha256") != digest
            or row.get("method") != "live"
            or row.get("passed") is not True
            or type(row.get("item_count")) is not int or row["item_count"] <= 0
            or not row.get("backend") or not row.get("os")):
        return False
    try:
        stamp = row.get("at")
        if not isinstance(stamp, str):
            return False
        at = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if at.tzinfo is None:
            return False
        age = now_ts - at.timestamp()
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age <= WINDOW_DAYS * 86400


def validate(data: object, required: set[tuple[str, str]], digest: str, *,
             now: float | None = None) -> list[str]:
    """Return every reason this manifest cannot back a release (empty = ready)."""
    if not isinstance(data, dict):
        return ["Acceptance manifest must be an object"]
    errors: list[str] = []
    if data.get("source_sha256") != digest:
        errors.append("Acceptance belongs to different source code")
    if data.get("release_ready") is not True:
        errors.append("Acceptance is not marked release_ready")
    if data.get("pending") or data.get("additional_required_validation"):
        errors.append("Acceptance still has pending actions or required validation")
    if not isinstance(data.get("results"), list):
        return errors + ["Acceptance results must be a list"]

    waived: set[tuple[str, str]] = set()
    for entry in data.get("waived") or []:
        key = ((entry.get("channel"), entry.get("action"))
               if isinstance(entry, dict) else None)
        if key not in required or not str(entry.get("reason") or "").strip():
            errors.append(f"Invalid waiver: {entry}")
            continue
        waived.add(key)

    now_ts = time.time() if now is None else now
    passed: set[tuple[str, str]] = set()
    for row in data.get("results", []):
        if not isinstance(row, dict):
            errors.append("Acceptance result must be an object")
            continue
        key = (row.get("channel"), row.get("action"))
        if key not in required:
            errors.append(f"Unknown acceptance action: {key}")
            continue
        if _row_passes(row, digest, now_ts):
            passed.add(key)

    errors += [f"Missing real acceptance: {channel}/{action}"
               for channel, action in sorted(required - passed - waived)]
    return errors


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


async def _probe_engine(probe: dict, timeout: float) -> tuple[int, bool, str | None, str]:
    from dhole_mcp.search_engines import multi_search

    name = probe["engine"]
    try:
        results, reports = await asyncio.wait_for(
            multi_search(probe["query"], 6, engines=[name]), timeout=timeout)
    except asyncio.TimeoutError:
        return 0, False, "timeout", name
    except Exception as exc:  # noqa: BLE001 - a probe failure is a row, not a crash
        return 0, False, f"error:{type(exc).__name__}", name
    count = len(results or [])
    if count:
        return count, True, None, name
    report = reports[0] if reports else None
    code = getattr(report, "status", "") if report is not None else ""
    return 0, False, (str(code) or "empty")[:80], name


async def _probe_vertical(probe: dict, timeout: float) -> tuple[int, bool, str | None, str]:
    from dhole_mcp import search_verticals as sv

    kind, backend = probe["vertical_kind"], probe["backend"]
    query = probe.get("query") or ""
    if not query:
        return 0, False, "no_probe_query", backend
    adapter = next(
        (a for b, a in sv._KIND_ADAPTERS.get(kind, ()) if b == backend), None)
    if adapter is None:
        return 0, False, "unknown_backend", backend
    try:
        hits, report = await asyncio.wait_for(
            sv._run_adapter(kind, backend, adapter, query, 5, 0, "us-en", None,
                            timeout, None),
            timeout=timeout + 2.0)
    except asyncio.TimeoutError:
        return 0, False, "timeout", backend
    except Exception as exc:  # noqa: BLE001
        return 0, False, f"error:{type(exc).__name__}", backend
    count = len(hits or [])
    if count:
        return count, True, None, report.backend or backend
    code = getattr(report, "status", "") or "empty"
    return 0, False, str(code)[:80], report.backend or backend


def _select(probes: dict[tuple[str, str], dict],
            only: list[str] | None) -> dict[tuple[str, str], dict]:
    if not only:
        return dict(probes)
    wanted: set[tuple[str, str]] = set()
    for raw in only:
        raw = raw.strip()
        if not raw:
            continue
        if "/" in raw:
            channel, _, action = raw.partition("/")
            key = (channel, action)
            if key not in probes:
                raise SystemExit(f"unknown acceptance action: {raw}")
            wanted.add(key)
        else:
            matches = [k for k in probes if k[1] == raw]
            if not matches:
                raise SystemExit(f"unknown acceptance action: {raw}")
            wanted.update(matches)
    return {key: probes[key] for key in probes if key in wanted}


def _read_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _merge_manifest(old: dict, selected_keys: set[tuple[str, str]],
                    new_rows: list[dict], required: set[tuple[str, str]],
                    digest: str) -> dict:
    """Keep same-source rows outside the rechecked set; recompute pending/ready."""
    same_source = old.get("source_sha256") == digest
    kept_rows = [r for r in old.get("results", [])
                 if isinstance(r, dict)
                 and (r.get("channel"), r.get("action")) not in selected_keys] \
        if same_source else []
    kept_pending = [p for p in old.get("pending", [])
                    if isinstance(p, dict)
                    and (p.get("channel"), p.get("action")) not in selected_keys] \
        if same_source else []
    waived = old.get("waived") if isinstance(old.get("waived"), list) else []
    rows = kept_rows + new_rows
    now_ts = time.time()
    passed_keys = {(r.get("channel"), r.get("action"))
                   for r in rows if isinstance(r, dict)
                   and _row_passes(r, digest, now_ts)}
    waived_keys = {(w.get("channel"), w.get("action"))
                   for w in waived if isinstance(w, dict)}
    pending = [p for p in kept_pending
               if (p.get("channel"), p.get("action"))
               not in passed_keys | waived_keys]
    for row in new_rows:
        key = (row["channel"], row["action"])
        if not row["passed"] and key not in waived_keys:
            pending.append({"channel": row["channel"], "action": row["action"],
                            "reason": row["error"] or "empty"})
    pending_keys = {(p.get("channel"), p.get("action")) for p in pending}
    for channel, action in sorted(required - passed_keys - waived_keys):
        if (channel, action) not in pending_keys:
            pending.append({"channel": channel, "action": action,
                            "reason": "missing or stale"})
    return {
        "source_sha256": digest,
        "release_ready": not pending and required <= passed_keys | waived_keys,
        "pending": sorted(pending, key=lambda p: (
            str(p.get("channel", "")), str(p.get("action", "")))),
        "waived": waived,
        "results": sorted(rows, key=lambda r: (
            str(r.get("channel", "")), str(r.get("action", "")))),
    }


def record(out_path: Path = MANIFEST, only: list[str] | None = None,
           timeout: float | None = None) -> int:
    """Run live probes through the real search layer and write the manifest."""
    home = tempfile.mkdtemp(prefix="dhole_release_acceptance_")
    previous_home = os.environ.get("DHOLE_HOME")
    os.environ["DHOLE_HOME"] = home
    try:
        probes = required_probes()
        selected = _select(probes, only)
        digest = source_digest()
        osname = platform.system()
        engine_timeout = timeout or ENGINE_TIMEOUT
        vertical_timeout = min(timeout or VERTICAL_TIMEOUT, VERTICAL_TIMEOUT)
        old = _read_manifest(out_path)

        async def _run() -> list[dict]:
            rows: list[dict] = []
            for (channel, action), probe in selected.items():
                started = time.monotonic()
                if probe["kind"] == "engine":
                    count, passed, code, backend = await _probe_engine(
                        probe, engine_timeout)
                else:
                    count, passed, code, backend = await _probe_vertical(
                        probe, vertical_timeout)
                row = {
                    "channel": channel, "action": action, "method": "live",
                    "backend": backend, "item_count": int(count),
                    "at": _utc_now(), "os": osname, "source_sha256": digest,
                    "passed": bool(passed), "error": None if passed else code,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                }
                rows.append(row)
                print(f"{channel}/{action}: {'ok' if passed else code} "
                      f"({count} item(s), {row['elapsed_ms']} ms)", flush=True)
            return rows

        new_rows = asyncio.run(_run())
        required = set(probes)
        manifest = _merge_manifest(old, set(selected), new_rows, required, digest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        passed_count = sum(1 for row in manifest["results"]
                           if row.get("passed") is True
                           and (row.get("channel"), row.get("action")) in required)
        print(f"\nrelease_ready: {manifest['release_ready']}  "
              f"passed {passed_count}/{len(required)}  "
              f"pending {len(manifest['pending'])}  -> {out_path}")
        return 0 if manifest["release_ready"] else 1
    finally:
        if previous_home is None:
            os.environ.pop("DHOLE_HOME", None)
        else:
            os.environ["DHOLE_HOME"] = previous_home
        shutil.rmtree(home, ignore_errors=True)


def check(manifest: Path = MANIFEST) -> int:
    probes = required_probes()
    digest = source_digest()
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors = [f"Acceptance manifest unavailable: {exc}"]
    else:
        errors = validate(data, set(probes), digest)
    for error in errors:
        print(error)
    if errors:
        print("Release blocked. Unit tests and doctor do not replace real "
              "channel acceptance.")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    p_check = sub.add_parser("check", help="validate the manifest (no network)")
    p_check.add_argument("--manifest", default=str(MANIFEST))
    p_record = sub.add_parser("record", help="run live probes and write the manifest")
    p_record.add_argument("--manifest", default=str(MANIFEST))
    p_record.add_argument("--only", nargs="+", default=None,
                          help="channel/action or action to recheck; others keep their rows")
    p_record.add_argument("--timeout", type=float, default=None,
                          help="per-probe timeout in seconds")
    ns = parser.parse_args(argv)
    if ns.mode == "check":
        return check(Path(ns.manifest))
    return record(Path(ns.manifest), ns.only, ns.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
