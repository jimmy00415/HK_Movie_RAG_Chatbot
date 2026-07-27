"""Command-line entry point for the Hong Kong Movie RAG data foundation."""

from __future__ import annotations

import argparse


def main() -> None:
    parser = argparse.ArgumentParser(prog="hk-movie-rag")
    parser.parse_args()
    parser.print_help()
