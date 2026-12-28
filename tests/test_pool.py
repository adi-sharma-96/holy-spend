from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import db


def test_concurrent_first_requests_share_one_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "get_settings", lambda: SimpleNamespace(database_url="unused"))
    factory = Mock()
    monkeypatch.setattr(db, "ConnectionPool", factory)
    factory.return_value.open.side_effect = [RuntimeError("cold start"), None]
    with pytest.raises(RuntimeError):
        db.get_pool()
    assert db._pool is None
    with ThreadPoolExecutor(max_workers=8) as executor:
        pools = list(executor.map(lambda _: db.get_pool(), range(24)))
    assert factory.call_count == 2
    assert factory.call_args.kwargs["min_size"] == factory.call_args.kwargs["max_size"] == 2
    assert factory.call_args.kwargs["check"] is factory.check_connection
    assert all(p is factory.return_value for p in pools)
    db.close_pool()
    factory.return_value.close.assert_called_once()
