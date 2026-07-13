from unittest.mock import AsyncMock

import pytest

from commands.tenant import TenantCommandInput, tenant_command
from open_notebook.database.tenant_context import get_current_user_id


@pytest.mark.asyncio
async def test_tenant_command_binds_and_resets_context():
    handler = AsyncMock(side_effect=lambda _: get_current_user_id())
    wrapped = tenant_command(handler)

    result = await wrapped(TenantCommandInput(user_id="user:alice"))

    assert result == "user:alice"
    assert get_current_user_id() is None


@pytest.mark.asyncio
async def test_tenant_command_resets_context_after_error():
    async def fail(_):
        assert get_current_user_id() == "user:alice"
        raise RuntimeError("expected")

    with pytest.raises(RuntimeError, match="expected"):
        await tenant_command(fail)(TenantCommandInput(user_id="user:alice"))
    assert get_current_user_id() is None
