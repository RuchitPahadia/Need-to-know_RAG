"""`nkrag` CLI. Every Makefile target is a thin wrapper around one of these commands,
so Windows users without `make` can run `uv run nkrag <command>` directly."""

from __future__ import annotations

import subprocess
import sys

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Need-to-Know RAG operations")


@app.callback()
def _root() -> None:
    """Need-to-Know RAG operations."""


@app.command()
def migrate() -> None:
    """Apply database migrations (alembic upgrade head)."""
    raise SystemExit(subprocess.call([sys.executable, "-m", "alembic", "upgrade", "head"]))


if __name__ == "__main__":
    app()
