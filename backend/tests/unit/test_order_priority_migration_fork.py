"""The priority columns of Base orders and product orders come with a migration (fork).

A database from before them gets both, NOT NULL, every order not priority.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import run_migrations


@pytest.fixture(autouse=True)
def force_sqlite_dialect(monkeypatch):
    from backend.app.core import database as database_module, db_dialect

    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    monkeypatch.setattr(database_module, "is_sqlite", lambda: True)


@pytest.fixture
async def engine():
    import importlib
    import pkgutil

    import backend.app.models as models
    from backend.app.core.database import Base

    for module in pkgutil.iter_modules(models.__path__):
        importlib.import_module(f"{models.__name__}.{module.name}")

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # As a database from before the columns.
        await conn.execute(text("ALTER TABLE custom_base_orders DROP COLUMN priority"))
        await conn.execute(text("ALTER TABLE custom_product_orders DROP COLUMN priority"))
        await conn.execute(
            text("INSERT INTO custom_base_orders (order_id, items, state, in_status) VALUES (7, '[]', 'new', 1)")
        )
        await conn.execute(text("INSERT INTO custom_products (id, name) VALUES (1, 'Box')"))
        await conn.execute(
            text("INSERT INTO custom_product_orders (id, product_id, quantity, status) VALUES (3, 1, 1, 'open')")
        )
    yield eng
    await eng.dispose()


@pytest.mark.asyncio
async def test_orders_from_before_the_columns_are_not_priority(engine):
    async with engine.begin() as conn:
        await run_migrations(conn)
    async with engine.connect() as conn:
        base = (await conn.execute(text("SELECT priority FROM custom_base_orders WHERE order_id = 7"))).scalar_one()
        product = (await conn.execute(text("SELECT priority FROM custom_product_orders WHERE id = 3"))).scalar_one()
        # A new row without it is not priority either (NOT NULL DEFAULT).
        await conn.execute(
            text("INSERT INTO custom_product_orders (id, product_id, quantity, status) VALUES (4, 1, 1, 'open')")
        )
        added = (await conn.execute(text("SELECT priority FROM custom_product_orders WHERE id = 4"))).scalar_one()
    assert (bool(base), bool(product), bool(added)) == (False, False, False)
