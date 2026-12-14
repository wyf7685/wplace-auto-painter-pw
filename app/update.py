import contextlib
import re
from typing import IO, Any, Literal, NamedTuple
lazy import hashlib
lazy import os
lazy import platform
lazy import shutil
lazy import stat
lazy import subprocess
lazy import sys
lazy import tarfile
lazy import tempfile
lazy import uuid
lazy import zipfile
lazy from collections.abc import Callable, Generator
lazy from pathlib import Path, PurePosixPath, PureWindowsPath
lazy from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
lazy import httpx2
lazy from packaging.version import InvalidVersion, Version

lazy import app.const as _c
lazy from app.config import GlobalConfig, migration_complete, write_document
lazy from app.const import IS_FROZEN, assets
lazy from app.utils import subprocess_options
lazy from app.version import UNKNOWN_VERSION, BuildInfo, get_build_info

_WIN_RES = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)
STABLE_VERSION = r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$"
API_VERSION, MANIFEST_ASSET_NAME, MAX_METADATA_BYTES = "2026-03-10", "update-manifest.json", 4 * 1024 * 1024
CHUNK_SIZE, MAX_UNPACKED_SIZE, MAX_EXPANSION_RATIO = 1024 * 1024, 2 * 1024 * 1024 * 1024, 12
TRUSTED_GITHUB_HOSTS = frozenset(
    {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
)


def is_safe_filename_segment(seg: str) -> bool:
    if not seg or seg in {".", ".."} or seg.rstrip(" .") != seg or _WIN_RES.match(seg):
        return False
    return not any(c in "/\\:" or ord(c) < 0x20 for c in seg) and Path(seg).name == PureWindowsPath(seg).name == seg


class UpdateError(Exception): ...


class UpdateProtocolError(UpdateError): ...


class UpdatePathError(UpdateError): ...


class MigrationPendingError(UpdateError): ...


class _Model(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class ReleaseAssetSpec(_Model):
    name: str = Field(min_length=1)
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_name(self) -> ReleaseAssetSpec:
        if not is_safe_filename_segment(self.name):
            raise ValueError(f"Unsafe release asset name: {self.name!r}")
        return self


class ReleaseCompatibility(_Model):
    version: str = Field(pattern=STABLE_VERSION)
    min_upgrade_version: str = Field(pattern=STABLE_VERSION)

    @model_validator(mode="after")
    def validate_range(self) -> ReleaseCompatibility:
        if Version(self.min_upgrade_version) > Version(self.version):
            raise ValueError("Minimum upgrade version exceeds release version")
        return self

    def accepts(self, local: Version) -> bool:
        return Version(self.min_upgrade_version) <= local < Version(self.version)


class UpdateManifest(ReleaseCompatibility):
    schema_version: Literal[1]
    compatible_releases: list[ReleaseCompatibility]
    tag: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    updater_protocol: int = Field(ge=1)
    assets: dict[str, ReleaseAssetSpec]

    @model_validator(mode="after")
    def validate_version_tag(self) -> UpdateManifest:
        if self.tag != f"v{self.version}":
            raise ValueError("Release tag does not match version")
        for p, b in zip((self, *self.compatible_releases), self.compatible_releases, strict=False):
            if not p.accepts(Version(b.version)) or Version(b.min_upgrade_version) >= Version(p.min_upgrade_version):
                raise ValueError("Invalid upgrade chain")
        return self


class PackageManifest(_Model):
    schema_version: Literal[1]
    version: str
    tag: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    updater_protocol: int = Field(ge=1)
    executable: str
    managed_entries: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_package(self) -> PackageManifest:
        self.managed_entries = list(dict.fromkeys(self.managed_entries))
        if any(e.lower() in {"data", "logs"} or not is_safe_filename_segment(e) for e in self.managed_entries):
            raise ValueError("Unsafe managed entry")
        if Version(self.version) and (self.tag != f"v{self.version}" or self.executable not in self.managed_entries):
            raise ValueError("Invalid package metadata")
        return self


class GitHubReleaseAsset(_Model):
    name: str
    browser_download_url: str
    size: int = Field(ge=0)
    state: str


class GitHubRelease(_Model):
    tag_name: str
    html_url: str
    draft: bool
    prerelease: bool
    body: str | None = None
    assets: list[GitHubReleaseAsset]


class UpdateInfo(NamedTuple):
    manifest: UpdateManifest
    asset: ReleaseAssetSpec
    asset_url: str
    release_url: str
    release_notes: str
    latest_version: str


class PreparedUpdate(NamedTuple):
    info: UpdateInfo
    archive_path: Path
    payload_dir: Path
    package_manifest: PackageManifest


def current_platform_key() -> str:
    os_n = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if not os_n or not arch:
        raise UpdateError(f"Unsupported update platform: {sys.platform}/{platform.machine()}")
    return f"{os_n}-{arch}"


def _https(url: str, label: str) -> str:
    if (p := urlsplit(url)).scheme.lower() != "https" or not p.hostname:
        raise UpdateError(f"Insecure or invalid {label} URL: {url!r}")
    return url


def _read_bounded(client: httpx2.Client, url: str, *, limit: int = MAX_METADATA_BYTES) -> bytes:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        chunks, tot = [], 0
        for c in resp.iter_bytes():
            if (tot := tot + len(c)) > limit:
                raise UpdateError(f"Update metadata response exceeded {limit} bytes")
            chunks.append(c)
        return b"".join(chunks)


def select_update_target(local: Version, manifest: UpdateManifest) -> ReleaseCompatibility | None:
    if local >= Version(manifest.version):
        return None
    if (hit := next((c for c in (manifest, *manifest.compatible_releases) if c.accepts(local)), None)) is None:
        raise UpdatePathError(f"No upgrade path from {local} to {manifest.version}")
    return hit


def validate_target(local: BuildInfo, manifest: UpdateManifest) -> None:
    if not manifest.accepts(Version(local.version)):
        raise UpdatePathError(f"Cannot upgrade directly from {local.version} to {manifest.version}")
    if manifest.updater_protocol > local.updater_protocol:
        raise UpdateProtocolError(f"Release requires updater protocol {manifest.updater_protocol}")


class ReleaseClient:
    def __init__(self, *, proxy: str | None = None, allowed_hosts: frozenset[str] = TRUSTED_GITHUB_HOSTS) -> None:
        self._proxy, self._allowed_hosts = proxy, allowed_hosts

    def _redir(self, response: httpx2.Response) -> None:
        if response.has_redirect_location:
            t = response.request.url.join(response.headers.get("Location", ""))
            if t.scheme.lower() != "https" or (t.host or "").lower() not in self._allowed_hosts:
                raise UpdateError(f"Refusing untrusted update redirect URL: {t}")

    def _client(self) -> httpx2.Client:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION, "User-Agent": _c.APP_NAME}
        kw: dict[str, Any] = {"proxy": self._proxy, "follow_redirects": True, "headers": h}
        return httpx2.Client(**kw, timeout=httpx2.Timeout(30.0, connect=10.0), event_hooks={"response": [self._redir]})

    @staticmethod
    def _fetch_rel(client: httpx2.Client, ep: str) -> tuple[GitHubRelease, UpdateManifest]:
        rel = GitHubRelease.model_validate_json(_read_bounded(client, f"{_c.REPOSITORY_API_URL}/releases/{ep}"))
        if rel.draft or rel.prerelease or not _https(rel.html_url, "release page"):
            raise UpdateError("Release is not a stable published release")
        ma = next((a for a in rel.assets if a.name == MANIFEST_ASSET_NAME), None)
        if ma is None or ma.state != "uploaded" or ma.size > MAX_METADATA_BYTES:
            raise UpdateError("Release update manifest is missing or oversized")
        m = UpdateManifest.model_validate_json(_read_bounded(client, _https(ma.browser_download_url, "manifest")))
        if m.tag != rel.tag_name:
            raise UpdateError("Release tag does not match update manifest")
        return rel, m

    def check(self, local: BuildInfo) -> UpdateInfo | None:
        try:
            inst = Version(local.version)
        except InvalidVersion as exc:
            raise UpdateError(f"Invalid local version: {local.version}") from exc
        with self._client() as client:
            rel, m = self._fetch_rel(client, "latest")
            if (target := select_update_target(inst, m)) is None:
                return None
            if target.version != (lat := m.version):
                rel, m = self._fetch_rel(client, f"tags/v{target.version}")
                if (m.version, m.min_upgrade_version) != (target.version, target.min_upgrade_version):
                    raise UpdateError("Release does not match the upgrade index")
        validate_target(local, m)
        if (spec := m.assets.get(pk := current_platform_key())) is None:
            raise UpdateError(f"Release does not contain an asset for {pk}")
        ra = next((a for a in rel.assets if a.name == spec.name), None)
        if ra is None or ra.state != "uploaded" or ra.size != spec.size:
            raise UpdateError(f"Release asset missing or size mismatch: {spec.name}")
        return UpdateInfo(m, spec, _https(ra.browser_download_url, "asset"), rel.html_url, rel.body or "", lat)

    def fetch_release_notes(self, tag: str) -> tuple[str, str]:
        if not (st := quote(tag.strip(), safe="")) or st in {".", ".."}:
            raise UpdateError(f"Invalid release tag: {tag!r}")
        with self._client() as c:
            rel = GitHubRelease.model_validate_json(_read_bounded(c, f"{_c.REPOSITORY_API_URL}/releases/tags/{st}"))
        return rel.body or "", _https(rel.html_url, "release page")

    @contextlib.contextmanager
    def stream_download(self, info: UpdateInfo) -> Generator[httpx2.Response]:
        with self._client() as c, c.stream("GET", _https(info.asset_url, "release asset")) as r:
            r.raise_for_status()
            yield r


def _proxy_from_config() -> str | None:
    with contextlib.suppress(Exception):
        return GlobalConfig.load().proxy
    return None


def _copy_bounded(source: IO[bytes], output: IO[bytes], *, written: int, maximum: int) -> int:
    while chunk := source.read(CHUNK_SIZE):
        if (written := written + len(chunk)) > maximum:
            raise UpdateError(f"Archive expands beyond the allowed size: {written} > {maximum}")
        output.write(chunk)
    return written


def _extract_archive(archive: Path, destination: Path, archive_size: int) -> None:
    lim, written, seen = min(MAX_UNPACKED_SIZE, archive_size * MAX_EXPANSION_RATIO), 0, set[str]()
    root = destination.resolve()
    with contextlib.ExitStack() as stack:
        if archive.name.endswith(".zip"):
            ar = stack.enter_context(zipfile.ZipFile(archive))
            members = list[Any](ar.infolist())
        elif archive.name.endswith(".tar.gz"):
            ar = stack.enter_context(tarfile.open(archive, "r:gz"))
            members = list[Any](ar.getmembers())
        else:
            raise UpdateError(f"Unsupported update archive: {archive.name}")
        if (tot := sum(i.file_size if isinstance(i, zipfile.ZipInfo) else i.size for i in members)) > lim:
            raise UpdateError(f"Archive expands beyond the allowed size: {tot} > {lim}")
        for m in members:
            if isinstance(m, zipfile.ZipInfo):
                name, is_dir, mode = m.filename, m.is_dir(), m.external_attr >> 16
                ok = stat.S_IFMT(mode) in {0, stat.S_IFREG, stat.S_IFDIR}
            else:
                name, is_dir, mode, ok = m.name, m.isdir(), m.mode, m.isdir() or m.isfile()
            if not ok:
                raise UpdateError(f"Archive contains a non-regular or link entry: {name}")
            if "\\" in name or ":" in name or "\x00" in name:
                raise UpdateError(f"Archive member uses an invalid separator: {name!r}")
            mp = PurePosixPath(name)
            if mp.is_absolute() or not mp.parts or any(not is_safe_filename_segment(p) for p in mp.parts):
                raise UpdateError(f"Unsafe archive member: {name!r}")
            if not (tgt := destination.joinpath(*mp.parts).resolve()).is_relative_to(root) or tgt == root:
                raise UpdateError(f"Archive member escapes staging directory: {name!r}")
            if is_dir:
                tgt.mkdir(parents=True, exist_ok=True)
                continue
            if (k := str(tgt).casefold()) in seen:
                raise UpdateError(f"Archive contains colliding file entries: {name}")
            seen.add(k)
            if (src := ar.open(m) if isinstance(ar, zipfile.ZipFile) else ar.extractfile(m)) is None:
                raise UpdateError(f"Cannot read archive member: {name}")
            tgt.parent.mkdir(parents=True, exist_ok=True)
            with src, tgt.open("wb") as out:
                written = _copy_bounded(src, out, written=written, maximum=lim)
            if mode and os.name != "nt":
                tgt.chmod(mode & 0o777)


def load_package_manifest(path: Path) -> PackageManifest:
    try:
        return PackageManifest.model_validate_json(path.read_bytes())
    except Exception as exc:
        raise UpdateError(f"Invalid package manifest: {path}") from exc


class UpdateService:
    def __init__(self) -> None:
        self._client = ReleaseClient(proxy=_proxy_from_config())

    def check(self) -> UpdateInfo | None:
        if (local := get_build_info()) is None or local.version == UNKNOWN_VERSION:
            raise UpdateError("Local build metadata is unavailable")
        return self._client.check(local)

    def fetch_release_notes(self, version: str) -> tuple[str, str]:
        return self._client.fetch_release_notes(version if version.startswith("v") else f"v{version}")

    def prepare(self, info: UpdateInfo, progress: Callable[[int, int], None]) -> PreparedUpdate:
        if not IS_FROZEN:
            raise UpdateError("Self-update is only available in a packaged application")
        _c.UPDATES_DIR.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(_c.UPDATES_DIR).free < (req := info.asset.size * 5):
            raise UpdateError(f"Not enough free space to stage update; need at least {req} bytes")
        root = _c.UPDATES_DIR / f"{info.manifest.version}-{uuid.uuid4().hex}"
        arch, stg, dig, dl = root / info.asset.name, root / "staging", hashlib.sha256(), 0
        stg.mkdir(parents=True)
        try:
            part = root / f"{info.asset.name}.part"
            with self._client.stream_download(info) as resp, part.open("wb") as out:
                for chunk in resp.iter_raw(CHUNK_SIZE):
                    if (dl := dl + len(chunk)) > info.asset.size:
                        raise UpdateError("Downloaded update is larger than the release manifest")
                    out.write(chunk)
                    dig.update(chunk)
                    progress(dl, info.asset.size)
                out.flush()
                os.fsync(out.fileno())
            if dl != info.asset.size or dig.hexdigest() != info.asset.sha256:
                raise UpdateError("Downloaded update size or checksum mismatch")
            part.replace(arch)
            _extract_archive(arch, stg, info.asset.size)
            pdir, m = stg / _c.APP_NAME, info.manifest
            pkg = load_package_manifest(pdir / "package-manifest.json")
            if any(getattr(pkg, k) != getattr(m, k) for k in ("version", "tag", "commit", "updater_protocol")):
                raise UpdateError("Package metadata does not match update manifest")
            if pkg.executable != (f"{_c.APP_NAME}.exe" if sys.platform == "win32" else _c.APP_NAME):
                raise UpdateError(f"Unexpected package executable: {pkg.executable}")
            if miss := next((e for e in pkg.managed_entries if not (pdir / e).exists()), None):
                raise UpdateError(f"Package managed entry is missing: {miss}")
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise
        return PreparedUpdate(info, arch, pdir, pkg)

    def launch_helper(self, prepared: PreparedUpdate) -> subprocess.Popen[Any]:
        if not IS_FROZEN:
            raise UpdateError("Self-update is only available in a packaged application")
        if (local := get_build_info()) is None or local.version == UNKNOWN_VERSION:
            raise UpdateError("Local build metadata is unavailable")
        validate_target(local, target := prepared.info.manifest)
        if Version(target.version) >= Version("0.4.0") and not migration_complete():
            raise MigrationPendingError("Configuration migration is incomplete")
        if not assets.update_helper.is_file():
            raise UpdateError(f"Update helper is missing: {assets.update_helper}")
        cur_pkg = load_package_manifest(_c.PACKAGE_MANIFEST_FILE)
        try:
            tempfile.NamedTemporaryFile(dir=_c.INSTALL_DIR, prefix=".update-write-test-", delete=True).close()
        except OSError as exc:
            raise UpdateError(f"Application directory is not writable: {_c.INSTALL_DIR}") from exc
        root, pkg, u, d = prepared.payload_dir.parent.parent, prepared.package_manifest, _c.UPDATES_DIR, _c.INSTALL_DIR
        helper = u / f"helper-{uuid.uuid4().hex}{'.exe' if os.name == 'nt' else ''}"
        shutil.copy2(assets.update_helper, helper)
        if os.name != "nt":
            helper.chmod(0o755)
        p: dict[str, Any] = {"schema_version": 1, "parent_pid": os.getpid(), "readiness_timeout": 45.0}
        p |= {"install_dir": str(d), "staging_dir": str(prepared.payload_dir), "executable": pkg.executable}
        p |= {"backup_dir": str(root / "backup"), "ready_file": str(root / "ready"), "log_file": str(u / "updater.log")}
        p |= {"old_managed_entries": cur_pkg.managed_entries, "new_managed_entries": pkg.managed_entries}
        write_document(pf := root / "update-plan.json", p)
        n = subprocess.DEVNULL
        kw: dict[str, Any] = {"cwd": d, "stdin": n, "stdout": n, "stderr": n, **subprocess_options()}
        try:
            return subprocess.Popen([str(helper), str(pf)], **kw)  # noqa: S603
        except Exception:
            pf.unlink(missing_ok=True)
            helper.unlink(missing_ok=True)
            raise

    @staticmethod
    def cleanup_old_helpers(*, active_ready_file: Path | None = None) -> None:
        if _c.UPDATES_DIR.is_dir():
            prot = active_ready_file.resolve().parent if active_ready_file is not None else None
            for p in _c.UPDATES_DIR.iterdir():
                with contextlib.suppress(OSError):
                    if p.name.startswith("helper-") and (p.is_file() or p.is_symlink()):
                        p.unlink()
                    elif p.is_dir() and not p.is_symlink() and not p.is_junction() and p.resolve() != prot:
                        shutil.rmtree(p, ignore_errors=True)
