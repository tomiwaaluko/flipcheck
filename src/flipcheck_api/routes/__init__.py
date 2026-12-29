"""FastAPI route modules for Flipcheck."""

from flipcheck_api.routes.runs import router as runs_router
from flipcheck_api.routes.system import router as system_router

__all__ = ["runs_router", "system_router"]
