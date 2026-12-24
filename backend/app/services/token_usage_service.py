from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.tz import get_local_tz as _get_tz
from app.models.domain import new_id, utc_now_iso

logger = logging.getLogger(__name__)


OPERATION_LABELS = {
    "summarize": "内容摘要", "perspective": "多视角摘要", "ai_action": "一键加工",
    "quality_audit": "独立鉴真", "digest": "日报与周报", "dossier": "决策研报",
    "semantic_search": "语义搜索", "item_chat": "单条追问", "kb_chat": "知识库问答",
    "study_coach": "研读教练", "inquiry_challenge": "反方追问",
}

# Budget estimates in RMB per million text tokens: input, cache read, output.
# Representative short-context tiers, with USD rates converted at a fixed 7.2 RMB.
# More specific aliases take precedence over family defaults. Excludes cache storage.
_RATES = (
    ("deepseek", "flash", 0.5, 0.10, 2.0),
    ("deepseek", "r1", 4.0, 1.0, 16.0),
    ("deepseek", "reasoner", 4.0, 1.0, 16.0),
    ("deepseek", "v3.2", 2.0, 0.2, 3.0),
    ("deepseek", "", 2.0, 0.5, 8.0),
    ("qwen", "vl", 1.5, 0.3, 4.5),
    ("qwen", "flash", 0.15, 0.03, 1.5),
    ("qwen", "max", 2.5, 0.5, 10.0),
    ("qwen3", "235b", 2.0, 0.4, 8.0),
    ("qwen2.5", "72b", 4.0, 0.8, 12.0),
    ("qwen", "", 0.8, 0.16, 2.0),
    ("gemini", "flash-lite", 0.72, 0.072, 2.88),
    ("gemini", "2.0-flash", 0.72, 0.18, 2.88),
    ("gemini", "flash", 2.16, 0.216, 18.0),
    ("gemini", "pro", 9.0, 0.9, 72.0),
    ("claude", "haiku", 7.2, 0.72, 36.0),
    ("claude", "opus", 36.0, 3.6, 180.0),
    ("claude", "", 21.6, 2.16, 108.0),
    ("gpt-4.1", "nano", 0.72, 0.18, 2.88),
    ("gpt-4.1", "mini", 2.88, 0.72, 11.52),
    ("gpt-4.1", "", 14.4, 3.6, 57.6),
    ("gpt-4o", "mini", 1.08, 0.54, 4.32),
    ("gpt-4o", "", 18.0, 9.0, 72.0),
    ("glm", "air", 0.8, 0.16, 6.0),
    ("glm", "flash", 0.0, 0.0, 0.0),
    ("glm", "", 2.0, 0.4, 8.0),
    ("kimi", "k2.5", 4.0, 0.7, 21.0),
    ("kimi", "", 4.0, 1.0, 16.0),
    ("moonshot", "", 4.0, 1.0, 16.0),
    ("doubao", "flash", 0.15, 0.03, 1.5),
    ("doubao", "2.0-pro", 1.6, 0.64, 8.0),
    ("doubao", "", 0.8, 0.16, 8.0),
)


def estimate_rmb_cost_raw(
    model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0,
) -> float:
    """Cache hits are a subset of input, never a separate token charge."""
    m = (model or "").lower().replace("_", "-")
    for family, variant, in_rate, hit_rate, out_rate in _RATES:
        if family in m and variant in m:
            break
    else:
        in_rate, hit_rate, out_rate = 1.5, 0.75, 6.0
    inputs = max(0, prompt_tokens)
    hits = min(inputs, max(0, cached_tokens))
    total = (inputs - hits) * in_rate + hits * hit_rate + max(0, completion_tokens) * out_rate
    return total / 1_000_000


def estimate_rmb_cost(
    model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0,
) -> float:
    return round(estimate_rmb_cost_raw(model, prompt_tokens, completion_tokens, cached_tokens), 4)


class TokenUsageService:
    """Tracks per-call LLM token usage and computes local-timezone daily/monthly/all-time summaries."""

    def __init__(self, db: Database, tz_name: str = "Asia/Shanghai") -> None:
        self.db = db
        self.tz_name = tz_name

    @staticmethod
    async def _has_cache_column(conn) -> bool:
        rows = await conn.execute_fetchall("PRAGMA table_info(token_usage)")
        return any(r["name"] == "cached_tokens" for r in rows)

    async def record(
        self,
        operation: str,
        slot: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        item_id: str | None = None,
        cached_tokens: int = 0,
    ) -> None:
        try:
            inputs = max(0, int(prompt_tokens or 0))
            outputs = max(0, int(completion_tokens or 0))
            hits = min(inputs, max(0, int(cached_tokens or 0)))
            values = (
                new_id(), operation, slot, model or "unknown", inputs, outputs,
                max(0, int(total_tokens or (inputs + outputs))), item_id, utc_now_iso(),
            )
            async with self.db.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                # Older databases have no cache column. Migrate once on the first reported hit.
                if hits and not await self._has_cache_column(conn):
                    await conn.execute(
                        "ALTER TABLE token_usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0"
                    )
                columns = "id, operation, slot, model, prompt_tokens, completion_tokens"
                columns += ", total_tokens, item_id, created_at"
                if hits:
                    columns += ", cached_tokens"
                    values += (hits,)
                placeholders = ", ".join("?" for _ in values)
                await conn.execute(f"INSERT INTO token_usage ({columns}) VALUES ({placeholders})", values)
                await conn.commit()
        except Exception as exc:
            logger.debug("Token usage recording skipped: %s", type(exc).__name__)

    @staticmethod
    def _blank() -> dict[str, Any]:
        return dict(
            calls=0, prompt_tokens=0, completion_tokens=0, total_tokens=0, cached_tokens=0, est_rmb=0.0,
        )

    @classmethod
    def _aggregate_rows(
        cls, rows: list[Any],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        total = cls._blank()
        by_op: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        for r in rows:
            p, c = int(r["prompt_tokens"] or 0), int(r["completion_tokens"] or 0)
            hits = int(r["cached_tokens"] or 0) if "cached_tokens" in r.keys() else 0
            model = str(r["model"] or "unknown")
            op = str(r["operation"] or "other")
            cost = estimate_rmb_cost_raw(model, p, c, hits)
            op_total = by_op.setdefault(op, cls._blank())
            model_total = by_model.setdefault(model, cls._blank())
            for bucket in (total, op_total, model_total):
                bucket["calls"] += int(r["calls"] or 0)
                bucket["prompt_tokens"] += p
                bucket["completion_tokens"] += c
                bucket["total_tokens"] += int(r["total_tokens"] or (p + c))
                bucket["cached_tokens"] += hits
                bucket["est_rmb"] += cost

        for bucket in (total, *by_op.values(), *by_model.values()):
            bucket["est_rmb"] = round(bucket["est_rmb"], 4)
        return total, by_op, by_model

    @cached_read(1, http_route="get_token_usage", clock=lambda s: datetime.now(_get_tz(s.tz_name)).date())
    async def get_summary(self) -> dict[str, Any]:
        tz = _get_tz(self.tz_name)
        now_local = datetime.now(tz)
        today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + timedelta(days=1)
        month_start = today_start.replace(day=1)
        if month_start.month == 12:
            month_end = month_start.replace(year=month_start.year + 1, month=1)
        else:
            month_end = month_start.replace(month=month_start.month + 1)

        def _iso_utc(dt: datetime) -> str:
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        today_s, today_e = _iso_utc(today_start), _iso_utc(today_end)
        month_s, month_e = _iso_utc(month_start), _iso_utc(month_end)

        async with self.db.connect() as conn:
            hits = "SUM(cached_tokens)" if await self._has_cache_column(conn) else "0"
            sql = f"""
                SELECT operation, model, COUNT(*) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                       SUM(total_tokens) AS total_tokens, {hits} AS cached_tokens,
                       CASE WHEN created_at >= ? AND created_at < ? THEN 2
                            WHEN created_at >= ? AND created_at < ? THEN 1 ELSE 0 END AS period
                FROM token_usage GROUP BY operation, model, period
            """
            rows = list(await conn.execute_fetchall(sql, (today_s, today_e, month_s, month_e)))

        all_time, by_op, by_model = self._aggregate_rows(rows)
        month, _, _ = self._aggregate_rows([row for row in rows if row["period"] >= 1])
        today, _, _ = self._aggregate_rows([row for row in rows if row["period"] == 2])

        return {
            "today": today,
            "month": month,
            "all_time": all_time,
            "by_operation": by_op,
            "operation_labels": OPERATION_LABELS,
            "by_model": by_model,
        }
