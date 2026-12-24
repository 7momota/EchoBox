"""Follow a question over time. Matching, labels, snapshots and reminders are local.
Only challenge() can call a model. History stores references, never copies of articles.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any

import aiosqlite

from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.tz import get_local_tz
from app.models.domain import new_id
from app.models.inquiry import Challenge, CreateInquiry, MarkSource, PauseInquiry, SaveJudgment
from app.services.llm_service import LLMService
from app.services.study_service import _ELIGIBLE, _all, _json, _one, _stamp, _text, _verified_quote

_MAX_MARKED = 24
_MAX_QUESTIONS = 40
_LABELS = {"support": "支持", "against": "反对", "pending": "待核"}
# Read only compact projections. Neither raw URLs, user_note nor chats are part of a prompt.
_FIELDS = """
    i.id, i.parsed_title AS title, i.canonical_url, i.created_at, i.source_type, i.tags_json,
    substr(i.summary_tldr,1,480) AS summary, i.is_starred, i.signal_score
"""
_BODY = "substr(COALESCE(NULLIF(i.parsed_content,''), i.raw_text), 1, 2400) AS content"
_PRIVATE = re.compile(
    r"(?:https?://|www\.)[^\s<>，。]+|[\w.+-]+@[\w.-]+\.\w+|"
    r"\b(?:sk-[\w-]{8,}|bearer\s+[\w.=-]+|(?:access_token|api_key|password)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)


class InquiryConflict(Exception):
    pass


def _hash(data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def _haystack(row) -> str:
    tags = _json(row["tags_json"], [])
    labels = " ".join(t for t in tags if isinstance(t, str)) if isinstance(tags, list) else ""
    return " ".join((row["title"] or "", row["summary"] or "", labels)).casefold()


def _matches(row, terms: list[str]) -> list[str]:
    haystack = _haystack(row)
    return [term for term in terms if term.casefold() in haystack]


_NON_ALNUM = re.compile(r"[\W_]+")
_PASSAGE_BREAK = re.compile(r"(?<=[。！？!?])\s*|(?<=\.)\s+")


def _overlaps(marked: list[dict]) -> list[dict]:
    """Flag similar excerpts for inspection, never infer provenance or a majority.
    Input is bounded by 24 short excerpts. No embedding or remote model is involved.
    """
    pairs = []
    seen = []
    for item in marked:
        normalized = unicodedata.normalize("NFKC", item["text"]).casefold()
        value = _NON_ALNUM.sub("", normalized)
        if len(value) < 28:
            continue
        shingles = {value[i:i+4] for i in range(len(value) - 3)}
        if len(shingles) < 18:
            continue
        for other, grams in seen:
            if min(len(shingles), len(grams)) < max(len(shingles), len(grams)) * 0.67:
                continue
            common = len(shingles.intersection(grams))
            score = 2 * common / (len(shingles) + len(grams))
            if score >= 0.8:
                conflict = {item["side"], other["side"]} == {"support", "against"}
                pairs.append((conflict, score, other["id"], item["id"]))
        seen.append((item, shingles))
    # Show the strongest example for each set of items, prioritizing contradictions.
    covered = set()
    result = []
    for conflict, _, left, right in sorted(pairs, reverse=True):
        if left in covered and right in covered:
            continue
        result.append({"left": left, "right": right, "opposite": conflict})
        covered.update((left, right))
    return result


def _source(row, terms: list[str], side: str = "") -> dict:
    raw = (row["content"] or "") if "content" in row.keys() else ""
    # Never bridge hidden text with a quote or collapse the original whitespace.
    segments = [part.strip() for part in _PRIVATE.split(raw) if part.strip()]
    hints = [v.casefold() for v in terms]
    def relevance(passage):
        folded = passage.casefold()
        return sum(k in folded for k in hints)

    options = (p for segment in segments for p in _PASSAGE_BREAK.split(segment) if len(p.strip()) >= 8)
    passage = max(options, key=relevance, default=max(segments, key=len, default=""))
    summary = max((part.strip() for part in _PRIVATE.split(row["summary"] or "")), key=len, default="")
    body = passage if len(passage) >= 8 else summary
    return {
        "id": row["id"], "title": _text(row["title"], 125) or "未命名收藏",
        "source_type": row["source_type"], "created_at": row["created_at"],
        "text": body[:280].strip(), "kind": "原文节选" if len(passage) >= 8 else "已有摘要",
        "hits": _matches(row, terms), "side": side,
    }


def _snapshot(marked: list[dict]) -> list[dict]:
    return sorted(({"id": s["id"], "side": s["side"], "digest": _hash([s["kind"], s["text"]])}
                   for s in marked), key=lambda s: s["id"])


def _check_version(q, revision: int) -> None:
    if q["revision"] != revision:
        raise InquiryConflict("问题已在其他页面修改，请刷新后再试")


def _check_selection(marked: list[dict], fingerprint: str) -> None:
    if fingerprint != _hash(_snapshot(marked)):
        raise InquiryConflict("收藏内容或可用状态已变，请刷新后核对依据")


def _gap(sources: list[dict]) -> str:
    sides = {s["side"] for s in sources}
    if not sides.intersection({"support", "against"}):
        return "还没有区分支持和反对。先找一条能被实际结果检验的主张。"
    if "against" not in sides:
        return "目前只有支持方向的证据。哪种场景会出现相反的结果？"
    if "support" not in sides:
        return "还缺少支持材料。什么条件下，原来的想法仍可能成立？"
    if all(s["kind"] == "已有摘要" for s in sources):
        return "两边都有材料，但都只剩摘要。先回到原文核对样本和限制条件。"
    return "双方材料涉及同一群人、同一时间跨度和同一种衡量方法吗？"


def _challenge_result(answer: dict, chosen: list[dict]) -> dict:
    fallback = {
        "mode": "local", "question": _gap(chosen),
        "test": "选一个能观察的指标，先写下预期，再用相同条件做一次对照。",
        "references": [{"id": s["id"], "quote": s["text"][:90], "kind": s["kind"]} for s in chosen],
    }
    if not isinstance(answer, dict):
        return fallback
    question, test, quotes = answer.get("question"), answer.get("test"), answer.get("quotes")
    if (not isinstance(question, str) or not 5 <= len(question.strip()) <= 240
            or not isinstance(test, str) or not 3 <= len(test.strip()) <= 180
            or not isinstance(quotes, list) or len(quotes) != len(chosen)):
        return fallback
    refs = []
    for source, quote in zip(chosen, quotes):
        verified = _verified_quote(quote, [source["text"]])
        if not verified:
            return fallback
        refs.append({"id": source["id"], "quote": verified, "kind": source["kind"]})
    return {"mode": "ai", "question": question.strip(), "test": test.strip(), "references": refs}


class InquiryService:
    def __init__(self, db: Database, llm: LLMService, tz_name: str) -> None:
        self.db = db
        self.llm = llm
        self.tz = get_local_tz(tz_name)

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    @staticmethod
    async def _get(conn: aiosqlite.Connection, key: str, *, active: bool = False):
        q = await _one(conn, "SELECT * FROM inquiries WHERE id=?", (key,))
        if not q:
            raise LookupError("找不到这个问题")
        if active and q["paused"]:
            raise InquiryConflict("这个问题已暂停，请恢复后继续")
        return q

    async def create(self, body: CreateInquiry) -> dict:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            existing = await _one(conn, "SELECT * FROM inquiries WHERE id=?", (body.id,))
            if existing:
                if existing["question"] != body.question or _json(existing["terms_json"], []) != body.terms:
                    raise InquiryConflict("此操作编号已被使用")
                return {"id": body.id}
            count = await _one(conn, "SELECT count(*) AS n FROM inquiries")
            if count and count["n"] >= _MAX_QUESTIONS:
                raise ValueError("已保存 40 个问题，请整理后再添加")
            now = _stamp(self._now())
            await conn.execute("""INSERT INTO inquiries(id,question,terms_json,created_at,updated_at)
                                VALUES (?,?,?,?,?)""",
                               (body.id, body.question, json.dumps(body.terms), now, now))
            await conn.commit()
        return {"id": body.id}

    @cached_read(1, http_route="overview", clock=lambda s: s._now().replace(second=0, microsecond=0))
    async def overview(self) -> list[dict]:
        now = _stamp(self._now())
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            rows = await _all(conn, f"""
                SELECT q.*, j.created_at AS last_at, j.due_at, substr(j.judgment,1,140) AS last_judgment,
                       (SELECT count(*) FROM inquiry_sources m JOIN items i ON i.id=m.item_id
                        WHERE m.inquiry_id=q.id AND m.side!='dismissed' AND {_ELIGIBLE}) AS marked
                FROM inquiries q LEFT JOIN inquiry_judgments j ON j.seq=(
                    SELECT seq FROM inquiry_judgments WHERE inquiry_id=q.id ORDER BY seq DESC LIMIT 1)
                ORDER BY q.paused, (j.due_at IS NOT NULL AND j.due_at<=?) DESC, q.updated_at DESC, q.id DESC
            """, (now,))
            if not rows:
                return []
            # Home checks only a small recent window, once for the whole list.
            recent = await _all(conn, f"""SELECT {_FIELDS} FROM items i WHERE {_ELIGIBLE}
                                     ORDER BY i.created_at DESC,i.id DESC LIMIT 100""")
            saved = await _all(conn, """SELECT m.inquiry_id, i.id, i.canonical_url FROM inquiry_sources m
                                        JOIN items i ON i.id=m.item_id""")
        seen: dict[str, set[str]] = {}
        for row in saved:
            seen.setdefault(row["inquiry_id"], set()).add(row["canonical_url"] or row["id"])
        # Decode Unicode tags once per item even when following dozens of questions.
        indexed = [(it["created_at"], it["canonical_url"] or it["id"], _haystack(it)) for it in recent]
        result = []
        for row in rows:
            terms = _json(row["terms_json"], [])
            skip = seen.get(row["id"], set())
            fresh = set()
            if not row["paused"]:
                words = tuple(term.casefold() for term in terms)
                for when, identity, haystack in indexed:
                    if when <= (row["last_at"] or row["created_at"]):
                        continue
                    if identity not in skip and any(word in haystack for word in words):
                        fresh.add(identity)
            result.append({
                "id": row["id"], "question": row["question"], "revision": row["revision"],
                "terms": terms, "paused": bool(row["paused"]), "marked": row["marked"],
                "last_judgment": row["last_judgment"], "due_at": row["due_at"],
                "due": bool(not row["paused"] and row["due_at"] and row["due_at"] <= now),
                "fresh": len(fresh),
            })
        return result

    async def _marked(self, conn, q) -> list[dict]:
        rows = await _all(conn, f"""
            SELECT {_FIELDS}, {_BODY}, m.side FROM inquiry_sources m JOIN items i ON i.id=m.item_id
            WHERE m.inquiry_id=? AND m.side!='dismissed' AND {_ELIGIBLE}
            ORDER BY m.marked_at DESC,i.id DESC LIMIT {_MAX_MARKED}
        """, (q["id"],))
        return [_source(row, _json(q["terms_json"], []), row["side"]) for row in rows]

    async def _suggest(self, conn, q, since: str) -> list[dict]:
        terms = _json(q["terms_json"], [])
        if q["paused"] or not terms:
            return []
        # Recent text search plus index-backed tag/entity hits well beyond the recent window.
        parts = ["""SELECT id AS item_id, '' AS term FROM
                   (SELECT id FROM items WHERE is_archived=0 ORDER BY created_at DESC, id DESC LIMIT 360)"""]
        params: list[str] = []
        for term in terms:
            parts.extend((
                """SELECT item_id, ? AS term FROM (SELECT item_id FROM item_tags WHERE tag=? AND is_archived=0
                   ORDER BY created_at DESC,item_id DESC LIMIT 64)""",
                """SELECT item_id, ? AS term FROM
                   (SELECT item_id FROM item_entities WHERE entity_key=? LIMIT 64)""",
            ))
            params.extend([term, term, term, term.casefold()])
        rows = await _all(conn, f"""
            WITH candidates AS ({" UNION ALL ".join(parts)}),
            hits AS (SELECT item_id,json_group_array(term) AS terms FROM candidates GROUP BY item_id)
            SELECT {_FIELDS},h.terms FROM hits h JOIN items i ON h.item_id=i.id
            WHERE {_ELIGIBLE} ORDER BY i.created_at DESC,i.id DESC
        """, tuple(params))
        existing = await _all(conn, """SELECT i.id, i.canonical_url FROM inquiry_sources m
            JOIN items i ON i.id=m.item_id WHERE m.inquiry_id=?""", (q["id"],))
        seen = {row["canonical_url"] or row["id"] for row in existing}
        scored = []
        for row in rows:
            identity = row["canonical_url"] or row["id"]
            if identity in seen:
                continue
            hits = set(_matches(row, terms)) | set(_json(row["terms"], []))
            matches = [v for v in terms if v in hits]
            if not matches:
                continue
            seen.add(identity)
            item = _source(row, terms)
            item.update(hits=matches, fresh=row["created_at"] > since)
            scored.append((item["fresh"], len(matches), bool(row["is_starred"]), row["created_at"], item))
        scored.sort(key=lambda entry: entry[:-1], reverse=True)
        return [v[-1] for v in scored[:12]]

    async def history_page(self, key: str, before: int | None = None) -> list[dict]:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            await self._get(conn, key)
            return await self._history(conn, key, before)

    async def _history(self, conn, key: str, before: int | None = None) -> list[dict]:
        rows = await _all(conn, """
            SELECT j.seq,j.judgment,j.reversal,j.created_at,j.due_at,j.action,j.evidence_json,
                   t.is_completed AS action_done FROM inquiry_judgments j LEFT JOIN todos t ON t.id=j.todo_id
            WHERE j.inquiry_id=? AND (? IS NULL OR j.seq<?) ORDER BY j.seq DESC LIMIT 10
        """, (key, before, before))
        keys = {source["id"] for row in rows for source in _json(row["evidence_json"], [])}
        titles = {}
        if keys:
            items = await _all(conn, f"""SELECT i.id,i.parsed_title FROM items i
                WHERE i.id IN (SELECT value FROM json_each(?)) AND {_ELIGIBLE}""", (json.dumps(list(keys)),))
            titles = {item["id"]: _text(item["parsed_title"], 125) or "未命名收藏" for item in items}
        history = []
        for row in rows:
            entry = dict(row)
            entry["sources"] = [
                {**ref, "title": titles.get(ref["id"])}
                for ref in _json(entry.pop("evidence_json"), [])
            ]
            history.append(entry)
        return history

    async def board(self, key: str) -> dict:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            q = await self._get(conn, key)
            marked = await self._marked(conn, q)
            history = await self._history(conn, key)
            last = history[0] if history else None
            since = last["created_at"] if last else q["created_at"]
            candidates = await self._suggest(conn, q, since)
            current_ids = {source["id"] for source in marked}
            bindings = await _all(conn, """SELECT item_id,side FROM inquiry_sources
                WHERE inquiry_id=? AND side!='dismissed' ORDER BY marked_at DESC,item_id DESC LIMIT 24""",
                                  (key,))
            # Ineligible sources still occupy one of the 24 slots. Expose only their
            # previous role and association ID so the user can detach them.
            unavailable = [{"id": m["item_id"], "side": m["side"]} for m in bindings
                           if m["item_id"] not in current_ids]
            ignored = await _all(conn, f"""
                SELECT i.id,i.parsed_title FROM inquiry_sources m JOIN items i ON i.id=m.item_id
                WHERE m.inquiry_id=? AND m.side='dismissed' AND {_ELIGIBLE}
                ORDER BY m.marked_at DESC,i.id DESC LIMIT 24""", (key,))
        prior = {r["id"]: r for r in last["sources"]} if last else {}
        current = _snapshot(marked)
        changes = {}
        if last:
            for row in current:
                prev = prior.pop(row["id"], None)
                if prev is None:
                    changes[row["id"]] = "新加入"
                elif prev["side"] != row["side"]:
                    changes[row["id"]] = "已改分类"
                elif prev["digest"] != row["digest"]:
                    changes[row["id"]] = "摘录已变"
        return {
            "id": key, "question": q["question"], "terms": _json(q["terms_json"], []),
            "revision": q["revision"], "paused": bool(q["paused"]),
            "marked": marked, "candidates": candidates, "fingerprint": _hash(current), "history": history,
            "dismissed": [{"id": r["id"], "title": _text(r["parsed_title"], 125) or "未命名收藏"}
                          for r in ignored],
            "gap": _gap(marked), "changes": changes, "removed": len(prior),
            "unavailable": unavailable, "overlaps": _overlaps(marked),
            "due": bool(last and not q["paused"] and last["due_at"] <= _stamp(self._now())),
        }

    async def mark(self, key: str, item_id: str, body: MarkSource) -> dict:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            q = await self._get(conn, key, active=True)
            old = await _one(conn, "SELECT side FROM inquiry_sources WHERE inquiry_id=? AND item_id=?",
                             (key, item_id))
            previous = old["side"] if old else "remove"
            if body.side == previous:
                return {"revision": q["revision"]}
            _check_version(q, body.revision)
            now = _stamp(self._now())
            if body.side == "remove":
                await conn.execute("DELETE FROM inquiry_sources WHERE inquiry_id=? AND item_id=?",
                                   (key, item_id))
            else:
                item = await _one(conn, f"SELECT i.canonical_url FROM items i WHERE i.id=? AND {_ELIGIBLE}",
                                  (item_id,))
                if not item:
                    raise LookupError("此收藏已归档、不可用或尚未完成解析")
                if item["canonical_url"]:
                    duplicate = await _one(conn, """
                        SELECT 1 FROM inquiry_sources m JOIN items i ON i.id=m.item_id
                        WHERE m.inquiry_id=? AND m.item_id<>? AND i.canonical_url=? LIMIT 1""",
                                           (key, item_id, item["canonical_url"]))
                    if duplicate:
                        raise InquiryConflict("同一原文已归类，请勿重复计入")
                if body.side != "dismissed" and previous in ("remove", "dismissed"):
                    count = await _one(conn, """SELECT count(*) AS n FROM inquiry_sources
                        WHERE inquiry_id=? AND side!='dismissed'""", (key,))
                    if count and count["n"] >= _MAX_MARKED:
                        raise ValueError("每个问题最多保留 24 条依据，请先筛选")
                await conn.execute("""
                    INSERT INTO inquiry_sources(inquiry_id,item_id,side,marked_at) VALUES (?,?,?,?)
                    ON CONFLICT(inquiry_id,item_id) DO UPDATE
                    SET side=excluded.side, marked_at=excluded.marked_at
                """, (key, item_id, body.side, now))
            await conn.execute("UPDATE inquiries SET revision=revision+1,updated_at=? WHERE id=?", (now, key))
            await conn.commit()
            return {"revision": q["revision"] + 1}

    async def pause(self, key: str, body: PauseInquiry) -> None:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            q = await self._get(conn, key)
            _check_version(q, body.revision)
            await conn.execute("UPDATE inquiries SET paused=?,revision=revision+1,updated_at=? WHERE id=?",
                               (int(body.paused), _stamp(self._now()), key))
            await conn.commit()

    async def delete(self, key: str, revision: int) -> None:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            q = await self._get(conn, key)
            _check_version(q, revision)
            if not q["paused"]:
                raise InquiryConflict("请先暂停问题，再确认删除")
            await conn.execute("DELETE FROM inquiries WHERE id=?", (key,))
            await conn.commit()

    async def save(self, key: str, body: SaveJudgment) -> dict:
        digest = _hash([key, body.model_dump()])
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            q = await self._get(conn, key)
            old = await _one(conn, "SELECT * FROM inquiry_judgments WHERE attempt=?", (body.attempt,))
            if old:
                if old["request_hash"] != digest:
                    raise InquiryConflict("这次提交已保存，请刷新后再写新判断")
                return {"seq": old["seq"], "due_at": old["due_at"], "todo_id": old["todo_id"]}
            _check_version(q, body.revision)
            if q["paused"]:
                raise InquiryConflict("请先恢复这个问题")
            marked = await self._marked(conn, q)
            _check_selection(marked, body.fingerprint)
            if not marked:
                raise ValueError("请至少选一条收藏作为依据")
            clock = self._now()
            now, review = _stamp(clock), clock + timedelta(days=body.days)
            task_id = None
            if body.action:
                task_id = new_id()
                await conn.execute("""
                    INSERT INTO todos(id,title,due_date,priority,is_manual,created_at,updated_at)
                    VALUES (?,?,?,'normal',1,?,?)""",
                                   (task_id, body.action, review.date().isoformat(), now, now))
            async with conn.execute("""
                INSERT INTO inquiry_judgments(attempt,inquiry_id,judgment,reversal,evidence_json,
                    action,todo_id,created_at,due_at,request_hash) VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (body.attempt, key, body.judgment, body.reversal, json.dumps(_snapshot(marked)), body.action,
                  task_id, now, _stamp(review), digest)) as cursor:
                seq = cursor.lastrowid
            await conn.execute("UPDATE inquiries SET revision=revision+1,updated_at=? WHERE id=?", (now, key))
            await conn.commit()
        return {"seq": seq, "due_at": _stamp(review), "todo_id": task_id}

    async def challenge(self, key: str, body: Challenge) -> dict:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN")
            q = await self._get(conn, key, active=True)
            _check_version(q, body.revision)
            marked = await self._marked(conn, q)
            _check_selection(marked, body.fingerprint)
            by_id = {s["id"]: s for s in marked}
            chosen = [by_id[x] for x in body.item_ids if x in by_id]
            if len(chosen) != len(body.item_ids) or any(len(s["text"]) < 5 for s in chosen):
                raise ValueError("请仅选择有足够文字、已归类的材料")
        # Do not hold a SQLite transaction across model latency. The model receives
        # only explicitly selected passages, no IDs, titles, private judgments or notes.
        material = [{"side": _LABELS[s["side"]], "type": s["kind"], "text": s["text"]} for s in chosen]
        try:
            answer = await asyncio.wait_for(
                self.llm.inquiry_challenge(_PRIVATE.sub("（已隐藏）", q["question"]), material), timeout=45
            )
        except Exception:
            answer = {}
        return _challenge_result(answer, chosen)
