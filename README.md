# wplace-auto-painter-pw

> [!CAUTION]
>
> This project is not affiliated with [WPlace.live](https://wplace.live/), and its use may violate the site's rules. The developers are not responsible for any account penalties. Use at your own risk.

[![python](https://img.shields.io/badge/python-3.15+-blue?logo=python&logoColor=edb641)](https://www.python.org/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![CodeFactor](https://www.codefactor.io/repository/github/wyf7685/wplace-auto-painter-pw/badge)](https://www.codefactor.io/repository/github/wyf7685/wplace-auto-painter-pw)
![works on my machine](https://img.shields.io/badge/works%20on-my%20machine-green)

Paint on wplace with playwright

## Download

Download the release archive for your platform from [GitHub Releases](https://github.com/wyf7685/wplace-auto-painter-pw/releases) and extract the entire archive. The application uses a PyInstaller `onedir` layout, so copying only the main executable is not supported.

When migrating from the legacy single-file build, extract the new release into the directory containing the old executable. Release archives do not contain `data/` or `logs/`, so existing configuration, templates, and Playwright browser data are preserved. After this one-time manual migration, future releases can be checked, downloaded, and installed from the Update card on the GUI About page.

## Update Requirements

**If you use v0.2.x, install and run v0.3.x before upgrading to v0.4.0 or later.** All v0.2.x releases can update directly to v0.3.x. If the updater no longer offers v0.3.x, download a v0.3.x archive from [GitHub Releases](https://github.com/wyf7685/wplace-auto-painter-pw/releases) and install it manually.

1. Before upgrading from v0.2.x, close the app and back up `data/config.json` and `data/templates/` outside the installation directory. Keep the backup private because the configuration contains account credentials. For a manual update, extract the entire archive into the existing installation directory.
2. Launch v0.3.x. It splits `data/config.json` into `data/global.json` and `data/users.json` and copies legacy templates to UUID filenames. It keeps the original files for rollback. Later edits do not sync back to `config.json`.
3. Check each user's template preview. If a template is missing, select the image again and save the user settings. Complete migration before moving beyond v0.3.x.

Starting with v0.3.0, the packaged app offers one compatible update at a time. After each restart, check **About → Update** again until you reach the latest version.

## Paint Input Modes

Choose a mode for each user through **Paint Input Mode** in the GUI, or set `paint_input_mode` in the user configuration. The default is `click`.

| Configuration value | Painting behavior |
| --- | --- |
| `click` | Move the map and click each pixel individually. |
| `space_drag` | Connect adjacent same-color pixels in input order, starting a new stroke at gaps, color changes, or the stroke radius limit. |
| `space_drag_retrace` | Retrace already covered same-color target pixels to reach remaining targets within the stroke radius. |

Repeated pixels in retracing paths are used only for pointer movement. Charge accounting and submission still use the original target pixels.

## Develop

Before setting up this project, ensure you have the following installed:

- **uv** - A fast Python package installer. See [`astral-sh/uv`](https://github.com/astral-sh/uv)
- **Python 3.15+** - Download from [python.org](https://www.python.org/downloads/) or using `uv`: `uv python install 3.15`

1. Clone the repository:

```bash
git clone https://github.com/wyf7685/wplace-auto-painter-pw.git
cd wplace-auto-painter-pw
```

2. Install dependencies:

```bash
uv sync
uv run prek install
```

3. Run the app:

```bash
uv run main.py
```

## Local Packaging

The build command runs checks, then uses `build.spec` to build the standalone updater before the main application.

```bash
uv run poe build
uv run poe release package --bundle-dir dist/wplace-auto-painter --platform windows-x86_64 --output-dir release
```

For Linux builds, use `linux-x86_64` as the `--platform` value.

## Releases

The version in `pyproject.toml` is the single source of truth. A release is triggered by a matching SemVer tag. CI validates the tag, builds the Windows and Linux `onedir` archives, generates the SHA-256 update manifest, and publishes the GitHub Release only after every asset has been uploaded successfully.

```bash
git tag -a v0.1.0 -m "Release v0.1.0"
git push origin v0.1.0
```

The tag without its leading `v` must exactly match `[project].version`, and the tagged commit must be reachable from `master`.

## See Also

- [samuelscheit/wplace-archive](https://github.com/samuelscheit/wplace-archive): Awesome archive of wplace
- [aihaisi/wplace-auto-painter](https://github.com/aihaisi/wplace-auto-painter): Paint on wplace with opencv. Inspired this project.
