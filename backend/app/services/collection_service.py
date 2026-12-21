from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sqlite3
import tempfile
import urllib.parse
import zipfile
from collections.abc import Iterable, Sized
from contextlib import closing
from pathlib import Path
from typing import Any

from app.core.read_cache import cached_read
from app.core.db import Database
from app.models.domain import new_id, utc_now_iso
from app.models.schemas import (
    ApplyCollectionSuggestionRequest,
    CollectionCreateRequest,
    CollectionResponse,
    CollectionSuggestion,
)
from app.services.item_service import ItemService

_EXPORT_ITEM_COLS = (
    "i.id, i.connector, i.source_type, i.raw_url, i.user_note, i.media_path, "
    "i.parsed_title, i.parsed_meta_json, i.summary_tldr, i.summary_blocks_json, "
    "i.category, i.tags_json, i.quality_level, i.quality_audit_json, i.created_at"
)

_SUGGEST_PALETTE = [
    "#1a73e8",
    "#8b64e8",
    "#137333",
    "#007b83",
    "#d96570",
    "#b06000",
    "#4285f4",
    "#b80672",
]


def _safe_md_name(title: str, idx: int, pad_width: int = 2) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", (title or "未命名情报").strip())
    cleaned = re.sub(r"\s+", " ", cleaned)[:42].strip("._ ")
    return f"{idx:0{pad_width}d}_{cleaned or 'item'}.md"


def _escape_md_label(text: str) -> str:
    return re.sub(r"[\r\n]+", " ", (text or "未命名情报")).replace("[", r"\[").replace("]", r"\]")


def _safe_zip_stem(title: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", (title or "").strip()).strip("._ ")
    return cleaned[:64] or "echobox_export"


def _render_row_markdown(row: dict[str, Any], todos: list[dict[str, Any]], asset_links: list[tuple[str, str]]) -> str:
    title = row.get("parsed_title") or "未命名情报"
    tags = json.loads(row.get("tags_json") or "[]")
    lines: list[str] = [
        f"# {title}",
        "",
        f"- **来源**：`{row.get('source_type')}`（via `{row.get('connector')}`）",
        f"- **分类**：{row.get('category') or '未分类'}",
        f"- **标签**：{', '.join(f'#{t}' for t in tags) if tags else '无'}",
        f"- **时间**：{row.get('created_at') or ''}",
    ]
    if row.get("raw_url"):
        lines.append(f"- **原链接**：{row['raw_url']}")
    if row.get("user_note"):
        lines.extend(["", f"> **个人批注**：{row['user_note']}"])
    if row.get("summary_tldr"):
        lines.extend(["", "## 一句话省流", "", row["summary_tldr"]])

    if row.get("quality_audit_json"):
        try:
            qa = json.loads(row["quality_audit_json"])
            if isinstance(qa, dict):
                qlvl = row.get("quality_level") or qa.get("quality_level") or "normal"
                lvl_label = {"high": "高干货", "normal": "一般参考", "low": "低质软广/水帖", "caution": "存疑/高风险"}.get(
                    qlvl, "一般参考"
                )
                lines.extend(["", "## AI 鉴真与批判审视", "", f"- **评级**：{lvl_label}（信号分 {qa.get('signal_score', 3)}/5）"])
                if qa.get("verdict_reason"):
                    lines.append(f"- **核心定性**：{qa['verdict_reason']}")
                if qa.get("red_flags"):
                    lines.append(f"- **风险标签**：{' / '.join(str(x) for x in qa['red_flags'])}")
                if qa.get("safety_warning"):
                    lines.append(f"- **安全警示**：{qa['safety_warning']}")
                if qa.get("fact_check"):
                    lines.append(f"- **真伪核查**：{qa['fact_check']}")
                for cp in qa.get("critical_counterpoints") or []:
                    lines.append(f"- **批判视角**：{cp}")
        except Exception:
            pass

    summary_blocks = json.loads(row["summary_blocks_json"]) if row.get("summary_blocks_json") else {}
    for blk in (summary_blocks.get("blocks") or []):
        btype = blk.get("type")
        btitle = blk.get("title") or "分块详情"
        lines.extend(["", f"## {btitle}", ""])
        if btype == "key_points":
            for pt in blk.get("items") or []:
                lines.append(f"- {pt}")
        elif btype == "timeline":
            for entry in blk.get("items") or []:
                lines.append(f"- **[{entry.get('time_label', '00:00')}]** {entry.get('summary', '')}")
        elif btype == "comments_insight":
            if blk.get("sentiment"):
                lines.append(f"*评论区氛围：{blk['sentiment']}*\n")
            for c in blk.get("items") or []:
                lines.append(f"- {c}")
        elif btype == "entities":
            for ent in blk.get("items") or []:
                lines.append(f"- **{ent.get('label', '')}**：{ent.get('value', '')}")
        elif btype == "note_highlight":
            lines.append(blk.get("content", ""))
        elif btype == "markdown_fallback":
            lines.append(blk.get("markdown", ""))

    if asset_links:
        lines.extend(["", "## 附件与配图", ""])
        for label, zip_rel in asset_links:
            encoded = urllib.parse.quote(zip_rel)
            if zip_rel.lower().endswith((".webp", ".png", ".jpg", ".jpeg", ".gif")):
                lines.append(f"![{_escape_md_label(label)}](./{encoded})")
            else:
                lines.append(f"- [{_escape_md_label(label)}](./{encoded})")

    if todos:
        lines.extend(["", "## 提取待办", ""])
        for td in todos:
            mark = "x" if td.get("is_completed") else " "
            due = f"（{td['due_hint']}）" if td.get("due_hint") else ""
            lines.append(f"- [{mark}] {td.get('title', '')}{due}")

    return "\n".join(lines).strip() + "\n"


def _write_zip_to_target(
    target: Any,
    archive_title: str,
    items: Iterable[dict[str, Any]],
    todos_by_item: dict[str, list[dict[str, Any]]],
    media_root: Path,
    *,
    total: int | None = None,
) -> None:
    if total is None:
        if not isinstance(items, Sized):
            raise ValueError("A streamed export must provide its row count")
        total = len(items)
    pad_width = max(2, len(str(max(1, total))))
    entry_lines: list[str] = []
    written_assets: set[str] = set()
    media_root_res = media_root.resolve()

    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, r in enumerate(items, start=1):
            iid = r["id"]
            asset_links: list[tuple[str, str]] = []

            def _bundle_file(rel: str | None, label: str, links=asset_links) -> None:
                if not rel:
                    return
                try:
                    src = (media_root_res / rel).resolve()
                    if not src.is_relative_to(media_root_res) or not src.is_file():
                        return
                    arc_rel = f"assets/{src.name}"
                    if arc_rel not in written_assets:
                        zf.write(src, arcname=arc_rel)
                        written_assets.add(arc_rel)
                    links.append((label, arc_rel))
                except (ValueError, OSError):
                    return

            _bundle_file(r.get("media_path"), "原文件/原图")
            try:
                meta = json.loads(r.get("parsed_meta_json") or "{}")
                for g_idx, g in enumerate(meta.get("gallery") or [], start=1):
                    if isinstance(g, dict) and g.get("path"):
                        _bundle_file(str(g["path"]), str(g.get("caption") or f"配图 {g_idx}"))
                    elif isinstance(g, str) and g:
                        _bundle_file(g, f"配图 {g_idx}")
            except Exception:
                pass

            md = _render_row_markdown(r, todos_by_item.get(iid, []), asset_links)
            fname = _safe_md_name(r.get("parsed_title") or iid, idx, pad_width=pad_width)
            zf.writestr(fname, md.encode("utf-8"))
            encoded_fname = urllib.parse.quote(fname)
            entry_lines.append(
                f"- [{_escape_md_label(r.get('parsed_title') or '未命名情报')}](./{encoded_fname}) · `{r.get('source_type')}` · {r.get('category') or '未分类'}"
            )

        index_lines = [f"# {archive_title}", "", f"共导出 **{len(entry_lines)}** 条情报。", "", *entry_lines]
        zf.writestr("README.md", ("\n".join(index_lines) + "\n").encode("utf-8"))


def _build_zip_sync(
    archive_title: str,
    items: Iterable[dict[str, Any]],
    todos_by_item: dict[str, list[dict[str, Any]]],
    media_root: Path,
    *, total: int | None = None,
) -> bytes:
    buf = io.BytesIO()
    _write_zip_to_target(buf, archive_title, items, todos_by_item, media_root, total=total)
    return buf.getvalue()


def _build_zip_tempfile_sync(
    archive_title: str,
    items: Iterable[dict[str, Any]],
    todos_by_item: dict[str, list[dict[str, Any]]],
    media_root: Path,
    *, total: int | None = None,
) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix="echobox_export_", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _write_zip_to_target(tmp_path, archive_title, items, todos_by_item, media_root, total=total)
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _stream_export(db_path: Path, media_root: Path, collection_id: str | None, to_file: bool | None):
    # One read snapshot on a worker thread. Neither SQLite nor compression
    # runs on the event loop, and no pooled connection is held while writing.
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        title = "EchoBox_全部情报导出"
        source = "FROM items i"
        params = ()
        if collection_id:
            params = (collection_id,)
            col = conn.execute("SELECT name FROM collections WHERE id=?", params).fetchone()
            if not col:
                return None
            title = col["name"]
            source += " JOIN collection_items ci ON ci.item_id=i.id WHERE ci.collection_id=?"
        total = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
        cursor = conn.execute(f"SELECT {_EXPORT_ITEM_COLS} {source} ORDER BY i.created_at DESC", params)
        todos: dict[str, list[dict[str, Any]]] = {}

        def rows():
            while batch := cursor.fetchmany(250):
                if to_file is not None:
                    todos.clear()
                ids = [row["id"] for row in batch]
                ph = ",".join("?" for _ in ids)
                sql = f"SELECT * FROM todos WHERE item_id IN ({ph}) ORDER BY is_completed, created_at"
                for todo in conn.execute(sql, ids):
                    todos.setdefault(todo["item_id"], []).append(dict(todo))
                for row in batch:
                    yield dict(row)

        if to_file is None:
            # Compatibility for callers explicitly asking for the uncompressed bundle.
            return title, list(rows()), todos
        build = _build_zip_tempfile_sync if to_file else _build_zip_sync
        return f"{_safe_zip_stem(title)}.zip", build(title, rows(), todos, media_root, total=total)


class CollectionService:
    """Manages thematic Collections (专题合集) and Obsidian/Notion-ready Markdown ZIP export."""

    def __init__(self, db: Database, item_service: ItemService) -> None:
        self.db = db
        self.item_service = item_service

    @cached_read(1, http_route="list_collections")
    async def list_collections(self) -> list[CollectionResponse]:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT c.*, COUNT(ci.item_id) AS item_count
                FROM collections c
                LEFT JOIN collection_items ci ON ci.collection_id = c.id
                GROUP BY c.id
                ORDER BY c.updated_at DESC, c.created_at DESC
                """
            )
            rows = await cur.fetchall()
        return [
            CollectionResponse(
                id=r["id"],
                name=r["name"],
                description=r["description"] or "",
                color=r["color"] or "#2563eb",
                item_count=int(r["item_count"] or 0),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    async def create_collection(self, payload: CollectionCreateRequest) -> CollectionResponse:
        name = payload.name.strip()
        if not name:
            raise ValueError("专题名称不能为空")
        cid = new_id()
        now = utc_now_iso()
        desc = payload.description.strip()
        color = payload.color.strip() or "#2563eb"
        try:
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    INSERT INTO collections (id, name, description, color, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cid, name, desc, color, now, now),
                )
                await conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"专题「{name}」已存在") from exc
        return CollectionResponse(
            id=cid,
            name=name,
            description=desc,
            color=color,
            item_count=0,
            created_at=now,
            updated_at=now,
        )

    async def delete_collection(self, collection_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            await conn.commit()
            return cur.rowcount > 0

    async def add_item(self, collection_id: str, item_id: str) -> bool:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            c1 = await conn.execute("SELECT 1 FROM collections WHERE id = ?", (collection_id,))
            c2 = await conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
            if not await c1.fetchone() or not await c2.fetchone():
                return False
            await conn.execute(
                """
                INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at)
                VALUES (?, ?, ?)
                """,
                (collection_id, item_id, now),
            )
            await conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now, collection_id))
            await conn.commit()
        return True

    async def remove_item(self, collection_id: str, item_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "DELETE FROM collection_items WHERE collection_id = ? AND item_id = ?",
                (collection_id, item_id),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def _load_export_bundle(
        self, collection_id: str | None = None
    ) -> tuple[str, list[dict[str, Any]], dict[str, list[dict[str, Any]]]] | None:
        return await asyncio.to_thread(
            _stream_export, self.db.db_path, self.item_service.settings.media_path, collection_id, None,
        )

    async def export_zip(self, collection_id: str | None = None) -> tuple[str, bytes] | None:
        return await asyncio.to_thread(
            _stream_export, self.db.db_path, self.item_service.settings.media_path, collection_id, False,
        )

    async def export_zip_to_file(self, collection_id: str | None = None) -> tuple[str, Path] | None:
        return await asyncio.to_thread(
            _stream_export, self.db.db_path, self.item_service.settings.media_path, collection_id, True,
        )

    async def suggest_smart_collections(self, max_suggestions: int = 6) -> list[CollectionSuggestion]:
        """Zero-LLM sub-20ms smart topic clustering from item_entities & categories."""
        max_suggestions = max(1, min(12, max_suggestions))
        async with self.db.connect() as conn:
            ec_cur = await conn.execute("SELECT LOWER(name) AS lname FROM collections")
            existing_names = {str(r["lname"] or "").strip() for r in await ec_cur.fetchall()}

            ent_cur = await conn.execute(
                """
                SELECT ie.entity_key, ie.entity_name, ie.entity_type, ie.item_id,
                       i.parsed_title, i.category
                FROM item_entities ie
                INNER JOIN items i ON i.id = ie.item_id
                WHERE i.is_archived = 0
                  AND i.status IN ('completed', 'degraded')
                  AND (i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))
                ORDER BY i.created_at DESC
                """
            )
            ent_rows = await ent_cur.fetchall()

            cat_cur = await conn.execute(
                """
                SELECT id, category, parsed_title
                FROM items
                WHERE is_archived = 0
                  AND status IN ('completed', 'degraded')
                  AND (quality_level IS NULL OR quality_level NOT IN ('low', 'caution'))
                  AND category IS NOT NULL AND category != '' AND category != '未分类' AND category != '其他'
                ORDER BY created_at DESC
                """
            )
            cat_rows = await cat_cur.fetchall()

        ent_groups: dict[str, dict[str, Any]] = {}
        for r in ent_rows:
            if (r["entity_type"] or "") == "category":
                continue
            ek = r["entity_key"]
            g = ent_groups.setdefault(
                ek,
                {"name": r["entity_name"], "ids": [], "seen": set(), "titles": []},
            )
            iid = r["item_id"]
            if iid not in g["seen"]:
                g["seen"].add(iid)
                g["ids"].append(iid)
                if len(g["titles"]) < 3 and r["parsed_title"]:
                    g["titles"].append(str(r["parsed_title"])[:48])

        cat_groups: dict[str, dict[str, Any]] = {}
        for r in cat_rows:
            cname = str(r["category"]).strip()
            g = cat_groups.setdefault(cname, {"name": cname, "ids": [], "titles": []})
            g["ids"].append(r["id"])
            if len(g["titles"]) < 3 and r["parsed_title"]:
                g["titles"].append(str(r["parsed_title"])[:48])

        candidates: list[tuple[int, str, str, str, list[str], list[str]]] = []
        for ek, g in ent_groups.items():
            cnt = len(g["ids"])
            if cnt >= 3:
                candidates.append(
                    (
                        cnt,
                        f"ent:{ek}",
                        f"{g['name']} 精选",
                        f"自动聚合包含「{g['name']}」核心实体的 {cnt} 条高信噪比情报",
                        g["ids"],
                        g["titles"],
                    )
                )
        for cname, g in cat_groups.items():
            cnt = len(g["ids"])
            if cnt >= 3:
                candidates.append(
                    (
                        cnt,
                        f"cat:{cname.lower()}",
                        f"{cname} 专题库",
                        f"自动聚合「{cname}」领域下的 {cnt} 条可信收藏",
                        g["ids"],
                        g["titles"],
                    )
                )

        candidates.sort(key=lambda x: (-x[0], x[2]))
        chosen: list[CollectionSuggestion] = []
        chosen_sets: list[set[str]] = []
        for cnt, key, name, desc, ids, titles in candidates:
            id_set = set(ids)
            if any(
                len(id_set & prev) / max(1, min(len(id_set), len(prev))) >= 0.78
                for prev in chosen_sets
            ):
                continue
            color = _SUGGEST_PALETTE[len(chosen) % len(_SUGGEST_PALETTE)]
            chosen.append(
                CollectionSuggestion(
                    key=key,
                    name=name[:60],
                    description=desc[:240],
                    color=color,
                    item_ids=ids[:200],
                    item_count=len(ids),
                    sample_titles=titles,
                    already_exists=name.lower() in existing_names,
                )
            )
            chosen_sets.append(id_set)
            if len(chosen) >= max_suggestions:
                break
        return chosen

    async def apply_smart_collection(self, req: ApplyCollectionSuggestionRequest) -> CollectionResponse:
        """Create or reuse a collection and attach all suggested items atomically."""
        now = utc_now_iso()
        clean_name = req.name.strip()
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT id, name, description, color, created_at, updated_at FROM collections WHERE LOWER(name) = LOWER(?)",
                (clean_name,),
            )
            row = await cur.fetchone()
            if row:
                col_id = row["id"]
                created_at = row["created_at"]
                color = row["color"]
                desc = row["description"]
                name = row["name"]
            else:
                col_id = new_id()
                created_at = now
                color = req.color.strip() or "#1a73e8"
                desc = req.description.strip()
                name = clean_name
                await conn.execute(
                    """
                    INSERT INTO collections (id, name, description, color, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (col_id, name, desc, color, now, now),
                )

            unique_ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))
            valid_ids: list[str] = []
            for start in range(0, len(unique_ids), 200):
                chunk = unique_ids[start : start + 200]
                ph = ",".join("?" for _ in chunk)
                vcur = await conn.execute(f"SELECT id FROM items WHERE id IN ({ph})", chunk)
                valid_ids.extend(r["id"] for r in await vcur.fetchall())

            if valid_ids:
                await conn.executemany(
                    "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                    [(col_id, iid, now) for iid in valid_ids],
                )
                await conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now, col_id))

            cnt_cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM collection_items WHERE collection_id = ?",
                (col_id,),
            )
            item_count = int((await cnt_cur.fetchone())["cnt"])
            await conn.commit()
            self.db.bump_version()

        return CollectionResponse(
            id=col_id,
            name=name,
            description=desc,
            color=color,
            item_count=item_count,
            created_at=created_at,
            updated_at=now,
        )
