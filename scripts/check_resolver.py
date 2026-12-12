"""Check the live resolver without loading account configuration or submitting pixels."""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def write_report(output_dir: Path, report: dict[str, object]) -> None:
    content = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    output_dir.joinpath("report.json").write_text(content, encoding="utf-8")
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"## Resolver check\n\n```json\n{content}```\n")


def _failure_details(exc: Exception) -> dict[str, object]:
    from app.exception import ResolveTemporarilyUnavailable

    details: dict[str, object] = {"error_type": type(exc).__name__, "error": str(exc)}
    if isinstance(exc, ResolveTemporarilyUnavailable):
        details.update(resource=exc.resource, http_status=exc.status)
    if (cause := exc.__cause__) is not None:
        details.update(cause_type=type(cause).__name__, cause=str(cause))
    return details


async def check(output_dir: Path) -> int:
    from app.log import logger
    from app.utils import flatten_exception_group

    started = time.monotonic()
    report: dict[str, object] = {"status": "failed"}
    exit_code = 1
    chunk_files = iter(())
    try:
        from app.browser import create_playwright_context
        from app.config import Config
        from app.wplace.resolver import iter_chunk_files, resolve_js

        chunk_files = iter_chunk_files(output_dir / "js_chunks")

        # Only browser and proxy settings are consumed; this account is never used.
        config = Config.model_validate(
            {
                "browser": "chromium",
                "proxy": None,
                "users": [
                    {
                        "identifier": "resolver-check",
                        "credentials": {"token": "unused-resolver-check-token"},
                        "template": {
                            "file_id": "unused-resolver-check-template",
                            "coords": {"tlx": 0, "tly": 0, "pxx": 0, "pxy": 0},
                        },
                    }
                ],
            }
        )
        config.save()
        async with create_playwright_context():
            result = await resolve_js()
        report.update(status="passed", modules=result.modules, patch_version=result.patch_version)
        logger.info("Resolver check passed: {}", result)
        exit_code = 0
    except Exception as exc:
        failures = [_failure_details(leaf) for leaf in flatten_exception_group(exc)]
        report.update(failures[0])
        if isinstance(exc, ExceptionGroup):
            report["errors"] = failures
        logger.exception("Resolver check failed: {}: {}", report["error_type"], report["error"])
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        # List only files from this run; never inspect the application's cached chunks.
        report["downloaded_chunks"] = [
            {"path": path.relative_to(output_dir).as_posix(), "size": path.stat().st_size}
            for path in sorted(chunk_files)
        ]
        logger.info("Resolver diagnostics: {}", output_dir)
        await logger.complete()
        write_report(output_dir, report)
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "data" / "resolver-check",
        help="Parent directory for per-run reports, logs, and downloaded chunks",
    )
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    output_dir = Path(tempfile.mkdtemp(prefix="run-", dir=args.output_dir)).resolve()

    import anyio

    from app import const
    from app.browser.const import PLAYWRIGHT_BROWSERS_PATH

    # Initialize the shared browser path before isolating all mutable probe data.
    # These overrides belong to this CLI process and must precede application imports.
    with tempfile.TemporaryDirectory(prefix="wplace-resolver-config-") as temporary:
        const.DATA_DIR = output_dir
        const.LOGS_DIR = output_dir / "logs"
        const.CONFIG_FILE = Path(temporary) / "config.json"
        const.CONFIG_SCHEMA_FILE = Path(temporary) / ".config.schema.json"
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(PLAYWRIGHT_BROWSERS_PATH.resolve())
        return anyio.run(check, output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
