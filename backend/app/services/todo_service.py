from __future__ import annotations

from typing import Any

import aiosqlite

from app.core.read_cache import cached_read
from app.core.db import Database
from app.models.domain import new_id, utc_now_iso
from app.models.schemas import ExtractedTodo, ReplacedTodo, TodoCreateRequest, TodoResponse, TodoUpdateRequest


def _normalized(title: str) -> str:
    return " ".join(title.split()).casefold()


async def reconcile_suggestions(
    conn: aiosqlite.Connection, item_id: str, suggestions: list[ExtractedTodo], now: str,
    *, quarantined: bool, fallback: bool,
) -> None:
    """Called under the worker's existing write lock. Keep user work and stable IDs."""
    if quarantined:
        await conn.execute(
            "DELETE FROM todos WHERE item_id=? AND is_completed=0 AND is_manual=0", (item_id,)
        )
        return
    if fallback:
        # A failed extraction says nothing about the validity of earlier actions.
        return
    rows = await (await conn.execute("SELECT * FROM todos WHERE item_id=?", (item_id,))).fetchall()
    protected = {_normalized(r["title"]) for r in rows if r["is_manual"] and not r["is_completed"]}
    manual_keys = {(_normalized(r["title"]), r["due_date"], r["due_hint"])
                   for r in rows if r["is_manual"]}
    active_keys = {(_normalized(r["title"]), r["due_date"], r["due_hint"])
                   for r in rows if not r["is_manual"] and not r["is_completed"]}
    completed = {(_normalized(r["title"]), r["due_date"], r["due_hint"]) for r in rows if r["is_completed"]}
    pending = {}
    for task in suggestions:
        name = _normalized(task.title)
        key = (name, task.due_date, task.due_hint)
        if (name and key not in manual_keys and key not in completed
                and (name not in protected or key in active_keys)):
            pending.setdefault(key, task)

    retained: set[tuple[str, str | None, str | None]] = set()
    priority_updates: list[tuple[str, str, str]] = []
    replacements_to_insert: list[tuple[Any, ...]] = []
    todos_to_delete: list[tuple[str]] = []
    for row in rows:
        if row["is_manual"] or row["is_completed"]:
            continue
        key = (_normalized(row["title"]), row["due_date"], row["due_hint"])
        match = pending.pop(key, None)
        if match is not None:
            retained.add(key)
            if row["priority"] != match.priority:
                priority_updates.append((match.priority, now, row["id"]))
            continue
        if key not in completed and key not in manual_keys and key not in retained:
            replacements_to_insert.append(
                (
                    row["id"],
                    item_id,
                    row["title"],
                    row["due_hint"],
                    row["due_date"],
                    row["priority"],
                    row["created_at"],
                    now,
                )
            )
        todos_to_delete.append((row["id"],))
    if priority_updates:
        await conn.executemany(
            "UPDATE todos SET priority=?, updated_at=? WHERE id=?",
            priority_updates,
        )
    if replacements_to_insert:
        await conn.executemany(
            """
            INSERT INTO todo_replacements(
                id, item_id, title, due_hint, due_date, priority, created_at, replaced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            replacements_to_insert,
        )
    if todos_to_delete:
        await conn.executemany("DELETE FROM todos WHERE id=?", todos_to_delete)
    if replacements_to_insert:
        await conn.execute(
            """
            DELETE FROM todo_replacements WHERE id IN (
                SELECT id FROM todo_replacements
                ORDER BY replaced_at DESC, id DESC LIMIT -1 OFFSET 100
            )
            """
        )
    if pending:
        await conn.executemany(
            """
            INSERT INTO todos(
                id, item_id, title, due_hint, due_date, priority,
                is_completed, is_manual, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            [
                (new_id(), item_id, td.title.strip(), td.due_hint, td.due_date, td.priority, now, now)
                for td in pending.values()
            ],
        )
    if pending or retained:
        # A suggestion that came back naturally no longer needs a restore button.
        current = set(pending) | retained
        past = await (
            await conn.execute("SELECT * FROM todo_replacements WHERE item_id=?", (item_id,))
        ).fetchall()
        stale_rep_ids = [
            (old["id"],)
            for old in past
            if (_normalized(old["title"]), old["due_date"], old["due_hint"]) in current
        ]
        if stale_rep_ids:
            await conn.executemany("DELETE FROM todo_replacements WHERE id=?", stale_rep_ids)


def _row_to_todo(row: Any) -> TodoResponse:
    return TodoResponse(
        id=row["id"],
        item_id=row["item_id"],
        item_title=row["item_title"],
        item_source_type=row["item_source_type"],
        title=row["title"],
        due_hint=row["due_hint"],
        due_date=row["due_date"],
        priority=row["priority"],
        is_completed=bool(row["is_completed"]),
        is_manual=bool(row["is_manual"]),
        completed_at=row["completed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class TodoService:
    """Manages AI-extracted and manual todos linked back to source items."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @cached_read(3, http_route="list_todos")
    async def list_todos(self, completed: str = "all") -> list[TodoResponse]:
        where = ""
        params: list[Any] = []
        if completed == "false":
            where = "WHERE t.is_completed = 0"
        elif completed == "true":
            where = "WHERE t.is_completed = 1"

        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT t.*, i.parsed_title AS item_title, i.source_type AS item_source_type
                FROM todos t
                LEFT JOIN items i ON i.id = t.item_id
                {where}
                ORDER BY t.is_completed ASC,
                         (t.due_date IS NULL) ASC,
                         t.due_date ASC,
                         t.created_at DESC
                """,
                params,
            )
            rows = await cur.fetchall()
        return [_row_to_todo(r) for r in rows]

    async def create_todo(self, payload: TodoCreateRequest) -> TodoResponse:
        title = (payload.title or "").strip()
        if not title:
            raise ValueError("待办内容不能为空")
        item_id = (payload.item_id or "").strip() or None
        due_hint = (payload.due_hint or "").strip() or None
        due_date = (payload.due_date or "").strip() or None
        todo_id = new_id()
        now = utc_now_iso()
        async with self.db.connect() as conn:
            if item_id is not None:
                chk = await conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
                if not await chk.fetchone():
                    raise ValueError("关联的情报条目不存在")
            await conn.execute(
                """
                INSERT INTO todos (
                    id, item_id, title, due_hint, due_date, priority, is_completed, is_manual, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
                """,
                (
                    todo_id,
                    item_id,
                    title,
                    due_hint,
                    due_date,
                    payload.priority,
                    now,
                    now,
                ),
            )
            await conn.commit()
            cur = await conn.execute(
                """
                SELECT t.*, i.parsed_title AS item_title, i.source_type AS item_source_type
                FROM todos t
                LEFT JOIN items i ON i.id = t.item_id
                WHERE t.id = ?
                """,
                (todo_id,),
            )
            row = await cur.fetchone()
        return _row_to_todo(row)

    async def update_todo(self, todo_id: str, payload: TodoUpdateRequest) -> TodoResponse | None:
        updates: list[str] = []
        params: list[Any] = []
        now = utc_now_iso()
        fields_set = payload.model_fields_set

        if "title" in fields_set and payload.title is not None:
            clean_title = payload.title.strip()
            if not clean_title:
                raise ValueError("待办内容不能为空")
            updates.append("title = ?")
            params.append(clean_title)
        if "due_hint" in fields_set:
            updates.append("due_hint = ?")
            params.append((payload.due_hint or "").strip() or None)
        if "due_date" in fields_set:
            updates.append("due_date = ?")
            params.append((payload.due_date or "").strip() or None)
        if "priority" in fields_set and payload.priority is not None:
            updates.append("priority = ?")
            params.append(payload.priority)
        if "is_completed" in fields_set and payload.is_completed is not None:
            updates.append("is_completed = ?")
            params.append(1 if payload.is_completed else 0)
            updates.append("completed_at = ?")
            params.append(now if payload.is_completed else None)

        if updates or payload.keep:
            # An explicit edit, even if only the date or priority changed, belongs to the user.
            updates.append("is_manual = 1")
            updates.append("updated_at = ?")
            params.append(now)
            params.append(todo_id)
            async with self.db.connect() as conn:
                cur = await conn.execute(
                    f"UPDATE todos SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                await conn.commit()
                if cur.rowcount == 0:
                    return None

        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT t.*, i.parsed_title AS item_title, i.source_type AS item_source_type
                FROM todos t
                LEFT JOIN items i ON i.id = t.item_id
                WHERE t.id = ?
                """,
                (todo_id,),
            )
            row = await cur.fetchone()
        return _row_to_todo(row) if row else None

    @cached_read(1, http_route="replacements")
    async def replacements(self) -> list[ReplacedTodo]:
        async with self.db.connect() as conn:
            rows = await (await conn.execute("""
                SELECT r.*, i.parsed_title AS item_title FROM todo_replacements r
                JOIN items i ON i.id=r.item_id
                WHERE COALESCE(i.quality_level,'normal') NOT IN ('low','caution')
                ORDER BY r.replaced_at DESC, r.id DESC LIMIT 100
            """)).fetchall()
        return [ReplacedTodo(**dict(row)) for row in rows]

    async def restore(self, todo_id: str) -> str | None:
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute("""
                SELECT r.* FROM todo_replacements r JOIN items i ON i.id=r.item_id
                WHERE r.id=? AND COALESCE(i.quality_level,'normal') NOT IN ('low','caution')
            """, (todo_id,))).fetchone()
            if not row:
                # A lost response can be retried without creating a duplicate.
                existing = await (await conn.execute(
                    "SELECT id FROM todos WHERE id=? AND is_manual=1", (todo_id,))).fetchone()
                await conn.rollback()
                return existing["id"] if existing else None
            tasks = await (await conn.execute(
                "SELECT title,due_hint,due_date FROM todos WHERE item_id=?", (row["item_id"],))).fetchall()
            if any(_normalized(t["title"]) == _normalized(row["title"]) and
                   (t["due_date"], t["due_hint"]) == (row["due_date"], row["due_hint"]) for t in tasks):
                await conn.rollback()
                raise ValueError("相同的待办已在清单里，请核对后再处理")
            await conn.execute("""
                INSERT INTO todos(id,item_id,title,due_hint,due_date,priority,created_at,updated_at,is_manual)
                VALUES (?,?,?,?,?,?,?,?,1)
            """, (todo_id, row["item_id"], row["title"], row["due_hint"], row["due_date"],
                  row["priority"], row["created_at"], utc_now_iso()))
            await conn.execute("DELETE FROM todo_replacements WHERE id=?", (todo_id,))
            await conn.commit()
        return todo_id

    async def discard(self, todo_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM todo_replacements WHERE id=?", (todo_id,))
            await conn.commit()
            return cur.rowcount > 0

    async def delete_todo(self, todo_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM todos WHERE id = ?", (todo_id,))
            await conn.commit()
            return cur.rowcount > 0
