from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.tz import get_local_tz
from app.models.domain import new_id
from app.models.study import (
    CoachRequest, CoachResponse, Evidence, PriorThought, Rating, ReviewRequest,
    StudyCard, StudyEntry, StudyPlan, StudySource,
)
from app.services.llm_service import LLMService


class ReviewConflict(Exception):
    """A different device saved a review while this card was open."""


_ELIGIBLE = """
    i.is_archived = 0 AND i.status IN ('completed','degraded')
    AND COALESCE(i.quality_level, '') NOT IN ('low','caution')
    AND (length(trim(i.summary_tldr)) > 0 OR length(trim(substr(i.parsed_content, 1, 500))) > 0
         OR length(trim(substr(i.raw_text, 1, 500))) > 0)
"""
_LATEST = "NOT EXISTS (SELECT 1 FROM study_reviews n WHERE n.item_id = r.item_id AND n.seq > r.seq)"
_SOURCES = """
    i.id, i.source_type, i.created_at, i.parsed_title, i.category, i.tags_json,
    i.is_read, i.is_starred, i.canonical_url, i.signal_score,
    substr(i.summary_tldr, 1, 600) AS summary, substr(i.summary_blocks_json, 1, 64000) AS blocks,
    substr(COALESCE(NULLIF(i.parsed_content, ''), i.raw_text), 1, 3000) AS content
"""
_ENTRY = f"""
    SELECT r.*, COALESCE(NULLIF(i.parsed_title, ''), '未命名收藏') AS title,
           p.parsed_title AS peer_title, t.title AS action, ({_LATEST}) AS latest,
           CASE WHEN {_ELIGIBLE} THEN 1 ELSE 0 END AS available
    FROM study_reviews r JOIN items i ON i.id = r.item_id
    LEFT JOIN items p ON p.id = r.peer_id
    LEFT JOIN todos t ON t.id = r.todo_id
"""
_GENERIC = {"其他", "未分类", "知识", "干货", "推荐", "视频", "收藏", "教程", "文章", "网页",
            "分享", "笔记", "新闻", "工具", "综合", "学习", "日常", "原创", "技术", "链接"}


def _stamp(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(s: Any, limit: int) -> str:
    if not isinstance(s, str):
        return ""
    clean = " ".join(s.split())
    return clean[:limit - 1] + "…" if len(clean) > limit else clean


# Normalize only for matching. Always return a single slice of the supplied passage.
_QUOTE_PUNCT = str.maketrans({"。": ".", "“": '"', "”": '"', "‘": "'", "’": "'"})


def _quote_key(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).translate(_QUOTE_PUNCT).split())


def _verified_quote(quote: Any, texts: list[str], limit: int = 120) -> str | None:
    if not isinstance(quote, str) or not 5 <= len(quote.strip()) <= limit:
        return None
    quote = quote.strip()
    if any(quote in text for text in texts):
        return quote
    key = _quote_key(quote)
    if not key:
        return None
    # Decomposed offsets also handle expansions (e.g. ligatures) and combining accents.
    needle = unicodedata.normalize("NFKD", key)
    for text in texts:
        chars, offsets = [], []
        for i, ch in enumerate(text):
            for unit in unicodedata.normalize("NFKD", ch).translate(_QUOTE_PUNCT):
                if not unit.isspace():
                    chars.append(unit)
                    offsets.append(i)
        normalized = "".join(chars)
        start = normalized.find(needle)
        while start >= 0:
            original = text[offsets[start]:offsets[start + len(needle) - 1] + 1]
            # A partial match inside a multi-character expansion is not a real quote.
            if 5 <= len(original) <= limit and _quote_key(original) == key:
                return original
            start = normalized.find(needle, start + 1)
    return None


def _json(raw: str | None, default: Any) -> Any:
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (ValueError, TypeError):
        return default


def _useful(k: str) -> bool:
    return 2 <= len(k) <= 32 and k not in _GENERIC and not k.isdecimal() and "://" not in k


def _tags(raw: str | None) -> list[str]:
    tags = (s.strip() for s in _json(raw, []) if isinstance(s, str))
    return list(dict.fromkeys(s for s in tags if _useful(s)))[:6]


def _source(row: aiosqlite.Row) -> StudySource:
    tags = _tags(row["tags_json"])
    points: list[str] = []
    blocks = _json(row["blocks"], {}).get("blocks") or []
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict) or block.get("type") not in ("key_points", "timeline"):
            continue
        items = block.get("items")
        for p in items if isinstance(items, list) else []:
            value = p.get("summary") if isinstance(p, dict) else p
            line = value.strip()[:180] if isinstance(value, str) else ""
            if line and line not in points:
                points.append(line)
            if len(points) == 3:
                break
        if len(points) == 3:
            break
    body = (row["content"] or "").strip()[:3000]
    # Quote a contiguous passage from the saved text. Keep summary and source separate.
    paragraphs = re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+", body)
    options = [s.strip() for s in paragraphs if len(s.strip()) >= 12 and not s.startswith("http")]
    passage = max(options, key=lambda s: sum(k.lower() in s.lower() for k in tags), default=body)
    return StudySource(
        id=row["id"], title=_text(row["parsed_title"], 124) or "未命名收藏",
        source_type=row["source_type"], created_at=row["created_at"],
        summary=(row["summary"] or "").strip()[:360], excerpt=passage[:260],
        keywords=tags, points=points,
    )


def _intervals(prev: aiosqlite.Row | None) -> dict[Rating, int]:
    days = prev["interval_days"] if prev else 0
    return {"again": 1, "partial": min(21, max(2, (days * 3 + 2) // 4)),
            "clear": min(90, max(4, days * 2))}


async def _one(conn: aiosqlite.Connection, query: str, params: tuple = ()) -> aiosqlite.Row | None:
    async with conn.execute(query, params) as cur:
        return await cur.fetchone()


async def _all(conn: aiosqlite.Connection, query: str, params: tuple = ()) -> list[aiosqlite.Row]:
    async with conn.execute(query, params) as cur:
        return list(await cur.fetchall())


class StudyService:
    """Private practice using stored sources. Only the explicit coach request can contact an LLM."""

    def __init__(self, db: Database, llm: LLMService, tz_name: str) -> None:
        self.db = db
        self.llm = llm
        self.tz = get_local_tz(tz_name)

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    async def _row(self, conn: aiosqlite.Connection, item_id: str) -> aiosqlite.Row:
        row = await _one(conn, f"SELECT {_SOURCES} FROM items i WHERE i.id = ? AND {_ELIGIBLE}", (item_id,))
        if not row:
            raise LookupError("此收藏不可研读，请检查归档、质量或解析状态")
        return row

    async def _peer(self, conn: aiosqlite.Connection, row: aiosqlite.Row, source: StudySource):
        # Bound both sides of common topics. Avoid a self-join over every item tagged "AI".
        entities = await _all(conn, """
            SELECT entity_key, entity_name FROM item_entities
            WHERE item_id = ? ORDER BY weight DESC, entity_key LIMIT 10
        """, (row["id"],))
        keys = [(e["entity_key"], e["entity_name"]) for e in entities if _useful(e["entity_name"])][:5]
        pieces: list[str] = []
        params: list[str] = []
        for tag in source.keywords[:5]:
            pieces.append("""SELECT * FROM (
                SELECT item_id, tag AS label, 2 AS weight FROM item_tags
                WHERE tag = ? AND is_archived = 0 ORDER BY created_at DESC, item_id DESC LIMIT 36
            )""")
            params.append(tag)
        for key, name in keys:
            pieces.append("""SELECT * FROM (
                SELECT item_id, ? AS label, 3 AS weight FROM item_entities
                WHERE entity_key = ? ORDER BY item_id DESC LIMIT 36
            )""")
            params.extend((name, key))
        if not pieces:
            return None, []
        peer = await _one(conn, f"""
            WITH hits AS ({" UNION ALL ".join(pieces)}),
            grouped AS (
                SELECT item_id, label, MAX(weight) AS w FROM hits GROUP BY item_id, label
            )
            SELECT i.id, json_group_array(g.label) AS shared, SUM(g.w) AS relevance
            FROM grouped g JOIN items i ON i.id = g.item_id
            WHERE i.id != ? AND {_ELIGIBLE}
              AND (? IS NULL OR i.canonical_url IS NULL OR i.canonical_url != ?)
              AND COALESCE(i.parsed_title, '') != ?
            GROUP BY i.id
            ORDER BY relevance DESC, (i.source_type != ?) DESC, (i.created_at < ?) DESC,
                     i.signal_score DESC, i.created_at DESC, i.id DESC LIMIT 1
        """, (*params, row["id"], row["canonical_url"], row["canonical_url"],
              row["parsed_title"] or "", row["source_type"], row["created_at"]))
        if not peer:
            return None, []
        other = await self._row(conn, peer["id"])
        return _source(other), _json(peer["shared"], [])[:3]

    async def _revisit(
        self, conn: aiosqlite.Connection, candidates: dict[str, aiosqlite.Row], queued: set[str],
    ) -> tuple[str, str, PriorThought] | None:
        """Offer one new source for a prior thought without scanning the entire library."""
        notes = await _all(conn, f"""
            SELECT r.item_id, r.created_at, r.reflection, i.tags_json, i.parsed_title, i.canonical_url
            FROM (SELECT item_id, created_at, reflection FROM study_reviews
                  WHERE reflection != '' ORDER BY seq DESC LIMIT 60) r
            JOIN items i ON i.id = r.item_id WHERE {_ELIGIBLE}
            ORDER BY r.created_at DESC
        """)
        # Common umbrella terms alone are insufficient evidence of a connection.
        broad = {"AI", "人工智能", "学习方法", "读书笔记", "知识管理", "效率", "软件开发", "大模型"}
        choices = []
        seen = set(queued)
        fresh = [(item, set(_tags(item["tags_json"]))) for item in candidates.values()]
        for note in notes:
            if note["item_id"] in seen:
                continue
            seen.add(note["item_id"])
            tags = set(_tags(note["tags_json"]))
            for item, labels in fresh:
                if item["created_at"] <= note["created_at"]:
                    continue
                if item["canonical_url"] and item["canonical_url"] == note["canonical_url"]:
                    continue
                if (item["parsed_title"] or "").strip() == (note["parsed_title"] or "").strip():
                    continue
                common = tags & labels
                if not common - broad:
                    continue
                rank = (len(common - broad), len(common), bool(item["is_starred"]),
                        item["created_at"], note["created_at"], item["id"], note["item_id"])
                choices.append((rank, item["id"], note))
        if not choices:
            return None
        _, iid, note = max(choices, key=lambda match: match[0])
        prior = PriorThought(created_at=note["created_at"], reflection=note["reflection"])
        return iid, note["item_id"], prior

    async def _card(
        self, conn: aiosqlite.Connection, item_id: str, reason: str,
        peer_id: str | None = None, revisit: PriorThought | None = None,
        *, batch: dict | None = None,
    ) -> StudyCard:
        if batch is not None:
            row, prev = batch[item_id]
        else:
            row = await self._row(conn, item_id)
            prev = await _one(conn, "SELECT * FROM study_reviews WHERE item_id = ? ORDER BY seq DESC LIMIT 1",
                              (item_id,))
        source = _source(row)
        if peer_id is not None:
            if peer_id == item_id:
                raise ValueError("对读需要两篇不同的收藏")
            peer = _source(await self._row(conn, peer_id))
            shared = [k for k in source.keywords if k in peer.keywords][:3]
        else:
            peer, shared = await self._peer(conn, row, source)
        subject = (shared or source.keywords or [""])[0]
        if revisit:
            prompt = "这份新材料会改变你上次的判断吗？写下新证据或仍然缺少的条件。"
        elif peer and not shared:
            prompt = "两篇材料各自依据什么？先写下判断，再看结论能否相互支持。"
        elif shared:
            prompt = f"这篇内容里，关于「{subject}」的哪个判断最重要？它在什么条件下成立？"
        elif subject:
            prompt = f"你会怎样向朋友解释「{subject}」？试着举出一个用法。"
        else:
            prompt = "不用看摘要，试着说出一个你想保留的观点，以及它的依据。"
        return StudyCard(source=source, reason=reason, prompt=prompt, peer=peer, shared=shared,
                         previous_id=prev["id"] if prev else None,
                         previous_reflection=prev["reflection"] if prev else "",
                         revisit=revisit, intervals=_intervals(prev))

    async def card(self, item_id: str, peer_id: str | None = None) -> StudyCard:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            return await self._card(conn, item_id, "自选对读" if peer_id else "自主研读", peer_id)

    @cached_read(6, http_route="plan", clock=lambda s: s._now().replace(second=0, microsecond=0))
    async def today(self, limit: int = 3) -> StudyPlan:
        now = self._now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        limit = min(6, max(1, limit))
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            recent = await _all(conn, "SELECT item_id, created_at FROM study_reviews WHERE created_at >= ?",
                                (_stamp(midnight - timedelta(days=6)),))
            week = [set() for _ in range(7)]
            for r in recent:
                day = datetime.fromisoformat(r["created_at"]).astimezone(self.tz).date()
                offset = (now.date() - day).days
                if 0 <= offset <= 6:
                    week[6 - offset].add(r["item_id"])
            notes = await _one(conn, "SELECT COUNT(*) FROM study_reviews WHERE reflection != ''")
            assert notes is not None
            due_rows = await _all(conn, f"""
                SELECT r.item_id, r.rating, COUNT(*) OVER() AS total
                FROM study_reviews r JOIN items i ON i.id = r.item_id
                WHERE r.due_at <= ? AND {_LATEST} AND {_ELIGIBLE}
                ORDER BY r.due_at, r.seq LIMIT ?
            """, (_stamp(now), limit))
            queue = [(r["item_id"], "上次没记住" if r["rating"] == "again" else "到期复习") for r in due_rows]
            followup = None
            if len(queue) < limit:
                candidates: dict[str, aiosqlite.Row] = {}
                for scope, order in [("AND i.is_starred=1", "DESC"), ("", "DESC"), ("", "ASC")]:
                    pool = await _all(conn, f"""
                        SELECT i.id, i.source_type, i.category, i.created_at, i.is_read, i.is_starred,
                               i.tags_json, i.parsed_title, i.canonical_url,
                               COALESCE(i.signal_score, 0) AS score
                        FROM items i WHERE {_ELIGIBLE} {scope}
                        AND NOT EXISTS (SELECT 1 FROM study_reviews r WHERE r.item_id = i.id)
                        ORDER BY i.created_at {order}, i.id {order} LIMIT 18
                    """)
                    candidates.update((r["id"], r) for r in pool)
                used_sources: Counter[str] = Counter()
                used_categories: Counter[str] = Counter()
                if notes[0] and candidates:
                    followup = await self._revisit(conn, candidates, {iid for iid, _ in queue})
                    if followup:
                        iid, _, _ = followup
                        selected = candidates.pop(iid)
                        queue.append((iid, "观点回访"))
                        used_sources[selected["source_type"]] += 1
                        used_categories[selected["category"]] += 1
                while candidates and len(queue) < limit:
                    def priority(r):
                        score = (r["score"] + 2 * r["is_starred"] + (not r["is_read"])
                                 - 2 * used_sources[r["source_type"]] - used_categories[r["category"]])
                        return score, r["created_at"], r["id"]

                    best = max(candidates.values(), key=priority)
                    reason = "星标精选" if best["is_starred"] else "未读精选" if not best["is_read"] else "值得重温"
                    queue.append((best["id"], reason))
                    used_sources[best["source_type"]] += 1
                    used_categories[best["category"]] += 1
                    del candidates[best["id"]]
            batch = {}
            if queue:
                ids = tuple(iid for iid, _ in queue)
                ph = ",".join("?" for _ in ids)
                sources = await _all(conn, f"SELECT {_SOURCES} FROM items i WHERE i.id IN ({ph})", ids)
                reviews = await _all(conn, f"""
                    SELECT * FROM study_reviews r WHERE r.item_id IN ({ph}) AND {_LATEST}
                """, ids)
                previous = {r["item_id"]: r for r in reviews}
                batch = {r["id"]: (r, previous.get(r["id"])) for r in sources}
            cards = []
            for iid, reason in queue:
                if followup and followup[0] == iid:
                    cards.append(await self._card(conn, iid, reason, followup[1], followup[2], batch=batch))
                else:
                    cards.append(await self._card(conn, iid, reason, batch=batch))
            return StudyPlan(local_date=now.date().isoformat(), goal=3, completed=len(week[-1]),
                             due=due_rows[0]["total"] if due_rows else 0, week=[len(ids) for ids in week],
                             saved_notes=notes[0], cards=cards)

    async def record(self, req: ReviewRequest) -> StudyEntry:
        # The attempt id protects a retry after loss of a network response. The
        # previous id prevents two devices rating the same schedule independently.
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            existing = await _one(conn, _ENTRY + " WHERE r.id = ?", (req.id,))
            if existing:
                if (existing["item_id"], existing["rating"], existing["reflection"], existing["peer_id"]) != (
                    req.item_id, req.rating, req.reflection, req.peer_id
                ):
                    raise ReviewConflict("本次研读已经提交，请重新打开卡片")
                if (existing["action"] or "") != req.action:
                    raise ReviewConflict("本次研读已保存，请在待办中确认下一步")
                return StudyEntry.model_validate(dict(existing))
            await self._row(conn, req.item_id)
            if req.peer_id:
                if req.peer_id == req.item_id:
                    raise ValueError("对读需要两篇不同的收藏")
                await self._row(conn, req.peer_id)
            prev = await _one(conn, "SELECT * FROM study_reviews WHERE item_id = ? ORDER BY seq DESC LIMIT 1",
                              (req.item_id,))
            if req.previous_id != (prev["id"] if prev else None):
                raise ReviewConflict("其他设备已更新此条研读，请重新打开卡片")
            now = self._now()
            interval = _intervals(prev)[req.rating]
            due = (now + timedelta(days=interval)).replace(hour=0, minute=0, second=0, microsecond=0)
            todo_id = None
            if req.action:
                todo_id = new_id()
                await conn.execute("""
                    INSERT INTO todos (id, item_id, title, priority, is_completed, is_manual,
                                       created_at, updated_at)
                    VALUES (?,?,?,'normal',0,1,?,?)
                """, (todo_id, req.item_id, req.action, _stamp(now), _stamp(now)))
            await conn.execute("""
                INSERT INTO study_reviews
                    (id, item_id, peer_id, rating, interval_days, due_at, reflection, todo_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (req.id, req.item_id, req.peer_id, req.rating, interval, _stamp(due),
                  req.reflection, todo_id, _stamp(now)))
            row = await _one(conn, _ENTRY + " WHERE r.id = ?", (req.id,))
            assert row is not None
            result = StudyEntry.model_validate(dict(row))
            await conn.commit()
        if todo_id:
            self.db.bump_version()
        return result

    async def history(
        self, q: str, before: int | None, limit: int, anchor_id: str | None = None,
    ) -> list[StudyEntry]:
        sql = _ENTRY + " WHERE 1=1"
        args = []
        if anchor_id:
            sql += " AND (r.item_id = ? OR r.peer_id = ?)"
            args.extend([anchor_id, anchor_id])
        if before:
            sql += " AND r.seq < ?"
            args.append(before)
        if q.strip():
            sql += """ AND (instr(lower(r.reflection),lower(?)) OR instr(lower(i.parsed_title),lower(?))
                       OR instr(lower(p.parsed_title),lower(?)) OR instr(lower(t.title),lower(?)))"""
            args.extend([q.strip()] * 4)
        async with self.db.connect() as conn:
            rows = await _all(conn, sql + " ORDER BY r.seq DESC LIMIT ?", (*args, limit))
        return [StudyEntry.model_validate(dict(row)) for row in rows]

    async def undo(self, attempt: str) -> None:
        # Never delete an independent todo, even if a review is undone.
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await _one(conn, f"SELECT ({_LATEST}) FROM study_reviews r WHERE r.id = ?", (attempt,))
            if not row:
                raise LookupError("此研读记录已不存在")
            if not row[0]:
                raise ReviewConflict("已有更新的研读记录，只能撤销最近的一次")
            await conn.execute("DELETE FROM study_reviews WHERE id = ?", (attempt,))
            await conn.commit()

    async def coach(self, req: CoachRequest) -> CoachResponse:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            sources = [_source(await self._row(conn, req.item_id))]
            if req.peer_id:
                if req.item_id == req.peer_id:
                    raise ValueError("对读需要两篇不同的收藏")
                sources.append(_source(await self._row(conn, req.peer_id)))
        # Only send the short, displayed evidence to the user's configured model.
        # No URL, account metadata, unrelated notes or chat history.
        passages: list[dict[str, Any]] = []
        for src in sources:
            extracts = list(dict.fromkeys(x for x in [src.excerpt, src.summary, *src.points] if x))
            passages.append({"title": src.title, "texts": extracts})
        if self.llm:
            try:
                async with asyncio.timeout(38):
                    result = await self.llm.study_coach(req.reflection, passages)
                evidence = []
                for i, src in enumerate(sources):
                    quote = _verified_quote(result.get(f"quote_{i + 1}"), passages[i]["texts"], limit=160)
                    if not quote:
                        raise ValueError("unverified quotation")
                    evidence.append(Evidence(source_id=src.id, quote=quote))
                fields = [_text(result.get(key), 260) for key in ("feedback", "challenge", "action")]
                if all(fields):
                    return CoachResponse(mode="ai", feedback=fields[0], challenge=fields[1],
                                         action=fields[2], evidence=evidence)
            except Exception:
                # Provider errors can include credentials and prompt text. Never forward them.
                pass
        topic = (sources[0].keywords or [sources[0].title])[0]
        return CoachResponse(
            mode="local",
            feedback="没有取得可核对的模型回复，以下是本地摘录和练习题。",
            challenge=(f"这两篇对「{topic}」有哪些不同的适用条件？"
                       if len(sources) > 1 else f"换一个使用场景，「{topic}」的结论还成立吗？"),
            action=f"找一个实际案例，检验「{topic}」的适用范围",
            evidence=[Evidence(source_id=s.id, quote=(s.excerpt or s.summary)[:150]) for s in sources],
        )
