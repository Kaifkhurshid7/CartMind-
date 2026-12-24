"""Logging setup."""

import logging


def setup_logging() -> None:
    """Configure the root logger and quieten HTTP clients."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """A logger under the `cartmind` namespace."""
    return logging.getLogger(f"cartmind.{name}")
