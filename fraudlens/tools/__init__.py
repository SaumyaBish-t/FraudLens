"""Read-only, bank-scoped investigation tools. Importing this package registers them."""

from fraudlens.tools import core as _core  # noqa: F401  (registers tools)
from fraudlens.tools import evidence as _evidence  # noqa: F401
from fraudlens.tools.base import REGISTRY, ToolCallError, ToolError, ToolRunner, tool_catalog
from fraudlens.tools.store import BankView, OutOfScope, Store

__all__ = ["REGISTRY", "BankView", "OutOfScope", "Store", "ToolCallError", "ToolError", "ToolRunner", "tool_catalog"]
