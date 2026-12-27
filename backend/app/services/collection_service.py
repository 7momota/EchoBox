from __future__ import annotations

import asyncio
import io
import json
import logging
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
    AutoRuleActions,
    CollectionCreateRequest,
    CollectionResponse,
    CollectionSuggestion,
)
from app.services.item_service import ItemService

logger = logging.getLogger(__name__)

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
    expected_assets = 0
    bundled_assets = 0
    missing_assets: list[str] = []
    media_root_res = media_root.resolve()

    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, r in enumerate(items, start=1):
            iid = r["id"]
            asset_links: list[tuple[str, str]] = []

            def _bundle_file(rel: str | None, label: str, links=asset_links) -> None:
                nonlocal expected_assets, bundled_assets
                if not rel:
                    return
                expected_assets += 1
                name = re.split(r"[\\/]", rel)[-1]
                name = re.sub(r"[^\w. ()-]", "_", name)[:120] or "附件"
                try:
                    src = (media_root_res / rel).resolve()
                    if not src.is_relative_to(media_root_res) or not src.is_file():
                        missing_assets.append(f"{name}（缺失）")
                        return
                    arc_rel = f"assets/{src.name}"
                    if arc_rel not in written_assets:
                        zf.write(src, arcname=arc_rel)
                        written_assets.add(arc_rel)
                    links.append((label, arc_rel))
                    bundled_assets += 1
                except (ValueError, OSError, RuntimeError):
                    missing_assets.append(f"{name}（读取失败）")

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
        if missing_assets:
            logger.warning("Collection export bundled %d/%d attachment references", bundled_assets, expected_assets)
            index_lines.extend(["", "## 导出完整性提示", "",
                                f"已打包附件引用 {bundled_assets}/{expected_assets}，以下附件未能导出：", ""])
            index_lines.extend(f"- {name}" for name in missing_assets[:50])
            if len(missing_assets) > 50:
                index_lines.append(f"- 另有 {len(missing_assets) - 50} 项未列出")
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
        total = None if to_file is None else conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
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


_COLLECTION_SELECT = """SELECT c.*,
    (SELECT COUNT(*) FROM collection_items WHERE collection_id = c.id) AS item_count
    FROM collections c"""
_SUGGEST_FILTER = """i.is_archived = 0 AND i.status IN ('completed', 'degraded')
                     AND (i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))"""


async def _insert_collection(conn, name, description, color, now):
    cid = new_id()
    await conn.execute(
        """INSERT INTO collections (id, name, description, color, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""", (cid, name, description, color, now, now))
    return CollectionResponse(id=cid, name=name, description=description, color=color,
                              item_count=0, created_at=now, updated_at=now)


def _suggestion_groups(rows, *, entity: bool):
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        if entity and row["entity_type"] == "category":
            continue
        key = row["entity_key"] if entity else str(row["category"]).strip()
        if key not in groups:
            groups[key] = {"name": row["entity_name"] if entity else key, "items": {}, "titles": []}
        group = groups[key]
        # Preserve descending creation order and keep only the first occurrence of each item.
        if row["item_id"] not in group["items"]:
            group["items"][row["item_id"]] = None
            if len(group["titles"]) < 3 and row["parsed_title"]:
                group["titles"].append(str(row["parsed_title"])[:48])
    for key, group in groups.items():
        count = len(group["items"])
        if count < 3:
            continue
        name = group["name"]
        if entity:
            label, title = f"ent:{key}", f"{name} 精选"
            desc = f"自动聚合包含「{name}」核心实体的 {count} 条高信噪比情报"
        else:
            label, title = f"cat:{key.lower()}", f"{name} 专题库"
            desc = f"自动聚合「{name}」领域下的 {count} 条可信收藏"
        yield count, label, title, desc, list(group["items"]), group["titles"]


class CollectionService:
    """Manages thematic Collections (专题合集) and Obsidian/Notion-ready Markdown ZIP export."""

    def __init__(self, db: Database, item_service: ItemService) -> None:
        self.db = db
        self.item_service = item_service

    @cached_read(1, http_route="list_collections")
    async def list_collections(self) -> list[CollectionResponse]:
        async with self.db.connect() as conn:
            rows = await conn.execute_fetchall(
                f"{_COLLECTION_SELECT} ORDER BY c.updated_at DESC, c.created_at DESC")
        return [
            CollectionResponse(id=r["id"], name=r["name"], description=r["description"] or "",
                               color=r["color"] or "#2563eb", item_count=r["item_count"],
                               created_at=r["created_at"], updated_at=r["updated_at"])
            for r in rows
        ]

    async def create_collection(self, payload: CollectionCreateRequest) -> CollectionResponse:
        name = payload.name.strip()
        if not name:
            raise ValueError("专题名称不能为空")
        try:
            async with self.db.connect() as conn:
                result = await _insert_collection(conn, name, payload.description.strip(),
                                                  payload.color.strip() or "#2563eb", utc_now_iso())
                await conn.commit()
                return result
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"专题「{name}」已存在") from exc

    async def _delete(self, sql, params) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(sql, params)
            await conn.commit()
            return cur.rowcount > 0

    async def delete_collection(self, collection_id: str) -> bool:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            if not cur.rowcount:
                await conn.rollback()
                return False
            rules = await conn.execute_fetchall(
                """SELECT id, actions_json, is_enabled FROM auto_rules
                   WHERE CASE WHEN json_valid(actions_json)
                              THEN json_extract(actions_json, '$.add_collection_id') END = ?""",
                (collection_id,),
            )
            now = utc_now_iso()
            for rule in rules:
                actions = json.loads(rule["actions_json"])
                actions["add_collection_id"] = None
                has_action = AutoRuleActions.model_validate(actions).has_non_collection_action()
                enabled = rule["is_enabled"] if has_action else 0
                await conn.execute(
                    "UPDATE auto_rules SET actions_json = ?, is_enabled = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(actions, ensure_ascii=False), enabled, now, rule["id"]),
                )
            await conn.commit()
        self.db.bump_version()
        return True

    async def add_item(self, collection_id: str, item_id: str) -> bool:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            # Check both parents in the write itself. A duplicate still refreshes the collection.
            cur = await conn.execute(
                "UPDATE collections SET updated_at = ? WHERE id = ? AND EXISTS (SELECT 1 FROM items WHERE id = ?)",
                (now, collection_id, item_id))
            if cur.rowcount:
                await conn.execute(
                    "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                    (collection_id, item_id, now))
            await conn.commit()
            return cur.rowcount > 0

    async def remove_item(self, collection_id: str, item_id: str) -> bool:
        return await self._delete("DELETE FROM collection_items WHERE collection_id = ? AND item_id = ?",
                                  (collection_id, item_id))

    async def _export(self, collection_id, to_file):
        return await asyncio.to_thread(
            _stream_export, self.db.db_path, self.item_service.settings.media_path, collection_id, to_file)

    async def _load_export_bundle(
        self, collection_id: str | None = None
    ) -> tuple[str, list[dict[str, Any]], dict[str, list[dict[str, Any]]]] | None:
        return await self._export(collection_id, None)

    async def export_zip(self, collection_id: str | None = None) -> tuple[str, bytes] | None:
        return await self._export(collection_id, False)

    async def export_zip_to_file(self, collection_id: str | None = None) -> tuple[str, Path] | None:
        return await self._export(collection_id, True)

    async def suggest_smart_collections(self, max_suggestions: int = 6) -> list[CollectionSuggestion]:
        """Zero-LLM sub-20ms smart topic clustering from item_entities & categories."""
        max_suggestions = max(1, min(12, max_suggestions))
        async with self.db.connect() as conn:
            names = await conn.execute_fetchall("SELECT LOWER(name) FROM collections")
            existing_names = {str(r[0] or "").strip() for r in names}
            ent_rows = await conn.execute_fetchall(
                f"""SELECT ie.entity_key, ie.entity_name, ie.entity_type, ie.item_id, i.parsed_title
                    FROM item_entities ie JOIN items i ON i.id = ie.item_id
                    WHERE {_SUGGEST_FILTER} ORDER BY i.created_at DESC""")
            cat_rows = await conn.execute_fetchall(
                f"""SELECT i.id AS item_id, i.category, i.parsed_title FROM items i
                    WHERE {_SUGGEST_FILTER} AND i.category NOT IN ('', '未分类', '其他')
                    ORDER BY i.created_at DESC""")

        candidates = list(_suggestion_groups(ent_rows, entity=True))
        candidates.extend(_suggestion_groups(cat_rows, entity=False))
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
            # Serialize case-insensitive lookup and creation, including concurrent requests.
            await conn.execute("BEGIN IMMEDIATE")
            rows = await conn.execute_fetchall(
                f"{_COLLECTION_SELECT} WHERE LOWER(c.name) = LOWER(?) LIMIT 1", (clean_name,))
            row = next(iter(rows), None)
            if row:
                result = CollectionResponse(id=row["id"], name=row["name"], description=row["description"],
                                            color=row["color"], item_count=row["item_count"],
                                            created_at=row["created_at"], updated_at=now)
            else:
                result = await _insert_collection(conn, clean_name, req.description.strip(),
                                                  req.color.strip() or "#1a73e8", now)

            ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))
            # The request schema caps item_ids at 200. Only new links contribute to rowcount.
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = await conn.execute(
                    f"""INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at)
                        SELECT ?, id, ? FROM items WHERE id IN ({placeholders})""",
                    (result.id, now, *ids))
                result.item_count += cur.rowcount
                if row:
                    # Refresh duplicates too, but preserve updated_at for entirely missing IDs.
                    await conn.execute(
                        f"""UPDATE collections SET updated_at = ? WHERE id = ?
                            AND (? OR EXISTS (SELECT 1 FROM items WHERE id IN ({placeholders})))""",
                        (now, result.id, cur.rowcount, *ids))
            await conn.commit()
            self.db.bump_version()
            return result
