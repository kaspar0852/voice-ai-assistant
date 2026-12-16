from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_TENANT_ID_VAR: ContextVar[str] = ContextVar("tenant_id", default="default")


def get_current_tenant_id() -> str:
    """Return the active tenant_id for the current async execution context."""
    return _TENANT_ID_VAR.get()


@contextmanager
def tenant_scope(tenant_id: str | None) -> Iterator[str]:
    """Bind a trusted tenant_id to the current async context."""
    cleaned = (tenant_id or "default").strip() or "default"
    token = _TENANT_ID_VAR.set(cleaned)
    try:
        yield cleaned
    finally:
        _TENANT_ID_VAR.reset(token)
