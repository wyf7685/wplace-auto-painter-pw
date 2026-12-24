import argparse

from app.const import APP_NAME
from app.update.model import UPDATE_DATA_NAME, ReleaseAssetSpec, UpdateManifest

from . import git
from .baselines import collect_update_data_baselines
from .compatibility import compatible_releases
from .declaration import read_declaration
from .package import PLATFORM_SUFFIXES, sha256_file
from .update_data import generate_update_data


def build_manifest(args: argparse.Namespace) -> None:
    declaration = read_declaration()
    version = declaration.version
    if args.tag != f"v{version}":
        raise ValueError(f"Tag {args.tag!r} does not match project version {version!r}")
    commit = args.commit.lower()
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError("Invalid release commit")

    if commit != git.tag_commit(args.tag):
        raise ValueError("Release commit does not match tag")

    assets: dict[str, ReleaseAssetSpec] = {}
    for platform_key, suffix in PLATFORM_SUFFIXES.items():
        name = f"{APP_NAME}-v{version}-{platform_key}{suffix}"
        path = args.assets_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"Release asset is missing: {path}")
        assets[platform_key] = ReleaseAssetSpec(name=name, size=path.stat().st_size, sha256=sha256_file(path))

    compatible = compatible_releases(declaration)
    baselines = collect_update_data_baselines(declaration)
    update_data = generate_update_data(
        version=version,
        commit=commit,
        archives={platform_key: args.assets_dir / spec.name for platform_key, spec in assets.items()},
        baselines=baselines,
        output_dir=args.assets_dir,
    )
    print(f"Generated {UPDATE_DATA_NAME}: {update_data.size} bytes", flush=True)

    manifest = UpdateManifest(
        schema_version=1,
        version=version,
        tag=args.tag,
        commit=commit,
        updater_protocol=declaration.required_updater_protocol,
        min_upgrade_version=declaration.min_upgrade_version,
        compatible_releases=compatible,
        assets=assets,
        update_data=update_data,
    )
    args.output.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
