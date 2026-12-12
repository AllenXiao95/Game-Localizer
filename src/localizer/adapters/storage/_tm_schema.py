"""SQLite connection lifecycle and additive translation-memory schema upgrades."""
from pathlib import Path
import sqlite3


SCHEMA_VERSION = 2

# Keep the predicates identical in both the query and partial indexes. Only
# current rows need the formal guard: the history table stores retired formals.
REVIEWED = """quality_state = 'passed' AND translation != ''
               AND review_state IN ('checked', 'reviewed', 'locked')"""
REVIEW_RANK = "CASE review_state WHEN 'locked' THEN 3 WHEN 'reviewed' THEN 2 ELSE 1 END"


_ENTRY_COLUMNS = """
                    project_id TEXT NOT NULL,
                    adapter_id TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    logical_key TEXT NOT NULL,
                    source_text TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    translation TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    review_state TEXT NOT NULL,
                    match_scope TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    stage INTEGER,
                    run_id TEXT,
                    model TEXT,
                    prompt_hash TEXT,
                    rules_revision TEXT,
                    glossary_revision TEXT,
                    quality_state TEXT NOT NULL"""

_SCHEMA = f"""
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tm_entries (
                    stable_identity TEXT PRIMARY KEY,
                    {_ENTRY_COLUMNS},
                    is_formal INTEGER NOT NULL DEFAULT 0,
                    human_authored INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tm_source
                    ON tm_entries(project_id, source_fingerprint, review_state, is_formal);
                CREATE INDEX IF NOT EXISTS idx_tm_run ON tm_entries(run_id, quality_state);
                CREATE TABLE IF NOT EXISTS tm_source_history (
                    stable_identity TEXT NOT NULL,
                    {_ENTRY_COLUMNS},
                    is_formal INTEGER NOT NULL DEFAULT 1,
                    human_authored INTEGER NOT NULL DEFAULT 0,
                    archived_at TEXT NOT NULL,
                    PRIMARY KEY (stable_identity, source_fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_tm_source_history
                    ON tm_source_history(project_id, source_fingerprint);
                CREATE INDEX IF NOT EXISTS idx_tm_reviewed
                    ON tm_entries(project_id, source_fingerprint, translation,
                                  {REVIEW_RANK} DESC, updated_at DESC)
                    WHERE {REVIEWED} AND is_formal = 1;
                CREATE INDEX IF NOT EXISTS idx_tm_history_reviewed
                    ON tm_source_history(project_id, source_fingerprint, translation,
                                         {REVIEW_RANK} DESC, archived_at DESC)
                    WHERE {REVIEWED};
                CREATE INDEX IF NOT EXISTS idx_tm_legacy_coordinate
                    ON tm_entries(adapter_id, project_id, source_fingerprint,
                                  relative_path, logical_key, review_state, is_formal)
                    WHERE origin = 'legacy';
                CREATE TABLE IF NOT EXISTS legacy_sync (
                    source_path TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    imported_count INTEGER NOT NULL,
                    synced_at TEXT NOT NULL
                );
                """


def _open_database(path: Path, *, read_only: bool, timeout_ms: int) -> sqlite3.Connection:
    """Validate existing read-only files. A missing preflight DB lives only in memory."""
    validate_only = read_only and path.is_file()
    if validate_only:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    elif read_only:
        connection = sqlite3.connect(":memory:")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path))
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        if not read_only:
            connection.execute("PRAGMA journal_mode = WAL")
        with connection:
            if not validate_only:
                connection.executescript(_SCHEMA)
            _check_version(connection, validate_only)
    except BaseException:
        connection.close()
        raise
    return connection


def _check_version(connection: sqlite3.Connection, validate_only: bool) -> None:
    try:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.Error as exc:
        if validate_only:
            raise RuntimeError(f"invalid read-only TM schema: {exc}") from exc
        raise

    if row is not None and int(row[0]) == SCHEMA_VERSION:
        return
    if validate_only:
        actual = row[0] if row is not None else "missing"
        raise RuntimeError(f"read-only TM schema version {actual}; expected {SCHEMA_VERSION}")
    if row is None:
        connection.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", str(SCHEMA_VERSION)), ("authoritative", "false")),
        )
    elif int(row[0]) == 1:
        _migrate_1_to_2(connection)
    else:
        raise RuntimeError(f"unsupported TM schema version {row[0]}; expected {SCHEMA_VERSION}")


def _migrate_1_to_2(connection: sqlite3.Connection) -> None:
    """Recover non-formal ParaTranz human work, including suspect and hidden stages."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(tm_entries)")}
    if "human_authored" not in columns:
        connection.execute(
            "ALTER TABLE tm_entries ADD COLUMN human_authored INTEGER NOT NULL DEFAULT 0"
        )
    connection.execute(
        "UPDATE tm_entries SET human_authored = 1 "
        "WHERE origin = 'paratranz' AND stage IS NOT NULL AND stage <> 0"
    )
    connection.execute(
        "UPDATE metadata SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),)
    )
