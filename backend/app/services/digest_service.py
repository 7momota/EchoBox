from __future__ import annotations

import html
import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import Settings
from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.tz import get_local_tz as get_tz
from app.models.domain import ItemStatus, new_id, utc_now_iso
from app.models.schemas import (
    DigestBlocks,
    DigestCategoryStat,
    DigestDetail,
    DigestListItem,
    DigestStats,
    DigestTodoHighlight,
)
from app.services.llm_service import LLMService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)


def compute_period_bounds(
    digest_type: str,
    tz_name: str,
    period_key: str | None = None,
) -> tuple[str, str, str, str]:
    """Return (period_key, period_start_utc, period_end_utc, human_label)."""
    tz = get_tz(tz_name)
    now_local = datetime.now(tz)

    if digest_type == "daily":
        if period_key:
            try:
                day = datetime.strptime(period_key.strip(), "%Y-%m-%d").replace(tzinfo=tz)
            except ValueError as exc:
                raise ValueError("日报日期格式应为 YYYY-MM-DD") from exc
        else:
            day = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        period_key = day.strftime("%Y-%m-%d")
        start_local = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end_local = start_local + timedelta(days=1) - timedelta(seconds=1)
        label = period_key
    else:
        if period_key:
            cleaned_key = period_key.strip().upper()
            if "-W" not in cleaned_key:
                raise ValueError("周报周期格式应为 YYYY-Www（例如 2026-W15）")
            try:
                year_s, week_s = cleaned_key.split("-W", 1)
                yr, wk = int(year_s), int(week_s)
                start_local = datetime.fromisocalendar(yr, wk, 1).replace(tzinfo=tz)
                period_key = f"{yr:04d}-W{wk:02d}"
            except ValueError as exc:
                raise ValueError("周报周期格式无效，应为 YYYY-Www") from exc
        else:
            iso = now_local.isocalendar()
            period_key = f"{iso.year:04d}-W{iso.week:02d}"
            start_local = datetime.fromisocalendar(iso.year, iso.week, 1).replace(tzinfo=tz)
        end_local = start_local + timedelta(days=7) - timedelta(seconds=1)
        label = f"{period_key} ({start_local.strftime('%m.%d')}-{end_local.strftime('%m.%d')})"

    start_utc = start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc = end_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return period_key, start_utc, end_utc, label


def render_digest_markdown(blocks: DigestBlocks) -> str:
    lines: list[str] = [
        f"# {blocks.title or '个人情报摘要'}",
        "",
        "## 本期速览",
        "",
        blocks.overview,
        "",
        f"> 本期共汇总 **{blocks.stats.total_items}** 条情报。",
    ]

    if blocks.stats.by_category:
        lines.extend(["", "## 领域分布", ""])
        for cat in blocks.stats.by_category:
            lines.append(f"- **{cat.name}**：{cat.count} 条（{cat.percent}%）")

    if blocks.top_picks:
        lines.extend(["", "## 重点推荐", ""])
        for pick in blocks.top_picks:
            lines.append(f"- **{pick.title}**：{pick.reason}")

    if blocks.theme_clusters:
        lines.extend(["", "## 主题聚类与复盘", ""])
        for cluster in blocks.theme_clusters:
            lines.append(f"### {cluster.theme}")
            lines.append("")
            lines.append(cluster.summary)
            lines.append("")

    if blocks.todo_highlights:
        lines.extend(["", "## 待办提醒", ""])
        for td in blocks.todo_highlights:
            mark = "x" if td.is_completed else " "
            due = f"（{td.due_hint}）" if td.due_hint else ""
            lines.append(f"- [{mark}] {td.title}{due}")

    return "\n".join(lines).strip() + "\n"


class DigestService:
    """Generates Daily & Weekly structured digests and manages APScheduler cron jobs."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        settings_service: SettingsService,
        llm_service: LLMService,
        wecom_connector: Any = None,
        backup_service: Any = None,
        radar_service: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.settings_service = settings_service
        self.llm_service = llm_service
        self.wecom_connector = wecom_connector
        self.backup_service = backup_service
        self.radar_service = radar_service
        self.scheduler = AsyncIOScheduler(timezone=get_tz(settings.tz))

    @property
    def is_scheduler_running(self) -> bool:
        return bool(self.scheduler.running)

    async def start_scheduler(self) -> None:
        if not self.scheduler.running:
            self.scheduler.start()
        await self.reschedule()

    async def stop_scheduler(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def reschedule(self) -> None:
        schedule = await self.settings_service.get_digest_schedule()
        tz = get_tz(self.settings.tz)

        for job_id in (
            "echobox_daily_digest",
            "echobox_weekly_digest",
            "echobox_daily_backup",
            "echobox_radar_patrol",
        ):
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)

        if self.radar_service is not None:
            self.scheduler.add_job(
                self._scheduled_radar_patrol,
                trigger=IntervalTrigger(minutes=5, timezone=tz),
                id="echobox_radar_patrol",
                replace_existing=True,
                max_instances=1,
            )

        if self.backup_service is not None:
            self.scheduler.add_job(
                self._scheduled_backup,
                trigger=CronTrigger(hour=3, minute=30, timezone=tz),
                id="echobox_daily_backup",
                replace_existing=True,
            )

        if schedule.get("daily_enabled", True):
            self.scheduler.add_job(
                self._scheduled_run,
                trigger=CronTrigger(
                    hour=int(schedule.get("daily_hour", 22)),
                    minute=int(schedule.get("daily_minute", 0)),
                    timezone=tz,
                ),
                id="echobox_daily_digest",
                args=["daily"],
                replace_existing=True,
            )

        if schedule.get("weekly_enabled", True):
            dow = str(schedule.get("weekly_day_of_week", "sun")).strip().lower()
            if dow not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
                logger.warning("Invalid weekly_day_of_week=%r in DB; falling back to 'sun'", dow)
                dow = "sun"
            self.scheduler.add_job(
                self._scheduled_run,
                trigger=CronTrigger(
                    day_of_week=dow,
                    hour=int(schedule.get("weekly_hour", 22)),
                    minute=int(schedule.get("weekly_minute", 0)),
                    timezone=tz,
                ),
                id="echobox_weekly_digest",
                args=["weekly"],
                replace_existing=True,
            )

    async def _scheduled_backup(self) -> None:
        if self.backup_service is None:
            return
        try:
            info = await self.backup_service.create_backup(keep_last=7)
            logger.info("Scheduled SQLite backup created: %s (%d bytes)",
                        info["filename"], info["size_bytes"])
        except Exception as exc:
            logger.exception("Scheduled SQLite backup failed: %s", exc)

    async def _scheduled_radar_patrol(self) -> None:
        if self.radar_service is None:
            return
        try:
            results = await self.radar_service.poll_due_feeds(force_all=False)
            ingested = sum(r.ingested_count for r in results)
            if ingested:
                logger.info("Scheduled Signal Radar patrol ingested %d new items across %d feeds",
                            ingested, len(results))
        except Exception as exc:
            logger.warning("Scheduled Signal Radar feed patrol failed: %s", exc)

        probe_fn = getattr(self.radar_service, "probe_due_queries", None)
        if callable(probe_fn):
            try:
                q_results = await probe_fn(force_all=False)
                q_ingested = sum(r.total_ingested for r in q_results)
                if q_ingested:
                    logger.info(
                        "Scheduled Keyword Radar patrol ingested %d new items across %d queries",
                        q_ingested,
                        len(q_results),
                    )
            except Exception as exc:
                logger.warning("Scheduled Keyword Radar patrol failed: %s", exc)

    async def push_digest_to_wecom(
        self, digest: DigestDetail, custom_url: str | None = None,
    ) -> dict[str, Any]:
        if self.wecom_connector is None or not self.wecom_connector.is_enabled():
            raise RuntimeError("企业微信自建应用尚未启用，无法推送日报卡片")
        schedule = await self.settings_service.get_digest_schedule()
        url = self.settings.card_link(custom_url or schedule.get("wecom_push_url"))
        blk = digest.blocks or {}
        picks = blk.get("top_picks") or []
        todos = blk.get("todo_highlights") or []

        def _clip(text: str, limit: int) -> str:
            s = (text or "").strip().replace("\n", " ")
            return html.escape(s[:limit] + ("…" if len(s) > limit else ""))

        # Budget each HTML block safely within WeCom's 512-byte textcard description limit
        desc_lines = [
            f"<div class=\"gray\">{html.escape(digest.period_key)} · 共汇总 {digest.item_count} 条情报</div>",
            f"<div class=\"normal\">{_clip(digest.overview or '', 68)}</div>",
        ]
        if picks:
            top_titles = " / ".join(_clip(str(p.get("title") or ""), 16) for p in picks[:2] if p.get("title"))
            if top_titles:
                cand = f"<div class=\"highlight\">重点：{top_titles}</div>"
                if len(("\n".join(desc_lines + [cand])).encode("utf-8")) <= 490:
                    desc_lines.append(cand)
        if todos:
            todo_txt = _clip(str(todos[0].get("title") or ""), 22)
            if todo_txt:
                cand = f"<div class=\"highlight\">待办：{todo_txt}</div>"
                if len(("\n".join(desc_lines + [cand])).encode("utf-8")) <= 490:
                    desc_lines.append(cand)

        return await self.wecom_connector.send_textcard(
            title=digest.title or "EchoBox 每日情报日报",
            description="\n".join(desc_lines),
            url=url,
            btntxt="查看日报",
        )

    async def _scheduled_run(self, digest_type: str) -> None:
        try:
            # Tasks can change independently of the items in this period.
            pkey, start_utc, end_utc, _ = compute_period_bounds(digest_type, self.settings.tz)
            force_regen = False
            async with self.db.connect() as conn:
                d_cur = await conn.execute(
                    "SELECT updated_at, blocks_json FROM digests WHERE digest_type = ? AND period_key = ?"
                    " AND status = 'completed'",
                    (digest_type, pkey),
                )
                d_row = await d_cur.fetchone()
                if d_row:
                    n_cur = await conn.execute(
                        """
                        SELECT 1 FROM items
                        WHERE status IN (?, ?)
                          AND created_at >= ? AND created_at <= ?
                          AND updated_at > ?
                        LIMIT 1
                        """,
                        (ItemStatus.COMPLETED, ItemStatus.DEGRADED, start_utc, end_utc, d_row["updated_at"]),
                    )
                    force_regen = bool(await n_cur.fetchone())
                    if not force_regen:
                        changed = await conn.execute(
                            "SELECT 1 FROM todos WHERE updated_at > ? OR created_at > ? LIMIT 1",
                            (d_row["updated_at"], d_row["updated_at"]),
                        )
                        force_regen = bool(await changed.fetchone())
                    if not force_regen:
                        # A deleted task has no updated_at to compare. Check the saved IDs too.
                        changed = await conn.execute(
                            """SELECT 1 FROM json_each(?, '$.todo_highlights') AS h
                               LEFT JOIN todos AS t ON t.id = json_extract(h.value, '$.todo_id')
                               WHERE json_extract(h.value, '$.todo_id') IS NOT NULL
                                 AND (t.id IS NULL OR t.is_completed !=
                                      COALESCE(json_extract(h.value, '$.is_completed'), 0))
                               LIMIT 1""",
                            (d_row["blocks_json"] or "{}",),
                        )
                        force_regen = bool(await changed.fetchone())

            result = await self.generate(digest_type=digest_type, force=force_regen, skip_if_empty=True)
            if result is None:
                logger.info("Scheduled %s digest skipped (no items in period)", digest_type)
            else:
                logger.info("Scheduled %s digest generated: %s", digest_type, result.period_key)
                schedule = await self.settings_service.get_digest_schedule()
                if (schedule.get("wecom_push_enabled") and self.wecom_connector
                        and self.wecom_connector.is_enabled()):
                    try:
                        await self.push_digest_to_wecom(result)
                        logger.info("Pushed scheduled %s digest card to WeCom", digest_type)
                    except Exception as push_exc:
                        logger.warning("Failed to push %s digest to WeCom: %s", digest_type, push_exc)
        except Exception as exc:
            logger.exception("Scheduled %s digest failed: %s", digest_type, exc)

    @staticmethod
    async def _hydrate_todos(conn, blocks: DigestBlocks, candidates: list) -> None:
        # Resolve only references sent to the model. A title alone must be unambiguous.
        ids = {row["id"] for row in candidates}
        titles = {}
        for row in candidates:
            title = row["title"].strip()
            titles[title] = row["id"] if title not in titles else None
        selected = []
        for highlight in blocks.todo_highlights:
            key = highlight.todo_id or titles.get(highlight.title.strip())
            if key in ids and key not in selected:
                selected.append(key)
        blocks.todo_highlights = []
        if not selected:
            return
        # Titles, due dates and completion may have changed during generation.
        rows = await conn.execute_fetchall(
            """SELECT t.id, t.title, t.due_hint, t.due_date, t.is_completed
               FROM todos t LEFT JOIN items i ON i.id = t.item_id
               WHERE t.id IN (SELECT value FROM json_each(?))
                 AND COALESCE(i.quality_level, '') NOT IN ('low', 'caution')""",
            (json.dumps(selected),),
        )
        current = {r["id"]: r for r in rows}
        for key in selected:
            if row := current.get(key):
                blocks.todo_highlights.append(DigestTodoHighlight(
                    todo_id=key, title=row["title"], due_hint=row["due_hint"] or row["due_date"],
                    is_completed=bool(row["is_completed"]),
                ))

    async def generate(
        self,
        digest_type: str = "daily",
        period_key: str | None = None,
        force: bool = True,
        skip_if_empty: bool = False,
    ) -> DigestDetail | None:
        pkey, start_utc, end_utc, label = compute_period_bounds(
            digest_type=digest_type,
            tz_name=self.settings.tz,
            period_key=period_key,
        )

        # Return existing if not forcing regeneration
        if not force:
            async with self.db.connect() as conn:
                cur = await conn.execute(
                    "SELECT * FROM digests WHERE digest_type = ? AND period_key = ? AND status = 'completed'",
                    (digest_type, pkey),
                )
                existing = await cur.fetchone()
            if existing:
                return self._detail(existing)

        tz = get_tz(self.settings.tz)
        start_day = datetime.fromisoformat(start_utc).astimezone(tz).date()
        end_day = datetime.fromisoformat(end_utc).astimezone(tz).date()
        upcoming_end = end_day + timedelta(days=7)

        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT id, source_type, parsed_title, summary_tldr, category, tags_json,
                       user_note, quality_level, signal_score, created_at
                FROM items
                WHERE status IN (?, ?)
                  AND created_at >= ? AND created_at <= ?
                ORDER BY created_at ASC
                """,
                (ItemStatus.COMPLETED, ItemStatus.DEGRADED, start_utc, end_utc),
            )
            all_period_rows = list(await cur.fetchall())
            quarantined_rows = [r for r in all_period_rows if r["quality_level"] in ("low", "caution")]
            item_rows = [r for r in all_period_rows if r["quality_level"] not in ("low", "caution")]

            todo_cur = await conn.execute(
                """
                SELECT t.id, t.title, t.due_hint, t.due_date, t.priority, t.is_completed
                FROM todos t LEFT JOIN items i ON i.id = t.item_id
                WHERE t.is_completed = 0 AND COALESCE(i.quality_level, '') NOT IN ('low', 'caution')
                  AND t.created_at <= :end
                ORDER BY CASE
                    WHEN t.due_date BETWEEN :first AND :last THEN 0
                    WHEN t.due_date > :last AND t.due_date <= :upcoming THEN 1
                    WHEN t.created_at >= :start OR i.created_at BETWEEN :start AND :end THEN 2
                    WHEN t.due_date < :first THEN 3
                    ELSE 4 END,
                    t.due_date IS NULL, t.due_date, t.priority = 'high' DESC, t.created_at DESC, t.id
                LIMIT 20
                """,
                {"start": start_utc, "end": end_utc, "first": start_day.isoformat(),
                 "last": end_day.isoformat(), "upcoming": upcoming_end.isoformat()},
            )
            open_todos = list(await todo_cur.fetchall())

        if not all_period_rows:
            if skip_if_empty:
                return None
            raise ValueError(f"时间范围 {label} 内暂无已完成的情报条目，无法生成总结。")

        if not item_rows:
            # Avoid recommending quarantined items when none are eligible.
            stats = DigestStats(total_items=0, by_source={}, by_category=[])
            blocks = DigestBlocks(
                schema_version=1,
                digest_type="daily" if digest_type == "daily" else "weekly",
                title=f"{'今日情报日报' if digest_type == 'daily' else '本周情报周报'}（{label}）",
                overview=f"本期收集的 {len(quarantined_rows)} 条内容均被 AI 鉴真归入「风险与低质库」，已自动过滤，未纳入重点推荐。",
                stats=stats,
                top_picks=[],
                theme_clusters=[],
                todo_highlights=[],
            )
            return await self._save(digest_type, pkey, start_utc, end_utc, blocks, [], [])

        # Deterministic statistics (never hallucinated by LLM)
        source_counter = Counter(r["source_type"] for r in item_rows)
        cat_counter = Counter((r["category"] or "未分类") for r in item_rows)
        total = len(item_rows)
        stats = DigestStats(
            total_items=total,
            by_source=dict(source_counter),
            by_category=[
                DigestCategoryStat(
                    name=name,
                    count=cnt,
                    percent=round(cnt * 100 / total),
                )
                for name, cnt in cat_counter.most_common()
            ],
        )

        items_payload = [
            {
                "item_id": r["id"],
                "source_type": r["source_type"],
                "title": r["parsed_title"] or "",
                "category": r["category"] or "未分类",
                "tags": json.loads(r["tags_json"] or "[]"),
                "tldr": r["summary_tldr"] or "",
                "user_note": r["user_note"] or "",
                "signal_score": r["signal_score"],
                "created_at": r["created_at"],
            }
            for r in item_rows
        ]
        todos_payload = [
            {
                "todo_id": t["id"],
                "title": t["title"],
                "due_hint": t["due_hint"],
                "due_date": t["due_date"],
                "priority": t["priority"],
                "is_completed": bool(t["is_completed"]),
            }
            for t in open_todos
        ]

        gen_kwargs: dict[str, Any] = {
            "digest_type": digest_type,
            "period_label": label,
            "items_payload": items_payload,
            "open_todos_payload": todos_payload,
        }
        if quarantined_rows:
            gen_kwargs["quarantined_count"] = len(quarantined_rows)
        blocks = await self.llm_service.generate_digest_blocks(**gen_kwargs)
        blocks.stats = stats
        if not blocks.title:
            blocks.title = f"{'今日情报日报' if digest_type == 'daily' else '本周情报周报'}（{label}）"

        item_ids = [r["id"] for r in item_rows]
        return await self._save(digest_type, pkey, start_utc, end_utc, blocks, item_ids, open_todos)

    async def _save(
        self, digest_type: str, pkey: str, start_utc: str, end_utc: str, blocks: DigestBlocks,
        item_ids: list[str], open_todos: list,
    ) -> DigestDetail:
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await self._hydrate_todos(conn, blocks, open_todos)
            markdown_cache = render_digest_markdown(blocks)
            cur = await conn.execute(
                """
                INSERT INTO digests (
                    id, digest_type, period_key, period_start, period_end,
                    item_count, item_ids_json, title, blocks_json, markdown_cache,
                    status, error_message, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', NULL, ?, ?)
                ON CONFLICT(digest_type, period_key) DO UPDATE SET
                    period_start = excluded.period_start,
                    period_end = excluded.period_end,
                    item_count = excluded.item_count,
                    item_ids_json = excluded.item_ids_json,
                    title = excluded.title,
                    blocks_json = excluded.blocks_json,
                    markdown_cache = excluded.markdown_cache,
                    status = 'completed',
                    error_message = NULL,
                    updated_at = excluded.updated_at
                RETURNING *
                """,
                (
                    new_id(),
                    digest_type,
                    pkey,
                    start_utc,
                    end_utc,
                    len(item_ids),
                    json.dumps(item_ids),
                    blocks.title,
                    blocks.model_dump_json(),
                    markdown_cache,
                    now,
                    now,
                ),
            )
            saved = await cur.fetchone()
            await conn.commit()
        return self._detail(saved)

    @cached_read(8, http_route="list_digests")
    async def list_digests(self, digest_type: str | None = None, limit: int = 30) -> list[DigestListItem]:
        where = "WHERE digest_type = ?" if digest_type in ("daily", "weekly") else ""
        params = [digest_type, limit] if where else [limit]

        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT id, digest_type, period_key, period_start, period_end,
                       item_count, title,
                       COALESCE(json_extract(blocks_json, '$.overview'), '') AS overview,
                       status, error_message, created_at, updated_at
                FROM digests
                {where}
                ORDER BY period_end DESC, created_at DESC
                LIMIT ?
                """,
                params,
            )
            rows = await cur.fetchall()

        return [
            DigestListItem(
                id=r["id"],
                digest_type=r["digest_type"],
                period_key=r["period_key"],
                period_start=r["period_start"],
                period_end=r["period_end"],
                item_count=r["item_count"],
                title=r["title"],
                overview=r["overview"] or "",
                status=r["status"],
                error_message=r["error_message"],
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    async def get_detail(self, digest_id: str) -> DigestDetail | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,))
            r = await cur.fetchone()
        if not r:
            return None
        return self._detail(r)

    @staticmethod
    def _detail(r) -> DigestDetail:
        blk = json.loads(r["blocks_json"] or "{}")
        return DigestDetail(
            id=r["id"],
            digest_type=r["digest_type"],
            period_key=r["period_key"],
            period_start=r["period_start"],
            period_end=r["period_end"],
            item_count=r["item_count"],
            title=r["title"],
            overview=blk.get("overview", ""),
            status=r["status"],
            error_message=r["error_message"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            item_ids=json.loads(r["item_ids_json"] or "[]"),
            blocks=blk,
            markdown_cache=r["markdown_cache"],
        )
