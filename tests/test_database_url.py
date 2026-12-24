from app.database import _create_engine


def test_postgres_urls_are_normalized_for_async_engine():
    legacy = _create_engine("postgres://user:pass@localhost:5432/app")
    standard = _create_engine("postgresql://user:pass@localhost:5432/app")

    try:
        assert legacy.url.drivername == "postgresql+asyncpg"
        assert standard.url.drivername == "postgresql+asyncpg"
    finally:
        legacy.sync_engine.dispose()
        standard.sync_engine.dispose()
