from __future__ import annotations

from functools import wraps
from typing import Any, Awaitable, Callable, Optional, TypeVar

from surreal_commands import CommandInput

from open_notebook.database.tenant_context import user_context

T = TypeVar("T")


class TenantCommandInput(CommandInput):
    """Command payload that preserves the submitting tenant across processes."""

    user_id: Optional[str] = None


def tenant_command(
    handler: Callable[[Any], Awaitable[T]],
) -> Callable[[Any], Awaitable[T]]:
    """Bind and reliably reset tenant context around a worker command."""

    @wraps(handler)
    async def wrapped(input_data: Any) -> T:
        with user_context(getattr(input_data, "user_id", None)):
            return await handler(input_data)

    return wrapped
