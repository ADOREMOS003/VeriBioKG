"""Public CLI entrypoint wrapper delegating to `src.cli`."""

from src.cli import build_arg_parser, main

__all__ = ["build_arg_parser", "main"]
