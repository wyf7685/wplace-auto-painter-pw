import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

PROBE = """
import os
import runpy
import sys
from pathlib import Path

from app import const

root = Path(sys.argv[1])
scenario = sys.argv[2]
const.DATA_DIR = root / "user-data"
const.LOGS_DIR = root / "user-logs"
const.USERS_CONFIG_FILE = const.DATA_DIR / "users.json"
const.DATA_DIR.mkdir()
const.USERS_CONFIG_FILE.write_text("private-account-config", encoding="utf-8")
old_chunks = const.DATA_DIR / "js_chunks" / "chunks"
old_chunks.mkdir(parents=True)
old_chunks.joinpath("stale.js").write_text("stale source", encoding="utf-8")

async def resolve_js():
    from app.config import BrowserType, GlobalConfig, UsersConfig
    from app.browser.const import PLAYWRIGHT_BROWSERS_PATH
    config = GlobalConfig.load()
    assert config.browser is BrowserType.CHROMIUM
    assert config.proxy is None
    assert not UsersConfig.load().users
    assert PLAYWRIGHT_BROWSERS_PATH == root / "user-data" / "playwright-browsers"
    assert not const.DATA_DIR.joinpath("js_chunks", "chunks", "stale.js").exists()
    chunks = const.DATA_DIR / "js_chunks" / "chunks"
    chunks.mkdir(parents=True)
    chunks.joinpath("current.js").write_text("current source", encoding="utf-8")
    if scenario == "parse-failure":
        from app.exception import ResolveFailed
        raise ResolveFailed("service worker wrapper not found")
    if scenario == "download-failure":
        raise OSError("chunk download failed")
    if scenario == "grouped-failure":
        from app.exception import ResolveTemporarilyUnavailable
        from app.wplace.resolver import service
        hidden = chunks.parent / "nodes"
        hidden.mkdir()
        hidden.joinpath("outside.js").write_bytes(b"not a download")
        Path.is_junction = lambda path: path == hidden
        async def fetch():
            try:
                raise OSError("upstream disconnected")
            except OSError as cause:
                blocked = ResolveTemporarilyUnavailable("nodes/blocked.js", status=429, retry_at=200)
                blocked.__cause__ = cause
                raise ExceptionGroup("workers", [ExceptionGroup("nested", [blocked]), ValueError("bad chunk")])
        service._fetch_resolved_js = fetch
        return await real_resolve_js()
    from app.wplace.script_data import ModuleReference, ResolvedJs, ScriptModules, SubmitModules
    return ResolvedJs(
        modules=ScriptModules(
            submit=SubmitModules(
                painter=ModuleReference(export_name="p", module_path="https://wplace.live/p.js"),
                worker=ModuleReference(export_name="w", module_path="https://wplace.live/w.js"),
                season=ModuleReference(export_name="s", module_path="https://wplace.live/s.js"),
            ),
            map_state=ModuleReference(export_name="m", module_path="https://wplace.live/m.js"),
        ),
        patch_version="1.10.0",
        build_version="1700000000123",
    )

script = runpy.run_path(str(Path.cwd() / "scripts" / "check_resolver.py"))
check = script["check"]
async def probe(output_dir):
    global real_resolve_js
    from app.wplace import resolver
    real_resolve_js = resolver.resolve_js
    resolver.resolve_js = resolve_js
    return await check(output_dir)

script["main"].__globals__["check"] = probe
sys.argv = ["check_resolver.py", "--output-dir", str(root / "diagnostics")]
raise SystemExit(script["main"]())
"""


@pytest.mark.parametrize(
    ("scenario", "exit_code", "error_type"),
    [
        ("success", 0, None),
        ("parse-failure", 1, "ResolveFailed"),
        ("download-failure", 1, "OSError"),
        ("grouped-failure", 1, "ResolveTemporarilyUnavailable"),
    ],
)
def test_resolver_check_isolates_accounts_and_preserves_diagnostics(
    tmp_path: Path, scenario: str, exit_code: int, error_type: str | None
) -> None:
    summary_path = tmp_path / "summary.md"
    process = subprocess.run(  # noqa: S603 - Fixed interpreter and probe source; no shell or external input.
        [sys.executable, "-c", PROBE, str(tmp_path), scenario],
        cwd=ROOT,
        env=dict(os.environ, GITHUB_STEP_SUMMARY=str(summary_path)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert process.returncode == exit_code, process.stdout + process.stderr
    assert tmp_path.joinpath("user-data", "users.json").read_text("utf-8") == "private-account-config"
    assert tmp_path.joinpath("user-data", "js_chunks", "chunks", "stale.js").read_text("utf-8") == "stale source"
    assert not tmp_path.joinpath("user-logs").exists()
    [run_dir] = tmp_path.joinpath("diagnostics").glob("run-*")
    report = json.loads(run_dir.joinpath("report.json").read_text("utf-8"))
    assert report["status"] == ("passed" if exit_code == 0 else "failed")
    assert report["downloaded_chunks"] == [{"path": "js_chunks/chunks/current.js", "size": 14}]
    assert report["elapsed_seconds"] >= 0
    assert run_dir.joinpath("js_chunks", "chunks", "current.js").read_text("utf-8") == "current source"
    assert not run_dir.joinpath("users.json").exists()
    assert not run_dir.joinpath("global.json").exists()
    summary = summary_path.read_text("utf-8")
    assert json.loads(summary.split("```json\n")[1].split("```")[0]) == report
    if scenario == "grouped-failure":
        assert report["resource"] == "nodes/blocked.js"
        assert report["http_status"] == 429
        assert report["cause_type"] == "OSError"
        assert report["cause"] == "upstream disconnected"
        assert "nodes/blocked.js (HTTP 429)" in report["error"]
        assert report["errors"][1] == {"error_type": "ValueError", "error": "bad chunk"}
    log_content = "".join(path.read_text("utf-8") for path in run_dir.joinpath("logs").glob("*.log"))
    assert "Resolver diagnostics:" in log_content
    if error_type is None:
        assert report["patch_version"] == "1.10.0"
        assert report["build_version"] == "1700000000123"
        assert report["modules"] == [[name, f"https://wplace.live/{name}.js"] for name in ("p", "w", "s", "m")]
    else:
        assert report["error_type"] == error_type
        assert "modules" not in report
        assert "Traceback" in log_content
        assert report["error"] in log_content
