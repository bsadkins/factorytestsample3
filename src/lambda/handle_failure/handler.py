"""Lambda entry point for handle failure."""

from common.analysis import record_failure as handler

__all__ = ["handler"]
