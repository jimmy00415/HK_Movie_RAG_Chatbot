"""Command-line entry point for the Hong Kong Movie RAG data foundation."""

from __future__ import annotations

import argparse
from pathlib import Path

from .config import Settings
from .inventory import build_inventory, write_inventory


def main() -> None:
    parser = argparse.ArgumentParser(prog="hk-movie-rag")
    subparsers = parser.add_subparsers(dest="command")
    inventory_parser = subparsers.add_parser("inventory")
    inventory_parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.command != "inventory":
        parser.print_help()
        return
    output = _resolve_output(Path.cwd(), args.output)
    write_inventory(build_inventory(Settings.load(Path.cwd())), output)


def _resolve_output(repo_root: Path, output: Path) -> Path:
    if output.is_absolute() or ".." in output.parts:
        raise ValueError("output path is outside workspace")
    resolved_repo = repo_root.resolve(strict=True)
    resolved_output = (resolved_repo / output).resolve()
    if not resolved_output.is_relative_to(resolved_repo):
        raise ValueError("output path is outside workspace")
    return resolved_output
