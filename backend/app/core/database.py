from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import inspect, text
from app.core.config import settings

_IS_SQLITE = settings.database_url.startswith("sqlite")

engine = create_async_engine(
    settings.database_url,
    # SQL echo is extremely noisy and emits emoji encoding errors on the
    # Windows CP1252 console. Keep it opt-in for explicit DEBUG log level.
    echo=settings.debug and settings.log_level.lower() == "debug",
    future=True,
    # SQLite: wait for a busy writer instead of failing after the default 5 s.
    connect_args={"timeout": 30} if _IS_SQLITE else {},
)

if _IS_SQLITE:
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - exercised by every connection
        # WAL lets readers work while one task writes; busy_timeout matches the connect timeout.
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
        finally:
            cur.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    """Dependency: yield an async DB session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    """Create tables and apply small compatibility migrations on startup."""
    import app.models.models  # noqa: F401  (register tables)
    import app.models.memory  # noqa: F401
    import app.models.contact  # noqa: F401
    import app.models.preferences  # noqa: F401
    import app.models.desktop  # noqa: F401  (desktop settings, folder and app grants)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_apply_compatibility_migrations)


def _apply_compatibility_migrations(connection) -> None:
    """Bring databases created by older versions up to the current schema.

    ``create_all`` only creates missing tables; it does not add columns to
    tables that already exist. Keep these migrations idempotent so application
    startup is safe for both fresh and existing SQLite databases.
    """
    sessions_columns = {
        column["name"] for column in inspect(connection).get_columns("sessions")
    }
    if "user_id" not in sessions_columns:
        connection.execute(text(
            "ALTER TABLE sessions ADD COLUMN user_id VARCHAR(36)"
        ))

    users_columns = {column["name"] for column in inspect(connection).get_columns("users")}
    if "token_version" not in users_columns:   # additive, non-destructive
        connection.execute(text("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"))

    task_columns = {column["name"] for column in inspect(connection).get_columns("browser_tasks")}
    if "environment" not in task_columns:   # universal agent: browser | desktop | file | hybrid
        connection.execute(text("ALTER TABLE browser_tasks ADD COLUMN environment VARCHAR(16) DEFAULT 'browser'"))
    if "apps" not in task_columns:
        connection.execute(text("ALTER TABLE browser_tasks ADD COLUMN apps JSON"))
    migrate_all = "execution_mode" not in task_columns
    if migrate_all:   # two-mode model: browser | desktop
        connection.execute(text("ALTER TABLE browser_tasks ADD COLUMN execution_mode VARCHAR(16) DEFAULT 'browser'"))
    # Migrate tasks from the old auto/file/hybrid routing: local file, desktop and hybrid work was desktop work.
    # The UPDATEs run only when a row needs them, so a normal start never takes the database write lock.
    stale = ("execution_mode IS NULL OR execution_mode NOT IN ('browser', 'desktop') "
             "OR environment IS NULL OR environment NOT IN ('browser', 'desktop')")
    if migrate_all or connection.execute(text(f"SELECT 1 FROM browser_tasks WHERE {stale} LIMIT 1")).first():
        connection.execute(text(
            "UPDATE browser_tasks SET execution_mode = CASE WHEN environment IN ('desktop', 'file', 'hybrid') "
            "THEN 'desktop' ELSE 'browser' END WHERE " + ("1 = 1" if migrate_all else
                                                           "execution_mode IS NULL OR execution_mode NOT IN "
                                                           "('browser', 'desktop') OR environment IN ('file', 'hybrid')")))
        connection.execute(text(
            "UPDATE browser_tasks SET environment = execution_mode WHERE environment IS NULL OR "
            "environment NOT IN ('browser', 'desktop')"))

    tables = set(inspect(connection).get_table_names())
    if "desktop_settings" in tables:
        ds_columns = {c["name"] for c in inspect(connection).get_columns("desktop_settings")}
        if "standard_folders" not in ds_columns:
            connection.execute(text("ALTER TABLE desktop_settings ADD COLUMN standard_folders BOOLEAN DEFAULT 1"))

    _ensure_memory_fts(connection)


def _ensure_memory_fts(connection) -> None:
    """Full-text index over memory_records (SQLite FTS5). Optional: search
    falls back to LIKE when FTS5 is unavailable."""
    if connection.dialect.name != "sqlite":
        return
    try:
        connection.execute(text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5("
            "record_id UNINDEXED, user_id UNINDEXED, title, content, tokenize='porter unicode61')"
        ))
    except Exception:  # pragma: no cover - sqlite built without fts5
        pass
