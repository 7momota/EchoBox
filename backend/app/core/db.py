from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import sys
import threading
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator

import aiosqlite
import jieba

from app.core.response_cache import ResponseCache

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
CREATE INDEX IF NOT EXISTS idx_items_source_seek ON items(source_type, is_archived, created_at DESC, id DESC);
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
    tags_indexed INTEGER NOT NULL DEFAULT 0,
    facets_indexed INTEGER NOT NULL DEFAULT 0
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
CREATE INDEX IF NOT EXISTS idx_items_starred_seek ON items(is_starred, is_archived, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category, is_archived, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_category_seek ON items(category, is_archived, created_at DESC, id DESC);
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

-- V4.6 Multi-Platform Keyword Radar (HeyBox / PerfectWorld / Bilibili / Xiaohongshu / Douyin)
CREATE TABLE IF NOT EXISTS radar_queries (
    id                      TEXT PRIMARY KEY,
    name                    TEXT NOT NULL,
    keywords                TEXT NOT NULL,
    keyword_exclude         TEXT NOT NULL DEFAULT '',
    platforms_json          TEXT NOT NULL DEFAULT '["heybox","perfectworld","bilibili","xiaohongshu","douyin"]',
    collection_id           TEXT,
    is_enabled              INTEGER NOT NULL DEFAULT 1,
    poll_interval_min       INTEGER NOT NULL DEFAULT 60,
    max_items_per_platform  INTEGER NOT NULL DEFAULT 5,
    last_checked_at         TEXT,
    last_status             TEXT DEFAULT 'idle',
    last_error              TEXT,
    platform_status_json    TEXT NOT NULL DEFAULT '{}',
    total_ingested          INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_radar_queries_enabled ON radar_queries(is_enabled, last_checked_at);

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

CREATE TABLE IF NOT EXISTS facet_quality_counts (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    caution_cnt INTEGER NOT NULL DEFAULT 0,
    low_cnt INTEGER NOT NULL DEFAULT 0,
    unaudited_cnt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS facet_category_counts (
    category TEXT PRIMARY KEY, cnt INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_facet_cat_rank ON facet_category_counts(cnt DESC, category ASC);
CREATE TABLE IF NOT EXISTS facet_tag_counts (
    tag_name TEXT PRIMARY KEY, cnt INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_facet_tag_rank ON facet_tag_counts(cnt DESC, tag_name ASC);
CREATE TABLE IF NOT EXISTS platform_counts (
    st TEXT PRIMARY KEY, total INTEGER NOT NULL, high_c INTEGER NOT NULL, normal_c INTEGER NOT NULL,
    low_c INTEGER NOT NULL, caution_c INTEGER NOT NULL, score_sum INTEGER NOT NULL, score_n INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS entity_stats (
    entity_key TEXT PRIMARY KEY, entity_name TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'concept', item_count INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_entity_stats_rank ON entity_stats(item_count DESC, entity_name ASC);
CREATE INDEX IF NOT EXISTS idx_entity_stats_key_rank ON entity_stats(item_count DESC, entity_key ASC);

-- Only active links participate in the ranked neighborhood, while
-- entity_stats also counts archived links. Keep the two scopes separate.
CREATE TABLE IF NOT EXISTS entity_rank (
    entity_key TEXT NOT NULL, score INTEGER NOT NULL, created_at TEXT NOT NULL, item_id TEXT NOT NULL,
    PRIMARY KEY(entity_key, score DESC, created_at DESC, item_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_entity_rank_item ON entity_rank(item_id, entity_key);

CREATE TRIGGER IF NOT EXISTS items_rank_change AFTER UPDATE OF signal_score, created_at, is_archived ON items
WHEN OLD.signal_score IS NOT NEW.signal_score OR OLD.created_at != NEW.created_at
    OR OLD.is_archived != NEW.is_archived
BEGIN
    DELETE FROM entity_rank WHERE item_id = OLD.id;
    INSERT INTO entity_rank SELECT entity_key, COALESCE(NEW.signal_score,3), NEW.created_at, NEW.id
        FROM item_entities WHERE item_id = NEW.id AND NEW.is_archived = 0;
END;

-- Delete explicitly even for external connections with foreign_keys OFF.
-- Child triggers own the decrements. A subsequent cascade finds no rows.
CREATE TRIGGER IF NOT EXISTS items_stats_delete BEFORE DELETE ON items BEGIN
    DELETE FROM item_tags WHERE item_id = OLD.id;
    DELETE FROM item_entities WHERE item_id = OLD.id;
END;

CREATE INDEX IF NOT EXISTS idx_auto_rules_enabled ON auto_rules(is_enabled, priority ASC);

CREATE TABLE IF NOT EXISTS item_ai_results (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    result_kind TEXT NOT NULL,
    lens TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    model_key TEXT NOT NULL,
    result_json TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'completed', 'failed')),
    error_code TEXT,
    generation INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(item_id, result_kind, lens, input_hash, prompt_hash, model_key)
);
CREATE INDEX IF NOT EXISTS idx_item_ai_results_lookup
ON item_ai_results(item_id, result_kind, lens, updated_at DESC);

CREATE TABLE IF NOT EXISTS item_ai_directives (
    item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    directive_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# UPDATE removes the previous contribution and applies the new one in the
# same statement. Only constant schema fragments are interpolated here.
def _summary_triggers(table: str, columns: str, remove: str, add: str, *, when: str = "") -> str:
    drop_change = f"DROP TRIGGER IF EXISTS {table}_stats_change;\n    " if when else ""
    when_clause = f"\n    WHEN {when}" if when else ""
    return f"""
    CREATE TRIGGER IF NOT EXISTS {table}_stats_add AFTER INSERT ON {table}
    BEGIN {add} END;
    CREATE TRIGGER IF NOT EXISTS {table}_stats_remove AFTER DELETE ON {table}
    BEGIN {remove} END;
    {drop_change}CREATE TRIGGER IF NOT EXISTS {table}_stats_change AFTER UPDATE OF {columns} ON {table}{when_clause}
    BEGIN {remove} {add} END;
    """


def _quality_delta(row: str, sign: str) -> str:
    return f"""
    UPDATE facet_quality_counts SET
        caution_cnt = caution_cnt {sign} ({row}.quality_level IS 'caution'),
        low_cnt = low_cnt {sign} ({row}.quality_level IS 'low'),
        unaudited_cnt = unaudited_cnt {sign} ({row}.quality_level IS NULL
            AND {row}.status IN ('completed', 'degraded') AND COALESCE({row}.quality_override, 0) = 0)
    WHERE id = 1 AND {row}.is_archived = 0;
    """


SCHEMA_SQL += _summary_triggers(
    "items", "category, is_archived, quality_level, status, quality_override, signal_score, source_type",
    _quality_delta("OLD", "-") + """
    UPDATE platform_counts SET total = total - 1,
        high_c = high_c - (OLD.quality_level IS 'high'), normal_c = normal_c - (OLD.quality_level IS 'normal'),
        low_c = low_c - (OLD.quality_level IS 'low'), caution_c = caution_c - (OLD.quality_level IS 'caution'),
        score_sum = score_sum - COALESCE(OLD.signal_score, 0), score_n = score_n - (OLD.signal_score IS NOT NULL)
    WHERE st = COALESCE(NULLIF(OLD.source_type,''),'web') AND OLD.is_archived = 0;
    DELETE FROM platform_counts WHERE st = COALESCE(NULLIF(OLD.source_type,''),'web') AND total = 0;
    UPDATE facet_category_counts SET cnt = cnt - 1
    WHERE category = COALESCE(NULLIF(TRIM(OLD.category), ''), '未分类') AND OLD.is_archived = 0;
    DELETE FROM facet_category_counts
    WHERE category = COALESCE(NULLIF(TRIM(OLD.category), ''), '未分类') AND cnt = 0;
    """,
    _quality_delta("NEW", "+") + """
    INSERT INTO platform_counts SELECT COALESCE(NULLIF(NEW.source_type,''),'web'), 1,
        NEW.quality_level IS 'high', NEW.quality_level IS 'normal',
        NEW.quality_level IS 'low', NEW.quality_level IS 'caution',
        COALESCE(NEW.signal_score, 0), NEW.signal_score IS NOT NULL
    WHERE NEW.is_archived = 0 ON CONFLICT(st) DO UPDATE SET total = total + 1,
        high_c = high_c + excluded.high_c, normal_c = normal_c + excluded.normal_c,
        low_c = low_c + excluded.low_c, caution_c = caution_c + excluded.caution_c,
        score_sum = score_sum + excluded.score_sum, score_n = score_n + excluded.score_n;
    INSERT INTO facet_category_counts SELECT COALESCE(NULLIF(TRIM(NEW.category), ''), '未分类'), 1
    WHERE NEW.is_archived = 0 ON CONFLICT(category) DO UPDATE SET cnt = cnt + 1;
    """,
    when=(
        "(OLD.is_archived = 0 OR NEW.is_archived = 0) AND ("
        "OLD.is_archived IS NOT NEW.is_archived "
        "OR OLD.source_type IS NOT NEW.source_type "
        "OR COALESCE(NULLIF(TRIM(OLD.category), ''), '未分类') "
        "!= COALESCE(NULLIF(TRIM(NEW.category), ''), '未分类') "
        "OR OLD.quality_level IS NOT NEW.quality_level "
        "OR OLD.signal_score IS NOT NEW.signal_score "
        "OR COALESCE(OLD.quality_override, 0) != COALESCE(NEW.quality_override, 0) "
        "OR (COALESCE(OLD.status, '') IN ('completed', 'degraded')) "
        "!= (COALESCE(NEW.status, '') IN ('completed', 'degraded')))"
    ),
)
SCHEMA_SQL += _summary_triggers(
    "item_tags", "tag, is_archived",
    """
    UPDATE facet_tag_counts SET cnt = cnt - 1 WHERE tag_name = TRIM(OLD.tag) AND OLD.is_archived = 0;
    DELETE FROM facet_tag_counts WHERE tag_name = TRIM(OLD.tag) AND cnt = 0;
    """,
    """
    INSERT INTO facet_tag_counts SELECT TRIM(NEW.tag), 1
    WHERE NEW.is_archived = 0 AND TRIM(NEW.tag) != ''
    ON CONFLICT(tag_name) DO UPDATE SET cnt = cnt + 1;
    """,
)
# The covering index selects the same representative as GROUP BY entity_key,
# including when a spelling/type changes or the first item is removed.
SCHEMA_SQL += _summary_triggers(
    "item_entities", "entity_key, entity_name, entity_type, item_id",
    """
    DELETE FROM entity_rank WHERE item_id = OLD.item_id AND entity_key = OLD.entity_key;
    DELETE FROM entity_stats WHERE entity_key = OLD.entity_key AND item_count = 1;
    UPDATE entity_stats SET item_count = item_count - 1,
        (entity_name, entity_type) = (SELECT entity_name, entity_type FROM item_entities
            WHERE entity_key = OLD.entity_key ORDER BY item_id LIMIT 1)
    WHERE entity_key = OLD.entity_key;
    """,
    """
    INSERT INTO entity_rank SELECT NEW.entity_key, COALESCE(signal_score,3), created_at, id
        FROM items WHERE id = NEW.item_id AND is_archived = 0;
    INSERT INTO entity_stats SELECT entity_key, entity_name, entity_type, 1 FROM item_entities
    WHERE entity_key = NEW.entity_key ORDER BY item_id LIMIT 1
    ON CONFLICT(entity_key) DO UPDATE SET item_count = item_count + 1,
        entity_name = excluded.entity_name, entity_type = excluded.entity_type;
    """,
)


async def _rebuild_summaries(conn: aiosqlite.Connection) -> None:
    for table in ("facet_quality_counts", "facet_category_counts", "facet_tag_counts", "platform_counts", "entity_rank", "entity_stats"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.execute("""
        INSERT INTO facet_quality_counts SELECT 1,
            COUNT(*) FILTER (WHERE quality_level = 'caution'),
            COUNT(*) FILTER (WHERE quality_level = 'low'),
            COUNT(*) FILTER (WHERE quality_level IS NULL AND status IN ('completed','degraded')
                                   AND COALESCE(quality_override, 0) = 0)
        FROM items WHERE is_archived = 0
    """)
    await conn.execute("""
        INSERT INTO facet_category_counts SELECT COALESCE(NULLIF(TRIM(category), ''), '未分类'), COUNT(*)
        FROM items WHERE is_archived = 0 GROUP BY 1
    """)
    await conn.execute("""
        INSERT INTO facet_tag_counts SELECT TRIM(tag), COUNT(*) FROM item_tags
        WHERE is_archived = 0 AND TRIM(tag) != '' GROUP BY 1
    """)
    await conn.execute("""
        INSERT INTO entity_rank SELECT ie.entity_key, COALESCE(i.signal_score,3), i.created_at, i.id
        FROM items i JOIN item_entities ie ON ie.item_id = i.id WHERE i.is_archived = 0
    """)
    await conn.execute("""
        INSERT INTO platform_counts SELECT COALESCE(NULLIF(source_type,''),'web'), COUNT(*),
            SUM(quality_level IS 'high'), SUM(quality_level IS 'normal'),
            SUM(quality_level IS 'low'), SUM(quality_level IS 'caution'),
            COALESCE(SUM(signal_score), 0), COUNT(signal_score)
        FROM items WHERE is_archived = 0 GROUP BY 1
    """)
    await conn.execute("""
        INSERT INTO entity_stats SELECT entity_key, entity_name, entity_type, COUNT(*)
        FROM item_entities INDEXED BY idx_item_entities_covering GROUP BY entity_key
    """)
    await conn.execute("UPDATE feed_state SET facets_indexed = 1 WHERE id = 1")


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


def _segment(text: str) -> str:
    tokens: list[str] = []
    for tok in jieba.cut_for_search(text):
        cleaned = (tok if tok.isalnum() else _CLEAN_RE.sub("", tok)).lower()
        if cleaned:
            tokens.append(cleaned)
    return " ".join(tokens)


_segment_short_cached = lru_cache(maxsize=2048)(_segment)


def segment_for_fts(text: str | None) -> str:
    """Tokenize Chinese/English text using jieba for SQLite FTS5 unicode61."""
    if not text:
        return ""
    return _segment_short_cached(text) if len(text) <= 512 else _segment(text)


def _repair_segments(row: sqlite3.Row) -> tuple[int, str, str, str, str]:
    def json_text(value: str | None) -> str:
        if not value:
            return ""
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return value

        def strings(obj):
            if isinstance(obj, str):
                yield obj
            elif isinstance(obj, (list, dict)):
                for child in obj.values() if isinstance(obj, dict) else obj:
                    yield from strings(child)

        return " ".join(strings(decoded))

    body = " ".join(filter(None, (
        row["summary_tldr"], row["parsed_content"], row["raw_text"],
        json_text(row["summary_blocks_json"]), row["user_note"],
    )))
    tags = " ".join(filter(None, (row["category"], json_text(row["tags_json"]))))
    return (row["rowid"], row["id"], segment_for_fts(row["parsed_title"]),
            segment_for_fts(body), segment_for_fts(tags))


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
        self._pool_sem: asyncio.Semaphore | None = None
        self._pool_enabled: bool = False
        self.data_version: int = 1
        self._observer: sqlite3.Connection | None = None
        self._observer_lock = threading.Lock()
        self.read_cache: dict[str, OrderedDict[tuple, bytes]] = {}
        self.response_cache = ResponseCache()
        self.device_cache: OrderedDict[tuple, int] = OrderedDict()
        self._inflight_reads: dict[tuple, asyncio.Task] = {}

    async def read_stamp(self) -> tuple[int, ...] | None:
        return self.read_stamp_sync()

    def read_stamp_sync(self) -> tuple[int, ...] | None:
        # data_version is comparable only on this connection. Never cache it.
        with self._observer_lock:
            if self._observer is None:
                return None
            row = self._observer.execute(
                "SELECT revision, data_version FROM feed_state, pragma_data_version WHERE id = 1"
            ).fetchone()
            return (*row, self.data_version) if row else None

    def bump_version(self) -> int:
        """Increment monotonic mutation version to invalidate derived read caches & weak ETags."""
        self.data_version += 1
        return self.data_version

    def enable_pool(self) -> None:
        """Enable persistent WAL connection pooling (paired with close() in app lifespan)."""
        self._pool_enabled = True

    async def _open_tuned_connection(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA busy_timeout = 8000;")
            await conn.execute("PRAGMA foreign_keys = ON;")
            await conn.execute("PRAGMA synchronous = NORMAL;")
            await conn.execute("PRAGMA temp_store = MEMORY;")
            await conn.execute("PRAGMA cache_size = -4096;")
            await conn.execute(f"PRAGMA mmap_size = {self._mmap_bytes};")
        except BaseException:
            with suppress(Exception):
                await conn.close()
            raise
        return conn

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Warm up jieba dictionary in a background thread so first FTS query doesn't stall the event loop
        await asyncio.to_thread(jieba.initialize)
        async with self.connect() as conn:
            await conn.execute("PRAGMA journal_mode = WAL;")
            await conn.execute("PRAGMA wal_autocheckpoint = 1000;")
            # executescript commits any prior transaction. Capture missing tables
            # under the same write lock as schema creation and the rebuild.
            await conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TEMP TABLE prior_tables AS SELECT name FROM sqlite_master WHERE type='table';
            """ + SCHEMA_SQL)
            prior = {r[0] for r in await conn.execute_fetchall("SELECT name FROM prior_tables")}
            await conn.execute("DROP TABLE temp.prior_tables")
            if "facets_indexed" not in {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(feed_state)")}:
                await conn.execute("ALTER TABLE feed_state ADD COLUMN facets_indexed INTEGER NOT NULL DEFAULT 0")
            # Safe additive migrations for pre-existing databases
            cur = await conn.execute("PRAGMA table_info(todos)")
            todo_cols = {r["name"] for r in await cur.fetchall()}
            if "is_manual" not in todo_cols:
                await conn.execute("ALTER TABLE todos ADD COLUMN is_manual INTEGER NOT NULL DEFAULT 0")

            icur = await conn.execute("PRAGMA table_info(items)")
            item_cols = {r["name"] for r in await icur.fetchall()}
            for name, spec in (("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                               ("retry_at", "REAL"), ("retry_reparse", "INTEGER NOT NULL DEFAULT 1"),
                               ("summary_degraded_reason", "TEXT"),
                               ("audit_status", "TEXT"), ("audit_attempts", "INTEGER NOT NULL DEFAULT 0"),
                               ("audit_next_retry_at", "TEXT"), ("audit_error", "TEXT"),
                               ("audit_input_fingerprint", "TEXT")):
                if name not in item_cols:
                    await conn.execute(f"ALTER TABLE items ADD COLUMN {name} {spec}")
            if "summary_degraded_reason" not in item_cols:
                await conn.execute(
                    "UPDATE items SET summary_degraded_reason=degraded_reason "
                    "WHERE degraded_reason='llm_json_fallback'"
                )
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
                "CREATE INDEX IF NOT EXISTS idx_items_quality_seek "
                "ON items(quality_level, is_archived, created_at DESC, id DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_trusted_feed "
                "ON items(created_at DESC, id DESC) "
                "WHERE is_archived = 0 AND (quality_level IS NULL OR quality_level NOT IN ('low', 'caution'))"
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
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_high_time ON items(created_at) WHERE quality_level='high'"
            )
            # The index and its migration marker must commit together, including on retry.
            indexed, facets = (await conn.execute_fetchall(
                "SELECT tags_indexed, facets_indexed FROM feed_state WHERE id = 1"
            ))[0]
            repair_tags = not indexed or "item_tags" not in prior
            if repair_tags:
                await conn.execute("""
                    INSERT OR IGNORE INTO item_tags (item_id, tag, is_archived, created_at)
                    SELECT i.id, j.value, i.is_archived, i.created_at
                    FROM items i, json_each(CASE WHEN json_valid(i.tags_json) THEN i.tags_json ELSE '[]' END) j
                    WHERE j.type = 'text' AND j.value != ''
                """)
                await conn.execute("UPDATE feed_state SET tags_indexed = 1 WHERE id = 1")

            required = {"facet_quality_counts", "facet_category_counts", "facet_tag_counts",
                        "item_entities", "platform_counts", "entity_rank", "entity_stats"}
            if (repair_tags or not facets or not required <= prior
                    or not await conn.execute_fetchall("SELECT 1 FROM facet_quality_counts WHERE id=1")):
                await _rebuild_summaries(conn)

            # Backfill completed_at for existing completed/degraded rows so poll_events tracks true completions
            if await conn.execute_fetchall(
                "SELECT 1 FROM items WHERE status IN ('completed', 'degraded') AND completed_at IS NULL LIMIT 1"
            ):
                await conn.execute(
                    """
                    UPDATE items
                    SET completed_at = COALESCE(updated_at, created_at)
                    WHERE status IN ('completed', 'degraded') AND completed_at IS NULL
                    """
                )
            # Backfill has_snapshot once so list/search/review queries never need to parse parsed_meta_json
            if await conn.execute_fetchall(
                """
                SELECT 1 FROM items
                WHERE has_snapshot = 0
                  AND parsed_meta_json IS NOT NULL
                  AND instr(parsed_meta_json, 'snapshot_path') > 0
                  AND json_valid(parsed_meta_json)
                  AND json_extract(parsed_meta_json, '$.snapshot_path') IS NOT NULL
                  AND json_extract(parsed_meta_json, '$.snapshot_path') != ''
                LIMIT 1
                """
            ):
                await conn.execute(
                    """
                    UPDATE items
                    SET has_snapshot = 1
                    WHERE has_snapshot = 0
                      AND parsed_meta_json IS NOT NULL
                      AND instr(parsed_meta_json, 'snapshot_path') > 0
                      AND json_valid(parsed_meta_json)
                      AND json_extract(parsed_meta_json, '$.snapshot_path') IS NOT NULL
                      AND json_extract(parsed_meta_json, '$.snapshot_path') != ''
                    """
                )

            # Backfill canonical_url for legacy rows using executemany
            if await conn.execute_fetchall(
                "SELECT 1 FROM items WHERE raw_url LIKE 'http%' AND canonical_url IS NULL LIMIT 1"
            ):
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
                # Empty placeholders carry no search terms. Rebuild them like missing rows.
                await conn.execute("""
                    DELETE FROM old_segments WHERE COALESCE(title_seg, '') = ''
                        AND COALESCE(summary_seg, '') = '' AND COALESCE(tags_seg, '') = ''
                """)
                await conn.execute("DELETE FROM items_fts")
                await conn.execute("""
                    INSERT INTO items_fts(rowid, item_id, title_seg, summary_seg, tags_seg)
                    SELECT i.rowid, i.id, f.title_seg, f.summary_seg, f.tags_seg
                    FROM items i JOIN old_segments f ON f.item_id = i.id
                """)
                async with conn.execute("""
                    SELECT i.rowid, i.id, i.parsed_title, i.summary_tldr, i.parsed_content,
                           i.raw_text, i.summary_blocks_json, i.user_note, i.category, i.tags_json
                    FROM items i LEFT JOIN old_segments f ON f.item_id = i.id
                    WHERE f.item_id IS NULL
                """) as missing:
                    while rows := await missing.fetchmany(32):
                        segments = await asyncio.to_thread(list, map(_repair_segments, rows))
                        await conn.executemany("""
                            INSERT INTO items_fts(rowid, item_id, title_seg, summary_seg, tags_seg)
                            VALUES (?, ?, ?, ?, ?)
                        """, segments)
                await conn.execute("DROP TABLE old_segments")
                logger.info("Repaired %d misaligned search rows", misaligned)
            await conn.commit()

        if self._pool_enabled and self._observer is None:
            observer = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro",
                                       uri=True, check_same_thread=False)
            try:
                observer.execute("PRAGMA query_only = ON")
                observer.execute("PRAGMA busy_timeout = 1000")
            except Exception:
                observer.close()
                raise
            self._observer = observer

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
        with self._observer_lock:
            if self._observer is not None:
                self._observer.close()
                self._observer = None
            self.bump_version()
        self.response_cache.clear()
        self.device_cache.clear()
        self.read_cache.clear()
        self._inflight_reads.clear()
        self._pool.clear()
        self._pool_loop = None
        self._pool_sem = None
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
            stale_conns = list(self._pool)
            self._pool.clear()
            # aiosqlite 0.22 queues SQLite close on its owning worker before
            # stopping it. This also works after the previous loop has closed.
            for stale in stale_conns:
                with suppress(Exception):
                    stale.stop()
            self._pool_loop = loop
            self._pool_sem = asyncio.Semaphore(self._max_pool_size)
        elif self._pool_sem is None:
            self._pool_sem = asyncio.Semaphore(self._max_pool_size)

        sem = self._pool_sem
        await sem.acquire()
        conn: aiosqlite.Connection | None = None
        try:
            if self._pool_enabled and self._pool:
                conn = self._pool.pop()

            if conn is None:
                conn = await self._open_tuned_connection()
        except BaseException:
            sem.release()
            raise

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
            try:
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
            finally:
                sem.release()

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
