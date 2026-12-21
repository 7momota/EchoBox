from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.read_cache import cached_read
from app.core.db import Database
from app.core.tz import get_local_tz as _get_tz
from app.models.domain import new_id, utc_now_iso

logger = logging.getLogger(__name__)


def estimate_rmb_cost_raw(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimate approximate unrounded RMB cost (¥ per 1M tokens) for personal budget visibility."""
    m = (model or "").lower()
    if "deepseek" in m and "flash" in m:
        in_rate, out_rate = 0.5, 2.0
    elif "deepseek" in m:
        in_rate, out_rate = 2.0, 8.0
    elif "qwen" in m and "vl" in m:
        in_rate, out_rate = 1.5, 4.5
    elif "qwen" in m:
        in_rate, out_rate = 0.8, 2.0
    elif "gemini" in m and "flash" in m:
        in_rate, out_rate = 1.0, 4.0
    elif "gpt-4o-mini" in m:
        in_rate, out_rate = 1.1, 4.4
    else:
        in_rate, out_rate = 1.5, 6.0
    return (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0


def estimate_rmb_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    return round(estimate_rmb_cost_raw(model, prompt_tokens, completion_tokens), 4)


class TokenUsageService:
    """Tracks per-call LLM token usage and computes local-timezone daily/monthly/all-time summaries."""

    def __init__(self, db: Database, tz_name: str = "Asia/Shanghai") -> None:
        self.db = db
        self.tz_name = tz_name

    async def record(
        self,
        operation: str,
        slot: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        item_id: str | None = None,
    ) -> None:
        try:
            async with self.db.connect() as conn:
                await conn.execute(
                    """
                    INSERT INTO token_usage (
                        id, operation, slot, model, prompt_tokens, completion_tokens,
                        total_tokens, item_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id(),
                        operation,
                        slot,
                        model or "unknown",
                        max(0, int(prompt_tokens or 0)),
                        max(0, int(completion_tokens or 0)),
                        max(0, int(total_tokens or (prompt_tokens + completion_tokens))),
                        item_id,
                        utc_now_iso(),
                    ),
                )
                await conn.commit()
        except Exception as exc:
            logger.debug("Token usage recording skipped: %s", exc)

    @staticmethod
    def _blank() -> dict[str, Any]:
        return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "est_rmb": 0.0}

    @classmethod
    def _aggregate_rows(cls, rows: list[Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        total = cls._blank()
        by_op: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        for r in rows:
            calls = int(r["calls"] or 0)
            p = int(r["prompt_tokens"] or 0)
            c = int(r["completion_tokens"] or 0)
            t = int(r["total_tokens"] or (p + c))
            m = str(r["model"] or "unknown")
            op = str(r["operation"] or "other")
            rmb = estimate_rmb_cost_raw(m, p, c)

            total["calls"] += calls
            total["prompt_tokens"] += p
            total["completion_tokens"] += c
            total["total_tokens"] += t
            total["est_rmb"] += rmb

            op_b = by_op.setdefault(op, cls._blank())
            op_b["calls"] += calls
            op_b["prompt_tokens"] += p
            op_b["completion_tokens"] += c
            op_b["total_tokens"] += t
            op_b["est_rmb"] += rmb

            m_b = by_model.setdefault(m, cls._blank())
            m_b["calls"] += calls
            m_b["prompt_tokens"] += p
            m_b["completion_tokens"] += c
            m_b["total_tokens"] += t
            m_b["est_rmb"] += rmb

        total["est_rmb"] = round(total["est_rmb"], 4)
        for d in (*by_op.values(), *by_model.values()):
            d["est_rmb"] = round(d["est_rmb"], 4)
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

        sql = """
            SELECT operation, model,
                   COUNT(*) AS all_calls,
                   COALESCE(SUM(prompt_tokens), 0) AS all_p,
                   COALESCE(SUM(completion_tokens), 0) AS all_c,
                   COALESCE(SUM(total_tokens), 0) AS all_t,
                   SUM(CASE WHEN created_at >= ? AND created_at < ? THEN 1 ELSE 0 END) AS month_calls,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN prompt_tokens ELSE 0 END), 0) AS month_p,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN completion_tokens ELSE 0 END), 0) AS month_c,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN total_tokens ELSE 0 END), 0) AS month_t,
                   SUM(CASE WHEN created_at >= ? AND created_at < ? THEN 1 ELSE 0 END) AS today_calls,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN prompt_tokens ELSE 0 END), 0) AS today_p,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN completion_tokens ELSE 0 END), 0) AS today_c,
                   COALESCE(SUM(CASE WHEN created_at >= ? AND created_at < ? THEN total_tokens ELSE 0 END), 0) AS today_t
            FROM token_usage
            GROUP BY operation, model
        """
        params = (
            month_s, month_e, month_s, month_e, month_s, month_e, month_s, month_e,
            today_s, today_e, today_s, today_e, today_s, today_e, today_s, today_e,
        )
        async with self.db.connect() as conn:
            cur = await conn.execute(sql, params)
            rows = list(await cur.fetchall())

        all_rows = [
            {
                "operation": r["operation"],
                "model": r["model"],
                "calls": r["all_calls"],
                "prompt_tokens": r["all_p"],
                "completion_tokens": r["all_c"],
                "total_tokens": r["all_t"],
            }
            for r in rows
        ]
        month_rows = [
            {
                "operation": r["operation"],
                "model": r["model"],
                "calls": r["month_calls"],
                "prompt_tokens": r["month_p"],
                "completion_tokens": r["month_c"],
                "total_tokens": r["month_t"],
            }
            for r in rows
            if int(r["month_calls"] or 0) > 0
        ]
        today_rows = [
            {
                "operation": r["operation"],
                "model": r["model"],
                "calls": r["today_calls"],
                "prompt_tokens": r["today_p"],
                "completion_tokens": r["today_c"],
                "total_tokens": r["today_t"],
            }
            for r in rows
            if int(r["today_calls"] or 0) > 0
        ]

        all_time, by_op, by_model = self._aggregate_rows(all_rows)
        month, _, _ = self._aggregate_rows(month_rows)
        today, _, _ = self._aggregate_rows(today_rows)

        return {
            "today": today,
            "month": month,
            "all_time": all_time,
            "by_operation": by_op,
            "by_model": by_model,
        }
