import argparse
import os
from pathlib import Path

from .declaration import read_declaration, read_project_version
lazy from .manifest import build_manifest
lazy from .package import package_asset
lazy from .publish import publish_release


def _check_declaration(_args: argparse.Namespace) -> None:
    try:
        read_declaration()
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"Invalid update declaration in pyproject.toml: {exc}") from None


def write_github_output(path: Path | None, **values: str) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as file:
        for name, value in values.items():
            file.write(f"{name}={value}\n")


def build_info(args: argparse.Namespace) -> None:
    version = read_project_version()
    expected_tag = f"v{version}"
    tag = args.tag or expected_tag
    if tag != expected_tag:
        raise ValueError(f"Tag {tag!r} does not match project version {version!r}")
    write_github_output(args.github_output, version=version, tag=tag)


def _package(args: argparse.Namespace) -> None:
    path, helper = package_asset(args.bundle_dir, args.platform, args.output_dir)
    write_github_output(args.github_output, asset_name=path.name, asset_path=str(path), helper_sha256=helper.sha256)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check-declaration").set_defaults(handler=_check_declaration)

    info_parser = subparsers.add_parser("build-info")
    info_parser.add_argument("--tag", default="")
    info_parser.add_argument("--github-output", type=Path, default=os.getenv("GITHUB_OUTPUT"))
    info_parser.set_defaults(handler=build_info)

    manifest_parser = subparsers.add_parser("build-manifest")
    manifest_parser.add_argument("--assets-dir", type=Path, required=True)
    manifest_parser.add_argument("--tag", required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.add_argument("--output", type=Path, required=True)
    manifest_parser.set_defaults(handler=build_manifest)

    package_parser = subparsers.add_parser("package")
    package_parser.add_argument("--bundle-dir", type=Path, required=True)
    package_parser.add_argument("--platform", required=True)
    package_parser.add_argument("--output-dir", type=Path, required=True)
    package_parser.add_argument("--github-output", type=Path, default=os.getenv("GITHUB_OUTPUT"))
    package_parser.set_defaults(handler=_package)

    publish_parser = subparsers.add_parser("publish-release")
    publish_parser.add_argument("--assets-dir", type=Path, required=True)
    publish_parser.add_argument("--tag", required=True)
    publish_parser.set_defaults(handler=publish_release)

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    args.handler(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
