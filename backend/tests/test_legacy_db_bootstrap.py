from unittest.mock import AsyncMock, Mock

import pytest

from services import db_init_service


@pytest.mark.unit
@pytest.mark.asyncio
async def test_legacy_initializer_never_provisions_or_promotes_accounts(monkeypatch):
    indexes = AsyncMock()
    database = Mock(side_effect=AssertionError('Account access during initialization'))
    monkeypatch.setattr(db_init_service, 'create_indexes', indexes)
    monkeypatch.setattr(db_init_service, 'get_database', database)

    await db_init_service.initialize_database()

    indexes.assert_awaited_once_with()
    database.assert_not_called()
    assert not hasattr(db_init_service, 'ensure_admin_user')
