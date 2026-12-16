"""启动路径：server 导入不拖进 mcp SDK；CLI 丢弃的 content 通道不付 mcp 的导入税。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke
REPO = Path(__file__).resolve().parents[1]


def _run(code: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        capture_output=True, text=True, env=env, timeout=30, cwd=str(REPO))


def test_importing_the_server_does_not_import_the_mcp_sdk():
    proc = _run(
        "import sys; import dhole_mcp.server; "
        "print('MCP' if 'mcp' in sys.modules else 'LIGHT')")
    assert proc.returncode == 0, proc.stderr[-500:]
    assert proc.stdout.strip() == "LIGHT", proc.stdout + proc.stderr


def test_cli_plain_content_blocks_avoid_the_mcp_import_tax():
    code = (
        "import sys; from dhole_mcp import wire; "
        "from dhole_mcp.models import ResponseModel; "
        "m = ResponseModel(status=200, content=['x'], url='https://example.test/'); "
        "ctx = wire.plain_content_blocks(); ctx.__enter__(); "
        "content, payload = wire._wire_result(m); ctx.__exit__(None, None, None); "
        "print(content[0].type, 'mcp' in sys.modules, payload['status'])")
    proc = _run(code)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert proc.stdout.strip() == "text False 200", proc.stdout + proc.stderr
