from unittest.mock import AsyncMock, patch

import pytest

from open_notebook.database.tenant_context import get_current_user_id, user_context
from open_notebook.domain.notebook import Source
from open_notebook.domain.transformation import Transformation
from open_notebook.exceptions import NotFoundError


@pytest.mark.asyncio
async def test_get_by_id_filters_to_current_tenant():
    with user_context("user:alice"):
        with patch(
            "open_notebook.domain.base.repo_query", new=AsyncMock(return_value=[])
        ) as query:
            with pytest.raises(NotFoundError):
                await Source.get("source:private")

    statement, params = query.await_args.args
    assert "user_id = $user_id" in statement
    assert "user_id IS NONE" not in statement
    assert params["user_id"] == "user:alice"


@pytest.mark.asyncio
async def test_only_ownerless_system_transformations_are_shared():
    with user_context("user:alice"):
        with patch(
            "open_notebook.domain.base.repo_query", new=AsyncMock(return_value=[])
        ) as query:
            with pytest.raises(NotFoundError):
                await Transformation.get("transformation:system")

    statement = query.await_args.args[0]
    assert "user_id = $user_id" in statement
    assert "user_id IS NONE AND system_key IS NOT NONE" in statement


@pytest.mark.asyncio
async def test_update_requires_record_ownership():
    source = Source(id="source:private", title="Private")
    with user_context("user:bob"):
        with patch(
            "open_notebook.domain.base.repo_query", new=AsyncMock(return_value=[])
        ), patch(
            "open_notebook.domain.base.repo_update", new=AsyncMock()
        ) as update:
            with pytest.raises(Exception):
                await source.save()
            update.assert_not_awaited()


def test_user_context_is_reset_after_scope():
    assert get_current_user_id() is None
    with user_context("user:alice"):
        assert get_current_user_id() == "user:alice"
    assert get_current_user_id() is None
