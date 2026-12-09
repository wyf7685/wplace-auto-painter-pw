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
- Painter retries use monotonic `RetryableError.retry_at` deadlines. Preserve the latest deadline across exception groups and close the user context before waiting. Recoverable errors must not fail accounts; `PaintFinished` takes precedence over them, while other `ShouldQuit` exceptions propagate.
- Share resolver cooldown metadata, not exceptions: skip discovery and downloads until expiry, then refresh once for concurrent callers. Honor `Retry-After` seconds or aware HTTP dates, defaulting to 60 seconds with a one-second minimum. HTTP 401/403/429 and HTTP errors carrying `Retry-After` defer immediately; other transport/HTTP failures defer after bounded retries. Discovery failures share the cooldown; parsing failures retain `ResolveFailed`, and cancellation must not create backoff.
- Limit dependency-graph evaluation, including fetches and body reads, to 30 seconds. Close the discovery context before reporting a timeout.
- Chunk retries must not block ready work: requeue ordinary failures with a one-second delay, at most three retries. Exhausted transport/HTTP errors remain recoverable with the latest failure as cause; other errors propagate. Cancellation must not retry; shield persistence of completed ETags.
- ETag metadata is disposable: warn with traceback on read, validation, serialization, or write failures, preserving download outcomes and cancellation. Successful downloads rebuild invalid metadata. Prune metadata and obsolete `*/*.js` files independently against discovered chunk names; never use ETag keys as deletion paths.

### Templates, Configuration, and GUI

- Template image processing uses the `bot7685-ext` byte interfaces. Selected areas are `(x, y, width, height)`, clipped to template bounds, and rejected when there is no overlap. Painting coordinates, diff pixels, and previews must use the same crop.
- WPlace coordinate endpoints are inclusive: the final coordinate is the origin offset by `(width - 1, height - 1)`. `WplacePixelCoords` is immutable; construct new coordinates through methods such as `offset()`. Use shared `validate_bounds()` for parsed and configured template origins, while leaving internal offset arithmetic unrestricted.
- `Config.load()` is cached. Save through the atomic `Config.save()` path to synchronize configuration, log-level, and proxy caches. Configuration fields are declared in `app/gui/config/fields/registry.py`; the `fields/` package separates shared types, specifications, codecs, model metadata, and typed model proxies. Ordinary fields use shared adapters, raw-draft bindings, serialization, and error routing. Keep model defaults/options, both locales, and relevant tests synchronized.
- Configuration models reject blank tokens and unsafe template IDs in both GUI and headless paths. Preserve nonblank cookie values and validate template IDs as plain file names on every platform before resolving their paths.
- Declare persisted UI fields with typed selectors from `model_proxy()`; resolve metadata only at the registry boundary. Drafts and error routing use model-relative path tuples. Field text keys are `config.fields.<config-path>.<label|help|placeholder>`: user paths start with `users`, nested fields retain every segment, and list indices are omitted. Labels are required in both locales; help and placeholders are optional and use the normal language fallback without exposing missing keys.
- Charge constraints report field-level errors, including the minimum/maximum relationship on `max_paint_charges`. Composite purchase errors retain canonical child paths without discriminator tags; show localized constraint messages and focus the invalid child control when navigating errors.
- Duplicate-identifier issues carry a stable code. Renaming or deleting a conflicted user recomputes pending duplicate issues across users without clearing unrelated validation errors or changing raw drafts; keep inline messages and navigation markers synchronized.
- `ConfigEditSession` owns raw drafts and stable user keys; switching users and checking dirty state must preserve invalid input without parsing or widget mutation. Complex editors return values rather than accessing the containing configuration editor.
- Keep creation defaults separate from existing-user loading: missing required user fields stay empty and block saving until corrected. Derive requiredness from model metadata; only fields with model defaults are filled on load. New users retain generated identifiers and initial coordinates.
- Purchase models require non-negative `retain_droplets` and non-negative or null `target_max`, with `type` discriminating the purchase branch. The UI encodes only an empty target as `None` and preserves zero and raw branch inputs; only `None` is unbounded, while zero stops capacity purchases. Unchanged targets must retain their runtime semantics after GUI save and reload.
- Account snapshots require non-negative charge counts, maxima, cooldowns, droplets, levels, and painted counts. Float counts and levels must be finite; keep fractional values and charge counts above the maximum valid. Timeout timestamps must be timezone-aware and may use any UTC offset.
- Token expiry checks use aware UTC datetimes and Unix-second timestamps. Validate that expiration and issue times are representable, and treat malformed payloads as expired.
- Configuration saves validate every user and image before staging files, restore template backups on commit failure, and retain backups if rollback fails. The GUI owns its save thread; start, exit, and update installation wait for callback completion or explicit discard. Failed saves and cancelled confirmations block the requested operation. Corrupt configuration files remain read-only until reloaded successfully.
- Every `request_save()` result, including early busy/read-error rejection, emits `save_finished` and invokes that request's optional callback. Honor `show_message` on rejection without replacing the active save's thread, snapshot, callback, or editing state.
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
