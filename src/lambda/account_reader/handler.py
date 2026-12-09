"""Lambda entry point for account reader."""

from common.collection import dispatch_accounts as handler

__all__ = ["handler"]
