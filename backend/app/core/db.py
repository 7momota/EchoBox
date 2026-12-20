from __future__ import annotations

import asyncio
import logging
import re
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator

import aiosqlite
import jieba

logger = logging.getLogger(__name__)

# Suppress noisy jieba startup logs in production/tests
jieba.setLogLevel(20)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS paired_devices (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id                  TEXT PRIMARY KEY,
    group_id            TEXT,
    connector           TEXT NOT NULL,
    source_type         TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',
    degraded_reason     TEXT,
    error_message       TEXT,

    raw_url             TEXT,
    canonical_url       TEXT,
    raw_text            TEXT,
    user_note           TEXT,
    media_path          TEXT,
    thumb_path          TEXT,

    parsed_title        TEXT,
    parsed_content      TEXT,
    parsed_meta_json    TEXT,

    summary_tldr        TEXT,
    summary_blocks_json TEXT,
    category            TEXT DEFAULT '未分类',
    tags_json           TEXT DEFAULT '[]',

    is_read             INTEGER NOT NULL DEFAULT 0,
    is_starred          INTEGER NOT NULL DEFAULT 0,
    is_archived         INTEGER NOT NULL DEFAULT 0,
    remind_at           TEXT,
    last_reviewed_at    TEXT,
    quality_level       TEXT,
    signal_score        INTEGER,
    quality_audit_json  TEXT,
    quality_override    INTEGER NOT NULL DEFAULT 0,
    completed_at        TEXT,
    has_snapshot        INTEGER NOT NULL DEFAULT 0,
    review_count        INTEGER NOT NULL DEFAULT 0,
    external_msg_id     TEXT,

    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_source ON items(source_type, is_archived, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_status_created ON items(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_created_at ON items(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_read_feed ON items(is_read, is_archived, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_feed_order ON items(is_archived, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS item_tags (
    item_id      TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    tag          TEXT NOT NULL,
    is_archived  INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY(item_id, tag)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_item_tags_feed ON item_tags(tag, is_archived, created_at DESC, item_id DESC);

CREATE TRIGGER IF NOT EXISTS items_tags_insert AFTER INSERT ON items BEGIN
    INSERT OR IGNORE INTO item_tags (item_id, tag, is_archived, created_at)
    SELECT NEW.id, value, NEW.is_archived, NEW.created_at
    FROM json_each(CASE WHEN json_valid(NEW.tags_json) THEN NEW.tags_json ELSE '[]' END)
    WHERE type = 'text' AND value != '';
END;
CREATE TRIGGER IF NOT EXISTS items_tags_update AFTER UPDATE OF tags_json, is_archived, created_at ON items
WHEN OLD.tags_json IS NOT NEW.tags_json OR OLD.is_archived != NEW.is_archived OR OLD.created_at != NEW.created_at
BEGIN
    DELETE FROM item_tags WHERE item_id = OLD.id;
    INSERT OR IGNORE INTO item_tags (item_id, tag, is_archived, created_at)
    SELECT NEW.id, value, NEW.is_archived, NEW.created_at
    FROM json_each(CASE WHEN json_valid(NEW.tags_json) THEN NEW.tags_json ELSE '[]' END)
    WHERE type = 'text' AND value != '';
END;

CREATE TABLE IF NOT EXISTS feed_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    revision INTEGER NOT NULL,
    tags_indexed INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO feed_state (id, revision) VALUES (1, 0);
CREATE TRIGGER IF NOT EXISTS feed_insert AFTER INSERT ON items BEGIN
    UPDATE feed_state SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS feed_update AFTER UPDATE ON items BEGIN
    UPDATE feed_state SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS feed_delete AFTER DELETE ON items BEGIN
    UPDATE feed_state SET revision = revision + 1 WHERE id = 1;
END;
CREATE INDEX IF NOT EXISTS idx_items_starred ON items(is_starred, is_archived, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category, is_archived, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_ext_msg ON items(external_msg_id)
    WHERE external_msg_id IS NOT NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    item_id UNINDEXED,
    title_seg,
    summary_seg,
    tags_seg,
    tokenize = 'unicode61'
);

-- Direct deletes must not leave a match behind when SQLite reuses the rowid.
CREATE TRIGGER IF NOT EXISTS items_fts_delete AFTER DELETE ON items BEGIN
    DELETE FROM items_fts WHERE rowid = OLD.rowid;
END;

CREATE TABLE IF NOT EXISTS todos (
    id              TEXT PRIMARY KEY,
    item_id         TEXT REFERENCES items(id) ON DELETE SET NULL,
    title           TEXT NOT NULL,
    due_hint        TEXT,
    due_date        TEXT,
    priority        TEXT NOT NULL DEFAULT 'normal',
    is_completed    INTEGER NOT NULL DEFAULT 0,
    is_manual       INTEGER NOT NULL DEFAULT 0,
    completed_at    TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_todos_list ON todos(is_completed, due_date, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_todos_item ON todos(item_id);

-- Only superseded AI suggestions are recoverable. Explicit deletions never go here.
CREATE TABLE IF NOT EXISTS todo_replacements (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    due_hint TEXT,
    due_date TEXT,
    priority TEXT NOT NULL,
    created_at TEXT NOT NULL,
    replaced_at TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'summary' CHECK (origin IN ('summary','snapshot'))
);
CREATE INDEX IF NOT EXISTS idx_replacements_item ON todo_replacements(item_id);


CREATE TABLE IF NOT EXISTS digests (
    id              TEXT PRIMARY KEY,
    digest_type     TEXT NOT NULL,
    period_key      TEXT NOT NULL,
    period_start    TEXT NOT NULL,
    period_end      TEXT NOT NULL,
    item_count      INTEGER NOT NULL DEFAULT 0,
    item_ids_json   TEXT NOT NULL DEFAULT '[]',
    title           TEXT NOT NULL,
    blocks_json     TEXT NOT NULL,
    markdown_cache  TEXT,
    status          TEXT NOT NULL DEFAULT 'completed',
    error_message   TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(digest_type, period_key)
);

CREATE INDEX IF NOT EXISTS idx_digests_type ON digests(digest_type, period_key DESC);
CREATE INDEX IF NOT EXISTS idx_digests_period_end ON digests(digest_type, period_end DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_digests_status_time ON digests(status, created_at DESC);

CREATE TABLE IF NOT EXISTS app_settings (
    key             TEXT PRIMARY KEY,
    value_encrypted TEXT NOT NULL,
    is_secret       INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_chats (
    id              TEXT PRIMARY KEY,
    item_id         TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_item_chats_item ON item_chats(item_id, created_at ASC);

CREATE TABLE IF NOT EXISTS kb_chats (
    id                   TEXT PRIMARY KEY,
    role                 TEXT NOT NULL,
    content              TEXT NOT NULL,
    cited_item_ids_json  TEXT NOT NULL DEFAULT '[]',
    created_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kb_chats_time ON kb_chats(created_at ASC);

CREATE TABLE IF NOT EXISTS collections (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    description     TEXT NOT NULL DEFAULT '',
    color           TEXT NOT NULL DEFAULT '#2563eb',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_items (
    collection_id   TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    item_id         TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    added_at        TEXT NOT NULL,
    PRIMARY KEY (collection_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_collection_items_item ON collection_items(item_id);

CREATE TABLE IF NOT EXISTS token_usage (
    id                  TEXT PRIMARY KEY,
    operation           TEXT NOT NULL,
    slot                TEXT NOT NULL,
    model               TEXT NOT NULL,
    prompt_tokens       INTEGER NOT NULL DEFAULT 0,
    completion_tokens   INTEGER NOT NULL DEFAULT 0,
    total_tokens        INTEGER NOT NULL DEFAULT 0,
    item_id             TEXT,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_token_usage_time ON token_usage(created_at DESC);

-- V4.0 Intelligence Graph: Normalized Entity & Concept Mentions
CREATE TABLE IF NOT EXISTS item_entities (
    item_id       TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    entity_key    TEXT NOT NULL,
    entity_name   TEXT NOT NULL,
    entity_type   TEXT NOT NULL DEFAULT 'concept',
    weight        REAL NOT NULL DEFAULT 1.0,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (item_id, entity_key)
);

CREATE INDEX IF NOT EXISTS idx_item_entities_key ON item_entities(entity_key, entity_type);

-- Study history is independent from read flags, reminders and the user's original notes.
-- seq orders simultaneous reviews. Removing a review restores the prior schedule.
CREATE TABLE IF NOT EXISTS study_reviews (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    id              TEXT NOT NULL UNIQUE,
    item_id         TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    peer_id         TEXT REFERENCES items(id) ON DELETE SET NULL,
    rating          TEXT NOT NULL CHECK (rating IN ('again', 'partial', 'clear')),
    interval_days   INTEGER NOT NULL CHECK (interval_days BETWEEN 1 AND 90),
    due_at          TEXT NOT NULL,
    reflection      TEXT NOT NULL DEFAULT '',
    todo_id         TEXT REFERENCES todos(id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_study_latest ON study_reviews(item_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_study_due ON study_reviews(due_at, item_id, seq);
CREATE INDEX IF NOT EXISTS idx_study_activity ON study_reviews(created_at, item_id);
CREATE INDEX IF NOT EXISTS idx_study_peer ON study_reviews(peer_id);
CREATE INDEX IF NOT EXISTS idx_study_todo ON study_reviews(todo_id);

-- Long-running questions. No rewrites of existing items, notes, todo lists or study history.
CREATE TABLE IF NOT EXISTS inquiries (
    id TEXT PRIMARY KEY,
    question TEXT NOT NULL,
    terms_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inquiry_sources (
    inquiry_id TEXT NOT NULL REFERENCES inquiries(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('support','against','pending','dismissed')),
    marked_at TEXT NOT NULL,
    PRIMARY KEY(inquiry_id, item_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_inquiry_source_item ON inquiry_sources(item_id);
CREATE TABLE IF NOT EXISTS inquiry_judgments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt TEXT UNIQUE NOT NULL,
    inquiry_id TEXT NOT NULL REFERENCES inquiries(id) ON DELETE CASCADE,
    judgment TEXT NOT NULL,
    reversal TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    todo_id TEXT REFERENCES todos(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    due_at TEXT NOT NULL,
    request_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inquiry_judgments ON inquiry_judgments(inquiry_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_inquiry_todos ON inquiry_judgments(todo_id);

-- V4.0 Cross-Source Synthesis Decision Dossiers & Contradiction Radar
CREATE TABLE IF NOT EXISTS dossiers (
    id                   TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    topic                TEXT NOT NULL,
    collection_id        TEXT,
    source_item_ids_json TEXT NOT NULL DEFAULT '[]',
    dossier_json         TEXT NOT NULL,
    markdown_cache       TEXT NOT NULL DEFAULT '',
    item_count           INTEGER NOT NULL DEFAULT 0,
    conflict_count       INTEGER NOT NULL DEFAULT 0,
    avg_signal_score     REAL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dossiers_time ON dossiers(created_at DESC);

-- V4.0 Proactive Signal Radar (RSS / Atom / GitHub Releases Watchlist)
CREATE TABLE IF NOT EXISTS radar_feeds (
    id                 TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    feed_url           TEXT NOT NULL UNIQUE,
    feed_type          TEXT NOT NULL DEFAULT 'rss',
    keyword_include    TEXT NOT NULL DEFAULT '',
    keyword_exclude    TEXT NOT NULL DEFAULT '',
    collection_id      TEXT,
    is_enabled         INTEGER NOT NULL DEFAULT 1,
    poll_interval_min  INTEGER NOT NULL DEFAULT 60,
    max_items_per_poll INTEGER NOT NULL DEFAULT 5,
    etag               TEXT,
    last_modified      TEXT,
    last_checked_at    TEXT,
    last_status        TEXT DEFAULT 'idle',
    last_error         TEXT,
    total_ingested     INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_radar_feeds_enabled ON radar_feeds(is_enabled, last_checked_at);

-- V4.0 Smart Auto-Routing Rules Engine
CREATE TABLE IF NOT EXISTS auto_rules (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    is_enabled      INTEGER NOT NULL DEFAULT 1,
    priority        INTEGER NOT NULL DEFAULT 10,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    actions_json    TEXT NOT NULL DEFAULT '{}',
    hit_count       INTEGER NOT NULL DEFAULT 0,
    last_hit_at     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auto_rules_enabled ON auto_rules(is_enabled, priority ASC);
"""

_CLEAN_RE = re.compile(r"(?:[^\w\u4e00-\u9fff]|_)+", re.UNICODE)

# High-frequency filler words stripped during query parsing so natural questions
# like "反重力怎么省钱" don't fail due to missing filler words like "怎么".
_SEARCH_STOPWORDS = frozenset(
    {
        "的", "了", "呢", "啊", "吗", "吧", "呀", "嘛", "哦", "和", "与", "跟", "及", "或",
        "我", "你", "他", "她", "它", "帮", "想", "要", "看", "来", "去", "做", "用",
        "在", "是", "有", "把", "被", "给", "对", "从", "到", "为", "向", "以", "就", "都", "也", "还", "很",
        "怎么", "如何", "怎样", "什么", "为什么", "为何", "哪个", "哪些", "那个", "这个", "这种", "那种",
        "一下", "一些", "一点", "有关", "关于", "可以", "能否", "能不能", "有没有", "是否", "如何做",
        "之前", "以前", "上次", "看过", "存过", "收藏", "记录", "帮我", "找", "找找", "搜", "搜索", "查", "查询",
        "帖子", "文章", "视频", "截图", "内容", "东西", "方法", "办法",
        "the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "on", "for", "with", "about", "how", "what",
    }
)


@lru_cache(maxsize=2048)
def _segment_short_cached(text: str) -> str:
    tokens: list[str] = []
    for tok in jieba.cut_for_search(text):
        cleaned = _CLEAN_RE.sub("", tok).strip().lower()
        if cleaned:
            tokens.append(cleaned)
    return " ".join(tokens)


def segment_for_fts(text: str | None) -> str:
    """Tokenize Chinese/English text using jieba for SQLite FTS5 unicode61."""
    if not text:
        return ""
    if len(text) <= 512:
        return _segment_short_cached(text)
    tokens: list[str] = []
    for tok in jieba.cut_for_search(text):
        cleaned = _CLEAN_RE.sub("", tok).strip().lower()
        if cleaned:
            tokens.append(cleaned)
    return " ".join(tokens)


def extract_search_terms(query: str) -> list[str]:
    """Extract deduplicated meaningful search terms with Chinese/English stopword removal."""
    if not query or not query.strip():
        return []
    raw_terms = [t for t in segment_for_fts(query).split() if t]
    if not raw_terms:
        return []
    deduped: list[str] = []
    seen: set[str] = set()
    for t in raw_terms:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    filtered = [t for t in deduped if t not in _SEARCH_STOPWORDS]
    # Keep original terms if every token was a stopword (e.g. user literally searched "如何")
    return (filtered or deduped)[:12]


def _fts_term_expr(term: str) -> str:
    escaped = term.replace('"', '""')
    # Prefix matching on >=2 char tokens lets "anti" hit "antigravity", "rtx" hit "rtx5070"
    if len(term) >= 2:
        return f'"{escaped}"*'
    return f'"{escaped}"'


def build_fts_match_query(query: str) -> str:
    """Convert raw user search text into a strict AND FTS5 MATCH expression."""
    terms = extract_search_terms(query)
    if not terms:
        return ""
    return " AND ".join(_fts_term_expr(t) for t in terms)


def build_fts_relaxed_query(query: str) -> str:
    """Convert raw user search text into a relaxed OR FTS5 MATCH expression (BM25-ranked)."""
    terms = extract_search_terms(query)
    if not terms:
        return ""
    return " OR ".join(_fts_term_expr(t) for t in terms)


def build_fts_or_query_from_terms(terms: list[str]) -> str:
    """Build a safe OR FTS5 MATCH expression from AI-expanded keywords."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        for tok in extract_search_terms(str(raw)):
            if tok not in seen:
                seen.add(tok)
                cleaned.append(tok)
            if len(cleaned) >= 24:
                break
        if len(cleaned) >= 24:
            break
    if not cleaned:
        return ""
    return " OR ".join(_fts_term_expr(t) for t in cleaned)


class Database:
    """High-throughput async SQLite wrapper with lifecycle-managed WAL connection pooling & tuned PRAGMAs."""

    def __init__(self, db_path: Path, max_pool_size: int = 8, *, mmap_mb: int = 256) -> None:
        self.db_path = db_path
        # mmap is a ceiling on file-backed reads. Keep the smaller per-connection
        # page cache and cap address-space use on 32-bit systems.
        self._mmap_bytes = min(max(int(mmap_mb), 0), 512 if sys.maxsize > 2**32 else 64) * 1024**2
        self._max_pool_size = max(1, max_pool_size)
        self._pool: list[aiosqlite.Connection] = []
        self._pool_loop: asyncio.AbstractEventLoop | None = None
        self._pool_enabled: bool = False
        self.data_version: int = 1
        self._observer: aiosqlite.Connection | None = None
        self._observer_lock: asyncio.Lock | None = None
        self.read_cache: dict[str, OrderedDict[tuple, bytes]] = {}

    async def read_stamp(self) -> tuple[int, ...] | None:
        # PRAGMA data_version is comparable only on the SAME connection.
        # This connection never writes or holds an open read transaction.
        lock = self._observer_lock
        if self._observer is None or lock is None:
            return None
        async with lock:
            if self._observer is None:
                return None
            rows = await self._observer.execute_fetchall(
                "SELECT revision, data_version FROM feed_state, pragma_data_version WHERE id = 1"
            )
            return (*rows[0], self.data_version)

    def bump_version(self) -> int:
        """Increment monotonic mutation version to invalidate derived read caches & weak ETags."""
        self.data_version += 1
        return self.data_version

    def enable_pool(self) -> None:
        """Enable persistent WAL connection pooling (paired with close() in app lifespan)."""
        self._pool_enabled = True

    async def _open_tuned_connection(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA busy_timeout = 8000;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA temp_store = MEMORY;")
        await conn.execute("PRAGMA cache_size = -8192;")
        await conn.execute(f"PRAGMA mmap_size = {self._mmap_bytes};")
        return conn

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Warm up jieba dictionary in a background thread so first FTS query doesn't stall the event loop
        await asyncio.to_thread(jieba.initialize)
        async with self.connect() as conn:
            await conn.execute("PRAGMA journal_mode = WAL;")
            await conn.execute("PRAGMA wal_autocheckpoint = 1000;")
            await conn.executescript(SCHEMA_SQL)
            # Serialize migrations and roll back all new columns/indexes together.
            await conn.execute("BEGIN IMMEDIATE")
            # Safe additive migrations for pre-existing databases
            cur = await conn.execute("PRAGMA table_info(todos)")
            todo_cols = {r["name"] for r in await cur.fetchall()}
            if "is_manual" not in todo_cols:
                await conn.execute("ALTER TABLE todos ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0")

            icur = await conn.execute("PRAGMA table_info(items)")
            item_cols = {r["name"] for r in await icur.fetchall()}
            for name, spec in (("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                               ("retry_at", "REAL"), ("retry_reparse", "INTEGER NOT NULL DEFAULT 1")):
                if name not in item_cols:
                    await conn.execute(f"ALTER TABLE items ADD COLUMN {name} {spec}")
            if "canonical_url" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN canonical_url TEXT")
            if "remind_at" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN remind_at TEXT")
            if "last_reviewed_at" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN last_reviewed_at TEXT")
            if "quality_level" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN quality_level TEXT")
            if "signal_score" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN signal_score INTEGER")
            if "quality_audit_json" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN quality_audit_json TEXT")
            if "quality_override" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN quality_override INTEGER NOT NULL DEFAULT 0")
            if "completed_at" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN completed_at TEXT")
            if "has_snapshot" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN has_snapshot INTEGER NOT NULL DEFAULT 0")
            if "review_count" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN review_count INTEGER NOT NULL DEFAULT 0")

            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_canonical_url ON items(canonical_url, created_at DESC) "
                "WHERE canonical_url IS NOT NULL"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_remind_at ON items(remind_at) "
                "WHERE remind_at IS NOT NULL"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_quality ON items(quality_level, is_archived, created_at DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_completed_at ON items(completed_at DESC) "
                "WHERE completed_at IS NOT NULL"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_item_entities_covering "
                "ON item_entities(entity_key, item_id, entity_name, entity_type)"
            )

            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_active_quality "
                "ON items(is_archived, status, quality_level, created_at DESC, quality_override)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_study_notes ON study_reviews(seq DESC) WHERE reflection != ''"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_todo_order "
                "ON todos(is_completed, (due_date IS NULL), due_date, created_at DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_summary "
                "ON token_usage(operation, model, created_at, prompt_tokens, completion_tokens, total_tokens)"
            )
            # The index and its migration marker must commit together, including on retry.
            marker = await conn.execute("SELECT tags_indexed FROM feed_state WHERE id = 1")
            if not (await marker.fetchone())[0]:
                await conn.execute("""
                    INSERT OR IGNORE INTO item_tags (item_id, tag, is_archived, created_at)
                    SELECT i.id, j.value, i.is_archived, i.created_at
                    FROM items i, json_each(CASE WHEN json_valid(i.tags_json) THEN i.tags_json ELSE '[]' END) j
                    WHERE j.type = 'text' AND j.value != ''
                """)
                await conn.execute("UPDATE feed_state SET tags_indexed = 1 WHERE id = 1")

            # Backfill completed_at for existing completed/degraded rows so poll_events tracks true completions
            await conn.execute(
                """
                UPDATE items
                SET completed_at = COALESCE(updated_at, created_at)
                WHERE status IN ('completed', 'degraded') AND completed_at IS NULL
                """
            )
            # Backfill has_snapshot once so list/search/review queries never need to parse parsed_meta_json
            await conn.execute(
                """
                UPDATE items
                SET has_snapshot = 1
                WHERE has_snapshot = 0
                  AND parsed_meta_json IS NOT NULL
                  AND json_valid(parsed_meta_json)
                  AND json_extract(parsed_meta_json, '$.snapshot_path') IS NOT NULL
                  AND json_extract(parsed_meta_json, '$.snapshot_path') != ''
                """
            )

            # Backfill canonical_url for legacy rows using executemany
            from app.core.url_norm import normalize_url

            bcur = await conn.execute(
                "SELECT id, raw_url FROM items WHERE raw_url LIKE 'http%' AND canonical_url IS NULL"
            )
            legacy_rows = await bcur.fetchall()
            updates = []
            for lr in legacy_rows:
                canon = normalize_url(lr["raw_url"])
                if canon:
                    updates.append((canon, lr["id"]))
            if updates:
                await conn.executemany("UPDATE items SET canonical_url = ? WHERE id = ?", updates)

            await conn.execute("""
                CREATE TABLE IF NOT EXISTS ingest_receipts (
                    external_msg_id TEXT PRIMARY KEY,
                    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE
                ) WITHOUT ROWID
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_receipts_item ON ingest_receipts(item_id)")
            # Historical duplicates, forced copies and uploaded media are legitimate.
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_receipts_item ON ingest_receipts(item_id)")
            # Designate only one existing row per URL, never delete or merge old data.
            if "dedup_primary" not in item_cols:
                await conn.execute("ALTER TABLE items ADD COLUMN dedup_primary INTEGER NOT NULL DEFAULT 0")
                await conn.execute("""
                    UPDATE items SET dedup_primary=1 WHERE rowid IN (
                        SELECT MAX(rowid) FROM items WHERE canonical_url IS NOT NULL GROUP BY canonical_url
                    )
                """)
            await conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_ingest_primary
                ON items(canonical_url) WHERE canonical_url IS NOT NULL AND dedup_primary=1
            """)
            # Align items_fts.rowid with items.rowid once so all future FTS updates/deletes are O(log N) seeks
            mcur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM items i
                LEFT JOIN items_fts f ON f.rowid = i.rowid AND f.item_id = i.id
                WHERE f.rowid IS NULL
                """
            )
            misaligned = int((await mcur.fetchone())["cnt"])
            if misaligned > 0:
                # item_id is UNINDEXED in FTS5. Stage one linear scan in a keyed table
                # instead of joining every item to a full scan of the virtual table.
                await conn.execute("""
                    CREATE TEMP TABLE old_segments (
                        item_id TEXT PRIMARY KEY, title_seg TEXT, summary_seg TEXT, tags_seg TEXT
                    ) WITHOUT ROWID
                """)
                await conn.execute("""
                    INSERT OR REPLACE INTO old_segments
                    SELECT item_id, title_seg, summary_seg, tags_seg FROM items_fts WHERE item_id IS NOT NULL ORDER BY rowid
                """)
                await conn.execute("DELETE FROM items_fts")
                await conn.execute("""
                    INSERT INTO items_fts(rowid, item_id, title_seg, summary_seg, tags_seg)
                    SELECT i.rowid, i.id, COALESCE(f.title_seg, ''), COALESCE(f.summary_seg, ''),
                           COALESCE(f.tags_seg, '')
                    FROM items i LEFT JOIN old_segments f ON f.item_id = i.id
                """)
                await conn.execute("DROP TABLE old_segments")
                logger.info("Repaired %d misaligned search rows", misaligned)
            await conn.commit()

        if self._pool_enabled and self._observer is None:
            self._observer_lock = asyncio.Lock()
            self._observer = await self._open_tuned_connection()
            await self._observer.execute("PRAGMA query_only = ON")

    async def optimize_db(self) -> dict[str, int | str]:
        """Run PRAGMA optimize + WAL checkpoint(TRUNCATE) and return compact DB diagnostics."""
        async with self.connect() as conn:
            await conn.execute("PRAGMA optimize;")
            chk_cur = await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            chk = await chk_cur.fetchone()
            pc_cur = await conn.execute("PRAGMA page_count;")
            page_count = int((await pc_cur.fetchone())[0])
            ps_cur = await conn.execute("PRAGMA page_size;")
            page_size = int((await ps_cur.fetchone())[0])
            fl_cur = await conn.execute("PRAGMA freelist_count;")
            freelist = int((await fl_cur.fetchone())[0])
            cnt_cur = await conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM items) AS items_cnt,
                    (SELECT COUNT(*) FROM item_entities) AS entities_cnt,
                    (SELECT COUNT(*) FROM todos) AS todos_cnt,
                    (SELECT COUNT(*) FROM digests) AS digests_cnt,
                    (SELECT COUNT(*) FROM dossiers) AS dossiers_cnt
                """
            )
            cnts = await cnt_cur.fetchone()
        wal_path = Path(str(self.db_path) + "-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
        return {
            "db_size_bytes": page_count * page_size,
            "wal_size_bytes": wal_bytes,
            "page_count": page_count,
            "freelist_pages": freelist,
            "checkpoint_busy": int(chk[0]) if chk else 0,
            "items_count": int(cnts["items_cnt"]),
            "entities_count": int(cnts["entities_cnt"]),
            "todos_count": int(cnts["todos_cnt"]),
            "digests_count": int(cnts["digests_cnt"]),
            "dossiers_count": int(cnts["dossiers_cnt"]),
            "pool_size": len(self._pool),
            "pool_capacity": self._max_pool_size,
            "data_version": self.data_version,
        }

    async def close(self) -> None:
        """Optimize query planner stats and close all pooled SQLite connections cleanly."""
        self._pool_enabled = False
        conns = list(self._pool)
        if self._observer is not None:
            lock = self._observer_lock
            if lock is not None:
                async with lock:
                    if self._observer is not None:
                        await self._observer.close()
                        self._observer = None
            else:
                await self._observer.close()
                self._observer = None
        self._observer_lock = None
        self.read_cache.clear()
        self._pool.clear()
        self._pool_loop = None
        for idx, conn in enumerate(conns):
            try:
                if idx == 0:
                    await conn.execute("PRAGMA optimize;")
            except Exception:
                pass
            try:
                await conn.close()
            except Exception:
                pass

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[aiosqlite.Connection]:
        loop = asyncio.get_running_loop()
        if self._pool_loop is not loop:
            self._pool.clear()
            self._pool_loop = loop

        conn: aiosqlite.Connection | None = None
        if self._pool_enabled and self._pool:
            conn = self._pool.pop()

        if conn is None:
            conn = await self._open_tuned_connection()

        broken = False
        try:
            yield conn
        except (Exception, asyncio.CancelledError):
            broken = True
            try:
                await conn.rollback()
            except Exception:
                pass
            raise
        finally:
            if not broken:
                try:
                    if conn.in_transaction:
                        await conn.rollback()
                except Exception:
                    broken = True

            if (
                self._pool_enabled
                and not broken
                and self._pool_loop is loop
                and len(self._pool) < self._max_pool_size
            ):
                self._pool.append(conn)
            else:
                try:
                    await conn.close()
                except Exception:
                    pass

    async def prepare_fts_segments(
        self,
        title: str | None,
        summary_text: str | None,
        tags_text: str | None,
    ) -> tuple[str, str, str]:
        """Pre-tokenize FTS fields off-thread BEFORE acquiring a SQLite write lock."""
        return await asyncio.to_thread(
            lambda: (
                segment_for_fts(title),
                segment_for_fts(summary_text),
                segment_for_fts(tags_text),
            )
        )

    async def write_item_fts(
        self,
        conn: aiosqlite.Connection,
        item_id: str,
        title_seg: str,
        summary_seg: str,
        tags_seg: str,
        item_rowid: int | None = None,
    ) -> None:
        """Write pre-tokenized FTS5 entry using O(log N) rowid seek aligned to items.rowid."""
        rid = item_rowid
        if rid is None:
            rcur = await conn.execute("SELECT rowid FROM items WHERE id = ?", (item_id,))
            row = await rcur.fetchone()
            rid = int(row[0]) if row else None
        if rid is not None:
            await conn.execute("DELETE FROM items_fts WHERE rowid = ?", (rid,))
            await conn.execute(
                """
                INSERT INTO items_fts (rowid, item_id, title_seg, summary_seg, tags_seg)
                VALUES (?, ?, ?, ?, ?)
                """,
                (rid, item_id, title_seg, summary_seg, tags_seg),
            )
        # Do not append orphan documents when a job finishes after deletion.

    async def sync_item_fts(
        self,
        conn: aiosqlite.Connection,
        item_id: str,
        title: str | None,
        summary_text: str | None,
        tags_text: str | None,
    ) -> None:
        title_seg, summary_seg, tags_seg = await self.prepare_fts_segments(title, summary_text, tags_text)
        await self.write_item_fts(conn, item_id, title_seg, summary_seg, tags_seg)

    async def delete_item_fts(
        self,
        conn: aiosqlite.Connection,
        item_id: str,
        item_rowid: int | None = None,
    ) -> None:
        rid = item_rowid
        if rid is None:
            rcur = await conn.execute("SELECT rowid FROM items WHERE id = ?", (item_id,))
            row = await rcur.fetchone()
            rid = int(row[0]) if row else None
        if rid is not None:
            await conn.execute("DELETE FROM items_fts WHERE rowid = ?", (rid,))
        else:
            await conn.execute("DELETE FROM items_fts WHERE item_id = ?", (item_id,))
