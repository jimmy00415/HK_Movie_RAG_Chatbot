"""Command-line entry point for the Hong Kong Movie RAG data foundation."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from .config import Settings
from .inventory import build_inventory, write_inventory
from .posters import build_posters, load_release_ids
from .release_data import build_release_data


def main() -> None:
    parser = argparse.ArgumentParser(prog="hk-movie-rag")
    subparsers = parser.add_subparsers(dest="command")
    inventory_parser = subparsers.add_parser("inventory")
    inventory_parser.add_argument("--output", required=True, type=Path)
    subparsers.add_parser("build-release-data")
    subparsers.add_parser("build-posters")
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return
    settings = Settings.load(Path.cwd())
    if args.command == "inventory":
        output = _resolve_output(settings.repo_root, args.output, settings.inventory_roots)
        write_inventory(build_inventory(settings), output)
    elif args.command == "build-release-data":
        build_release_data(
            settings,
            settings.repo_root / "data" / "release" / settings.release_version,
        )
    elif args.command == "build-posters":
        release_dir = settings.repo_root / "data" / "release" / settings.release_version
        build_posters(
            settings,
            load_release_ids(release_dir / "movies.parquet"),
            settings.repo_root,
        )


def _resolve_output(repo_root: Path, output: Path, inventory_roots: Sequence[Path]) -> Path:
    if output.is_absolute() or ".." in output.parts:
        raise ValueError("output path is outside workspace")
    resolved_repo = repo_root.resolve(strict=True)
    resolved_output = (resolved_repo / output).resolve()
    if not resolved_output.is_relative_to(resolved_repo):
        raise ValueError("output path is outside workspace")
    if any(resolved_output.is_relative_to(root.resolve(strict=True)) for root in inventory_roots):
        raise ValueError("output path is under a protected source root")
    return resolved_output
