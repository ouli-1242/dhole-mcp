"""无 VPN 场景的搜索延迟与覆盖护栏：软截止必须真的到点醒、被 preempt 的引擎
线程不能拖住 CLI 进程、缺模型不白等重排器、Go 代理与国内新闻 RSS 有可达回退。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dhole_mcp import search as search_mod
from dhole_mcp import search_metasearch as ms
from dhole_mcp import search_verticals as sv

pytestmark = pytest.mark.smoke
REPO = Path(__file__).resolve().parents[1]


def _fake_engine(name: str, delay: float, count: int):
    class _Fake:
        disabled = False

        def __init__(self, **kwargs):
            pass

        def search(self, *args, **kwargs):
            time.sleep(delay)
            return [SimpleNamespace(title=f"{name}-{i}",
                                    href=f"https://{name}.test/{i}", body="b")
                    for i in range(count)]

    _Fake.name = name
    return _Fake


@pytest.mark.asyncio
async def test_soft_deadline_preempts_a_slow_engine_without_another_completion(monkeypatch):
    monkeypatch.setitem(ms._TEXT_ENGINES, "bing", _fake_engine("bing", 0.0, 10))
    monkeypatch.setitem(ms._TEXT_ENGINES, "yandex", _fake_engine("yandex", 5.0, 14))
    monkeypatch.setattr(ms, "_get_search_proxy", lambda: None)
    monkeypatch.setattr(ms, "_BACKEND_HEALTH", {})
    monkeypatch.setattr(ms, "_SOFT_DEADLINE", 0.05)
    monkeypatch.setattr(ms, "_LONE_FAMILY_GRACE", 0.05)

    started = time.monotonic()
    results, status = await ms.metasearch("transformer 注意力", 6,
                                          engines=["bing", "yandex"])
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"search waited {elapsed:.1f}s for the slow engine"
    assert status["yandex"] == "preempted", status
    assert results


def test_a_preempted_engine_thread_does_not_hold_the_process_open():
    script = r"""
import asyncio, os, tempfile, time
os.environ["DHOLE_HOME"] = tempfile.mkdtemp(prefix="dhole_daemon_probe_")
from types import SimpleNamespace
from dhole_mcp import search_metasearch as m

def fake(name, delay, count):
    class _Fake:
        disabled = False
        def __init__(self, **kwargs):
            pass
        def search(self, *args, **kwargs):
            time.sleep(delay)
            return [SimpleNamespace(title=f"{name}-{i}",
                                    href=f"https://{name}.test/{i}", body="b")
                    for i in range(count)]
    _Fake.name = name
    return _Fake

m._TEXT_ENGINES["bing"] = fake("bing", 0.0, 10)
m._TEXT_ENGINES["yandex"] = fake("yandex", 60.0, 14)
m._get_search_proxy = lambda: None
m._BACKEND_HEALTH = {}
m._SOFT_DEADLINE = 0.0
m._LONE_FAMILY_GRACE = 0.05

async def main():
    started = time.monotonic()
    results, status = await m.metasearch("transformer 注意力", 6,
                                         engines=["bing", "yandex"])
    print(status.get("yandex"), len(results),
          round(time.monotonic() - started, 2), flush=True)

asyncio.run(main())
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        capture_output=True, text=True, env=env, timeout=15, cwd=str(REPO))
    elapsed = time.monotonic() - started

    assert proc.returncode == 0, proc.stderr[-800:]
    assert "preempted" in proc.stdout, proc.stdout
    assert elapsed < 10, f"process waited {elapsed:.1f}s for a preempted engine"


@pytest.mark.asyncio
async def test_a_missing_model_does_not_cost_the_rerank_warm_wait(monkeypatch):
    started = asyncio.Event()

    async def slow_ensure(*args, **kwargs):
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(search_mod, "ensure_reranker", slow_ensure)
    monkeypatch.setattr(search_mod, "RERANK_WARM_WAIT_S", 5.0)
    monkeypatch.setattr(search_mod, "model_present", lambda: False)
    search_mod._RERANK_WARM = None
    task = search_mod._rerank_warm_task()
    await asyncio.wait_for(started.wait(), 5)
    try:
        at = time.monotonic()
        warmed = await search_mod._warm_reranker_within_budget(task)
        elapsed = time.monotonic() - at
        assert warmed is False
        assert elapsed < 0.5, f"cold search waited {elapsed:.1f}s for the model"
        assert not task.done()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        search_mod._RERANK_WARM = None


@pytest.mark.asyncio
async def test_go_falls_back_to_a_reachable_proxy_when_the_first_is_down():
    body = json.dumps({"Version": "v1.10.0",
                       "Time": "2025-05-01T00:00:00Z"}).encode()
    calls: list[str] = []

    async def fetch(url, headers, timeout):
        calls.append(url)
        if "proxy.golang.org" in url:
            return 503, b""
        if "goproxy.cn" in url:
            return 200, body
        raise AssertionError(f"unexpected URL: {url}")

    hits, report = await sv._run_adapter(
        "package", "go", sv._search_go, "github.com/gin-gonic/gin",
        3, 0, "us-en", None, 8.0, fetch)

    assert report.status == "ok" and report.backend == "go"
    assert hits[0].title == "github.com/gin-gonic/gin (Go)"
    assert any("proxy.golang.org" in url for url in calls)
    assert any("goproxy.cn" in url for url in calls)


@pytest.mark.asyncio
async def test_go_races_public_proxies_so_a_blocked_one_does_not_wait_out_the_budget(monkeypatch):
    body = json.dumps({"Version": "v1.10.0",
                       "Time": "2025-05-01T00:00:00Z"}).encode()

    async def fake_http_get(url, headers, timeout):
        if "goproxy.cn" in url:
            return 200, body
        await asyncio.sleep(60)

    monkeypatch.setattr(sv, "_http_get", fake_http_get)
    started = time.monotonic()
    hits, report = await sv._run_adapter(
        "package", "go", sv._search_go, "github.com/gin-gonic/gin",
        3, 0, "us-en", None, 8.0, None)
    elapsed = time.monotonic() - started

    assert report.status == "ok" and hits
    assert elapsed < 1.0, f"race waited {elapsed:.1f}s for a blocked proxy"


@pytest.mark.asyncio
async def test_vertical_http_can_cap_connect_time_without_shrinking_read_timeout(monkeypatch):
    seen: dict = {}

    class _Resp:
        status_code = 200
        content = b"ok"

    class _Client:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return _Resp()

    monkeypatch.setattr(sv.httpx, "AsyncClient", _Client)
    status, body = await sv._http_get(
        "https://example.test/x", {}, 8.0,
        connect_timeout=sv._GDELT_CONNECT_TIMEOUT)

    assert (status, body) == (200, b"ok")
    timeout = seen["timeout"]
    assert timeout.connect <= sv._GDELT_CONNECT_TIMEOUT
    assert timeout.read == 8.0

    await sv._http_get("https://example.test/x", {}, 8.0)
    assert seen["timeout"] == 8.0, "默认路径仍用完整连接预算"


@pytest.mark.asyncio
async def test_cn_news_filters_recent_feed_items_by_the_query():
    feed = b"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
      <item><title>AI chip release</title><link>https://news.example.test/ai</link>
      <description>New AI chip announced.</description>
      <pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate></item>
      <item><title>Cooking recipe</title><link>https://news.example.test/cook</link>
      <description>Not technology news.</description>
      <pubDate>Tue, 15 Dec 2026 08:00:00 GMT</pubDate></item>
    </channel></rss>"""
    calls: list[str] = []

    async def fetch(url, headers, timeout):
        calls.append(url)
        return 200, feed

    hits, report = await sv._run_adapter(
        "news", "cn_news", sv._search_cn_news, "AI", 5, 0, "cn-zh", None, 8.0, fetch)

    assert report.status == "ok" and report.backend == "cn_news"
    assert [hit.title for hit in hits] == ["AI chip release"]
    assert hits[0].url == "https://news.example.test/ai"
    assert hits[0].published == "2026-12-16"
    assert len(calls) == len(sv._CN_NEWS_FEEDS)
