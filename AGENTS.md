# AGENTS.md

## Project and Scope

Python 3.15 application using Playwright, AnyIO, Pydantic v2, PySide6, and [`bot7685-ext`](https://github.com/wyf7685/bot7685-ext). Preserve existing module boundaries and avoid unrelated refactoring.

- `main.py`, `app/__main__.py`: CLI, startup order, and GUI/headless dispatch.
- `app/wplace/`: painting, template diffs, purchases, and page automation; `paint_input/`: painting input modes.
- `app/browser/`: proxies, persistent contexts, Playwright lifecycle, and idle shutdown.
- `app/gui/`: Qt lifecycle, configuration drafts, runtime state, and update UI.
- `app/config.py`, `app/schemas/`: cached configuration and data models; `app/assets/`: injected scripts and bilingual resources.
- `app/update/`, `app/update_helper.py`, `app/version.py`: update validation, activation, rollback, and version protocols.
- `scripts/release.py`, `build.spec`, `updater.spec`: releases and packaging; `tests/`: permanent tests.

WPlace DOM, minified JavaScript, APIs, coordinate projection, timing, and anti-bot behavior are external contracts. Changes require focused tests or concrete smoke evidence. Never paint or purchase with real accounts unless explicitly requested by the user.

## Commands

Run from the repository root. Use `uv`; the project is not installed as a Python package.

```bash
uv sync
uv run prek install
uv run main.py
uv run main.py --no-gui
uv run main.py --version
uv run python scripts/check_resolver.py
uv run poe lint
uv run poe test
uv run poe check
uv run poe build
uv run poe release package --bundle-dir dist/wplace-auto-painter --platform windows-x86_64 --output-dir release
```

- `check` runs lint and tests; `build` runs checks, builds the standalone updater, then builds the onedir application.
- `test` uses pytest-xdist with automatic worker detection capped at four processes. Run `uv run python -m pytest -q tests` for serial debugging.
- The Linux platform is `linux-x86_64`; Linux Qt tests require `libegl1`. CI uses `uv sync --frozen`.
- `scripts/check_resolver.py` runs the live, anonymous resolver check with isolated placeholder configuration and fresh chunks. Each run writes reports and logs under `data/resolver-check/run-*`; it never paints or purchases.
- `.github/workflows/resolver-check.yml` runs daily at 02:17 UTC, on pushes to `master` that change the resolver, probe script, or workflow, and through manual dispatch. Every run installs Chromium and its system dependencies. Failed probes upload only reports, logs, and JS sources for seven days.
- Run `uv run ruff check --fix .` or `uv run ruff format .` only when applying fixes; avoid unrelated formatting.

## Code and Data Conventions

- Ruff: 120 columns, double quotes, spaces, and LF. Add precise type annotations; `ty` checks all platforms, so isolate platform-specific imports.
- Keep identifiers, comments, docstrings, and source text in English. Use `tr()` for GUI text and synchronize keys in `zh_CN` and `en_US`.
- Keep `README.md` and `AGENTS.md` in English. Update `README.md` only when the user explicitly requests it; routine code or documentation synchronization does not authorize README changes.
- Use `pathlib.Path` for filesystem operations and Pydantic v2 for persisted or external structured data. Reuse existing models, exceptions, and lifecycle helpers.
- Use `app.log.logger` / `logger_wrapper` for application logs. Preserve tracebacks and useful context, escape untrusted Loguru markup, and never expose credentials. Preserve configuration `hide_input_in_errors=True` and logging `diagnose=False`.
- Preserve lazy imports that protect startup order and first-paint performance. `--version` must not initialize the GUI or runtime services; keep expensive work off the Qt main thread.
- `data/`, `logs/`, `.local/`, caches, `build/`, `dist/`, and `release/` are runtime or generated data. Never commit credentials, browser profiles, templates, downloaded chunks, or staged updates. Preserve local user data and unrelated changes.
- `data/.config.schema.json` is generated from `Config`; edit the model instead. Update `uv.lock` only when dependency metadata changes, together with `pyproject.toml`.
- Permanent tests belong in `tests/`; root `test*.py` files are ignored scratch scripts. Do not reformat minified injected JavaScript.

## Runtime Contracts

### Concurrency and Painting

- Prefer AnyIO for orchestration. Use raw `asyncio` only for Playwright callbacks, loop identity, and primitives that must be loop-bound.
- Browsers, contexts, pages, task groups, and background operations need explicit owners and cleanup paths. Shield required asynchronous cleanup against cancellation.
- Use the public context managers in `app/browser/manager.py` to preserve per-event-loop Playwright ownership, usage counting, and idle shutdown.
- `setup_paint()` runs one painter per user with staggered starts. A fresh browser context paints a small first batch to absorb the initial Cloudflare challenge. A single-user failure must neither stop other users nor directly mark the entire GUI runtime as failed.
- `CLAIMED_COLORS` acquisition must be atomic and non-blocking; release claims on success, error, and cancellation. Invalidate cached user info after painting or purchasing.
- Preserve selected-area fallback and minimum retry delays; no-op or blocked cycles must not busy-spin.
- Keep `paint_input_mode` models, GUI drafts/options, dispatch, translations, and tests synchronized. Retracing paths may revisit pixels, but charge accounting and submission use the original target pixels.
- `CANVAS_ZOOM` and `CANVAS_PX_PER_PIXEL` are one calibrated contract. Re-measure against the live site if either changes.
- Finish each map-drag segment at its exact target, flush pending animation frames, then hold the pointer still with the left button down for 200–250 ms before release. MapLibre samples rendered movement over 160 ms; post-release waits do not prevent inertial displacement. Release the button on failure and cancellation.
- Keep `Painter.paint_pixels` script data, `app/assets/js/paint_btn.js`, and `WplacePage` console topics synchronized. Batch completion requires `submit-success`, not merely successful individual responses.
- `resolve_js()` returns ordered painter, worker, and season module references plus the latest numeric markdown patch version. Pass that version in `script_data` and initialize `last_seen_patch_version` and `last_shown_patch_version` synchronously before WPlace startup.
- `WplacePage.create()` waits for the paint opener; `PaintPanel.open()` waits for the submit bridge after opening the panel. Bind the bridge to the visible panel-submit control, reuse its node across expanded/minimized layouts, and retain one submission guard per page payload. Scope icon-only Close lookups to the paint panel or opened modal.
- Keep `.local/paint_btn.ts` and `app/assets/js/paint_btn.js` synchronized. Regenerate the asset with `npx esbuild .local/paint_btn.ts --bundle --minify --outfile=app/assets/js/paint_btn.js`.
- Preserve distinct handling for expired tokens, policy blocks, challenges, verification, account timeouts, and generic failures. Purchases run inside the browser context without an explicit `Content-Type` header (see `tests/test_purchase.py`).
- The resolver inspects unstable minified bundles; never assume symbol names are stable.
- `RetryableError` carries a monotonic `retry_at` deadline. The painter handles this generic exception without depending on resolver-specific types, preserves the latest deadline across exception groups, and closes the user context before waiting. Temporary resolver failures must not mark accounts as failed. In mixed exception groups, `PaintFinished` takes precedence over recoverable retries; other `ShouldQuit` exceptions still propagate.
- `ResolveTemporarilyUnavailable` carries the blocked resource and optional HTTP status. Resolver callers share cooldown metadata, never exception objects. During cooldown, skip discovery and downloads; after expiry, the existing semaphore allows one refresh and successful results are shared. Honor `Retry-After` seconds or an aware HTTP date, default to 60 seconds when missing or invalid, and preserve a one-second minimum. HTTP 401/403/429 and any HTTP error carrying a `Retry-After` header defer immediately; network and other HTTP failures defer after bounded retries. Discovery failures use the same cooldown. Structural parsing failures retain `ResolveFailed`; cancellation must not create a cooldown.
- Bound browser dependency-graph evaluation to 30 seconds, including pending fetches and response body reads. Close the discovery context before converting timeouts into shared resolver cooldowns.
- Chunk downloads share a min-heap of `(ready_at, chunk_name, retries)` entries using monotonic deadlines. Initial downloads are immediately eligible. Ordinary failures are requeued immediately with a one-second delay, for up to three retries after the initial attempt. Workers process eligible chunks first and sleep only for the remaining delay when taking a future entry. Exhausted transport/HTTP failures become recoverable resolver errors with the latest exception as their cause; other exhausted errors re-raise unchanged. Cancellation propagates without requeuing. Shield ETag persistence during cancellation so completed downloads retain their cache metadata.
- Treat chunk ETag metadata as disposable cache data. Missing files use an empty cache; read, UTF-8 decoding, JSON parsing, and string-mapping validation failures log a warning with the traceback and continue without cached ETags. Successful downloads rebuild the metadata through the normal save path. Serialization and write failures log a warning with the traceback without changing the download outcome or replacing its exception. Cancellation must propagate.
- Prune ETag metadata and disk files independently against the discovered chunk names. Scan `*/*.js`, matching the resolver's parsing scope, to remove obsolete files even when their ETags are absent or invalid. Never derive deletion paths from ETag keys.

### Templates, Configuration, and GUI

- Template image processing uses the `bot7685-ext` byte interfaces. Selected areas are `(x, y, width, height)`, clipped to template bounds, and rejected when there is no overlap. Painting coordinates, diff pixels, and previews must use the same crop.
- WPlace coordinate endpoints are inclusive: the final coordinate is the origin offset by `(width - 1, height - 1)`. `WplacePixelCoords` is immutable; construct new coordinates through methods such as `offset()`.
- `Config.load()` is cached. Save through `Config.save()` to synchronize configuration, log-level, and proxy caches. Configuration-field changes must update models, GUI drafts/serialization, both locales for visible text, and relevant tests.
- The GUI editor preserves unsaved drafts; painting may start only after successful validation and saving. When exiting or installing an update, cancellation or a failed save must block the operation.
- Qt list and selection changes may emit signals synchronously; preserve model/draft state before mutating widgets. Workers communicate with the GUI through signals and never mutate widgets directly.
- GUI logging captures TRACE and above independently of `Config.log_level`. Pass immutable `LogEntry` objects through Qt signals, preserving ANSI text and numeric severity; do not retain Loguru records or exception objects in GUI history.
- GUI log records carry monotonically increasing per-bridge sequences. Subscribe with `LogBridge.connect_receiver()` on the GUI thread before replay, use locked buffer snapshots, and deduplicate in the viewer. Preserve sequences across sink restarts.
- Clearing a log viewer records `LogBridge.latest_sequence()` as its cutoff and rejects earlier queued records. Pass the real bridge watermark provider through `MainWindow` to `AnsiLogViewer`; the last consumed event alone does not cover pending Qt deliveries.
- The log viewer filters whole records by minimum severity and keeps a 5000-text-block history budget. Evict complete records; keep the newest oversized record under the document's display limit. Clearing logs must discard visible and hidden history; disabling auto-scroll must preserve the scroll position when refiltering.

### Updates and Releases

- Release/package version, tag, commit, platform, executable, and updater protocol must agree. `pyproject.toml` is the version source; tags must be `v<project-version>` and their commits reachable from `master`.
- Downloads require exact size and SHA-256 verification. Extraction must reject traversal, absolute paths, invalid separators, links, non-file tar entries, unsupported formats, and excessive expansion.
- Package manifests manage only top-level application entries, never `data` / `logs` or unmanaged entries. Back up before activation and roll back if launch or readiness fails.
- `app/update_helper.py` builds independently and must not import the main application or third-party libraries. Self-update is frozen-build-only. Review `UPDATER_PROTOCOL` for incompatible protocol or schema changes.
- Use `uv run poe release` for releases. `publish-release` requires `gh`, `curl`, and `GH_TOKEN`; it reuses drafts, rejects already-published releases, and publishes only after every asset passes size, SHA-256, and upload-state verification.
- Release archives use an onedir layout and exclude `data/` and `logs/`. Windows and Linux builds prune Qt modules, plugins, and translations; check the platform-specific exclusion lists in `build.spec` when introducing Qt features or image formats. Linux pruning also removes collected top-level Qt library symlinks and preserves XCB, Wayland, and desktop input-method plugins.

## Verification and Delivery

- For code changes, run the narrowest relevant tests, then `uv run poe check`. For documentation-only changes, verify the corresponding code and commands.
- Keep tests deterministic and isolated from real accounts, credentials, browsers, networks, and GitHub releases. Mock browser, network, and process boundaries.
- Updater changes require success, rollback, and malicious-input coverage in `tests/test_update.py`. GUI changes require actual surface verification; state logic may use offscreen Qt. Packaging changes require both updater and application builds plus a packaged `--version` smoke test.
- Synchronize affected callers, models, GUI, translations, tests, packaging metadata, and documentation, subject to the explicit-request requirement for `README.md`. Use Conventional Commits with a concise Chinese description.
