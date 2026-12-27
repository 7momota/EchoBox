from __future__ import annotations

import inspect
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.api.deps import AppContainer, get_container
from app.core.security import require_access_token
from app.models.domain import IngestPayload
from app.models.schemas import IngestRequest, ItemListItem, TodoCreateRequest

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

MCP_SERVER_NAME = "echobox"
MCP_SERVER_TITLE = "EchoBox Personal Intelligence OS"
MCP_SERVER_VERSION = "4.0.0"
MCP_SESSION_ID = "echobox-stateless"
MCP_INSTRUCTIONS = (
    "EchoBox 是用户的个人多模态 AI 情报箱与决策库，内置 V3.1 鉴真评级与知识图谱。"
    "检索资料优先使用 echobox_search，深度跨源分析用 echobox_ask_kb。"
)

_MAX_MCP_BODY_BYTES = 2 * 1024 * 1024  # 2 MB safety ceiling
_DEFAULT_ITEM_CONTENT_MAX_CHARS = 4000
_MAX_ITEM_CONTENT_MAX_CHARS = 20000

_VALID_SOURCE_TYPES = (
    "text",
    "image",
    "voice",
    "heybox",
    "bilibili",
    "douyin",
    "xiaohongshu",
    "zhihu",
    "youtube",
    "x",
    "github",
    "document",
    "web",
)
_VALID_QUALITY_SCOPES = ("trusted", "all", "quarantine", "high", "normal", "low", "caution")

router = APIRouter(
    tags=["9. Agent MCP 协议接口 (Model Context Protocol)"],
    dependencies=[Depends(require_access_token)],
)

# ==============================================================================
# MCP Tool & Resource Definitions
# ==============================================================================

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "echobox_search",
        "description": (
            "在 EchoBox 个人情报库中检索收藏条目。支持加权 BM25 FTS5 全文搜索（fts，极速零 Token）"
            "或 AI 语义泛化搜索（semantic，支持大白话与同义词联想），默认仅返回 V3.1 可信条目。"
            " / Search saved items in EchoBox via weighted BM25 FTS5 or AI semantic search "
            "(defaults to V3.1 trusted items)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "搜索关键词或自然语言查询意图 (Keywords or natural language query)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["fts", "semantic"],
                    "default": "fts",
                    "description": "检索模式：fts=加权 BM25 全文检索（默认）；semantic=AI 语义搜索",
                },
                "source_type": {
                    "type": "string",
                    "enum": list(_VALID_SOURCE_TYPES),
                    "description": "可选：按内容来源平台筛选 (Optional source platform filter)",
                },
                "quality_scope": {
                    "type": "string",
                    "enum": list(_VALID_QUALITY_SCOPES),
                    "default": "trusted",
                    "description": (
                        "可选：V3.1 鉴真质量范围，默认 trusted（仅可信条目，排除软广/高风险隔离项）"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 10,
                    "description": "返回结果数量上限（1~30，默认 10）",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_get_item",
        "description": (
            "获取单条 EchoBox 收藏的完整结构化摘要、V3.1 鉴真审计（评级结论、风险红旗、批判反方视角）、"
            "关联待办与截断后的原文抓取正文。"
            " / Fetch full structured summary, V3.1 quality audit (verdict, red flags, counterpoints), "
            "linked todos, and truncated parsed content for an item_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "情报条目唯一 ID (Item ULID from search or recent resource)",
                },
                "max_content_chars": {
                    "type": "integer",
                    "minimum": 500,
                    "maximum": _MAX_ITEM_CONTENT_MAX_CHARS,
                    "default": _DEFAULT_ITEM_CONTENT_MAX_CHARS,
                    "description": "可选：正文截断最大字符数（500~20000，默认 4000）",
                },
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_ingest",
        "description": (
            "向 EchoBox 投递一条网页/视频/帖子链接或文本研究笔记，自动去重并进入后台 AI 解析、"
            "结构化总结、V3.1 鉴真与知识图谱入库流水线。"
            " / Save a URL or text research note into EchoBox's background AI ingestion pipeline."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_url": {
                    "type": "string",
                    "description": "可选：待抓取解析的 http:// 或 https:// 链接 (URL to ingest)",
                },
                "raw_text": {
                    "type": "string",
                    "description": "可选：文本研究笔记、摘录或正文内容 (Raw text note to save)",
                },
                "user_note": {
                    "type": "string",
                    "description": "可选：个人批注或收藏理由 (Optional personal annotation)",
                },
                "collection_id": {
                    "type": "string",
                    "description": "可选：直接归入的专题合集 ID (Optional target collection ID)",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_list_todos",
        "description": (
            "列出 EchoBox 中的用户待办行动项（含 AI 自动提取与手动创建，并附带来源情报溯源信息）。"
            " / List user action items from EchoBox (AI-extracted and manual todos with source metadata)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "completed": {
                    "type": "string",
                    "enum": ["false", "true", "all"],
                    "default": "false",
                    "description": "筛选完成状态：false=未完成（默认）、true=已完成、all=全部",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_create_todo",
        "description": (
            "在 EchoBox 待办清单中新建一条行动项，可选指定自然语言截止提示、优先级及关联情报条目。"
            " / Create a new action item in EchoBox todos, optionally linked to a source item."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 300,
                    "description": "待办事项标题内容 (Action item title)",
                },
                "due_hint": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "可选：自然语言截止提示，如「周五前」「本周末」 (Optional due hint)",
                },
                "priority": {
                    "type": "string",
                    "enum": ["low", "normal", "high"],
                    "default": "normal",
                    "description": "可选：优先级 low / normal / high，默认 normal",
                },
                "item_id": {
                    "type": "string",
                    "description": "可选：关联的来源情报条目 ID (Optional linked source item ID)",
                },
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_graph_neighbors",
        "description": (
            "沿 EchoBox V4.0 知识图谱探索指定实体、标签或概念的相邻节点、共现概念及关联情报卡片。"
            " / Traverse EchoBox's Knowledge Graph around an entity, tag, or concept."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要探索的实体、标签或概念名称 (Entity, tag, or concept query)",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "返回的关联邻居上限（1~50，默认 10）",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "echobox_ask_kb",
        "description": (
            "向 EchoBox 全局个人知识库发起跨多条收藏的 RAG 深度分析与联合问答，返回带溯源引用的综合回答。"
            " / Ask EchoBox's cross-item RAG knowledge base for grounded multi-source synthesis and citations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "跨条目深度分析或综合问答问题 (Question for cross-item RAG)",
                },
                "collection_id": {
                    "type": "string",
                    "description": "可选：限定仅在某个专题合集 ID 内检索作答 (Optional collection scope)",
                },
                "source_type": {
                    "type": "string",
                    "enum": list(_VALID_SOURCE_TYPES),
                    "description": "可选：限定仅检索特定来源平台 (Optional source platform scope)",
                },
                "include_quarantined": {
                    "type": "boolean",
                    "default": False,
                    "description": "可选：是否纳入 V3.1 隔离库（低质/存疑内容），默认 false",
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
]

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "echobox://telemetry",
        "name": "EchoBox 情报库信号遥测与平台信噪比排行",
        "description": "EchoBox 情报库信号遥测、平均信号分、信噪比与各平台干货排行榜 (Signal telemetry & platform SNR leaderboard)",
        "mimeType": "application/json",
    },
    {
        "uri": "echobox://recent",
        "name": "最近 15 条可信高价值收藏摘要",
        "description": "最近 15 条通过 V3.1 鉴真过滤的活跃可信情报摘要列表 (Latest 15 trusted active items)",
        "mimeType": "application/json",
    },
    {
        "uri": "echobox://dossiers",
        "name": "已生成的跨源决策研报列表",
        "description": "已生成的跨源决策研报（Decision Dossiers）概览、置信度与冲突数列表",
        "mimeType": "application/json",
    },
]


# ==============================================================================
# JSON-RPC 2.0 & Serialization Helpers
# ==============================================================================


def _to_serializable(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, list):
        return [_to_serializable(x) for x in obj]
    if isinstance(obj, tuple):
        return [_to_serializable(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _to_serializable(v) for k, v in obj.items()}
    return obj


def _dumps_json(payload: Any) -> str:
    return json.dumps(_to_serializable(payload), ensure_ascii=False, indent=2, default=str)


def _jsonrpc_result(
    req_id: Any,
    result: Any,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"jsonrpc": "2.0", "id": req_id, "result": result},
        headers=headers,
    )


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
    http_status: int = status.HTTP_200_OK,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return JSONResponse(
        status_code=http_status,
        content={"jsonrpc": "2.0", "id": req_id, "error": err},
        headers=headers,
    )


def _tool_ok(payload: Any) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": _dumps_json(payload)}],
        "isError": False,
    }


def _tool_err(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": f"Error: {message}"}],
        "isError": True,
    }


def _parse_int_arg(raw: Any, *, name: str, default: int, min_val: int, max_val: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{name} 必须是整数")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    return max(min_val, min(max_val, val))


def _parse_bool_arg(raw: Any, *, name: str, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise ValueError(f"{name} 必须是布尔值 (true/false)")


def _compact_item(item: ItemListItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "title": item.parsed_title or "未命名情报",
        "source_type": item.source_type,
        "status": item.status,
        "category": item.category,
        "tags": item.tags,
        "summary_tldr": item.summary_tldr,
        "user_note": item.user_note,
        "raw_url": item.raw_url,
        "quality_level": item.quality_level,
        "signal_score": item.signal_score,
        "verdict_reason": item.verdict_reason,
        "red_flags": item.red_flags,
        "is_starred": item.is_starred,
        "created_at": item.created_at,
    }


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ==============================================================================
# Defensive Intelligence Service Bridges (Graph / Telemetry / Dossiers)
# ==============================================================================


async def _call_entity_neighbors(intel: Any, query: str, limit: int) -> Any:
    fn = intel.get_entity_neighbors
    sig = inspect.signature(fn)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    if "limit" in params:
        kwargs["limit"] = limit
    for candidate in ("query", "entity", "entity_query", "q", "name"):
        if candidate in params:
            kwargs[candidate] = query
            return await fn(**kwargs)
    return await fn(query, **kwargs)


async def _fallback_graph_neighbors(container: AppContainer, query: str, limit: int) -> dict[str, Any]:
    """Read-only SQLite fallback if container.intelligence_service is not wired yet."""
    pattern = f"%{_escape_like(query.lower())}%"
    matched_entities: list[dict[str, Any]] = []
    related_items: list[dict[str, Any]] = []
    co_occurring: list[dict[str, Any]] = []

    async with container.db.connect() as conn:
        ent_cur = await conn.execute(
            """
            SELECT entity_key, MAX(entity_name) AS entity_name, MAX(entity_type) AS entity_type,
                   COUNT(DISTINCT item_id) AS mention_count, ROUND(SUM(weight), 2) AS total_weight
            FROM item_entities
            WHERE LOWER(entity_key) LIKE ? ESCAPE '\\' OR LOWER(entity_name) LIKE ? ESCAPE '\\'
            GROUP BY entity_key
            ORDER BY mention_count DESC, total_weight DESC
            LIMIT ?
            """,
            (pattern, pattern, limit),
        )
        ent_rows = list(await ent_cur.fetchall())
        matched_keys = [r["entity_key"] for r in ent_rows]
        matched_entities = [
            {
                "entity_key": r["entity_key"],
                "entity_name": r["entity_name"],
                "entity_type": r["entity_type"],
                "mention_count": int(r["mention_count"] or 0),
                "total_weight": float(r["total_weight"] or 0.0),
            }
            for r in ent_rows
        ]

        if matched_keys:
            ph = ",".join("?" for _ in matched_keys)
            item_cur = await conn.execute(
                f"""
                SELECT DISTINCT i.id, i.parsed_title, i.source_type, i.category,
                       i.summary_tldr, i.quality_level, i.signal_score, i.created_at
                FROM items i
                INNER JOIN item_entities ie ON ie.item_id = i.id
                WHERE i.is_archived = 0 AND ie.entity_key IN ({ph})
                ORDER BY COALESCE(i.signal_score, 3) DESC, i.created_at DESC
                LIMIT ?
                """,
                [*matched_keys, limit],
            )
            item_rows = list(await item_cur.fetchall())
            item_ids = [r["id"] for r in item_rows]
            related_items = [
                {
                    "id": r["id"],
                    "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"],
                    "category": r["category"] or "未分类",
                    "summary_tldr": r["summary_tldr"],
                    "quality_level": r["quality_level"],
                    "signal_score": r["signal_score"],
                    "created_at": r["created_at"],
                }
                for r in item_rows
            ]

            if item_ids:
                iph = ",".join("?" for _ in item_ids)
                co_cur = await conn.execute(
                    f"""
                    SELECT entity_key, MAX(entity_name) AS entity_name, MAX(entity_type) AS entity_type,
                           COUNT(DISTINCT item_id) AS shared_items
                    FROM item_entities
                    WHERE item_id IN ({iph}) AND entity_key NOT IN ({ph})
                    GROUP BY entity_key
                    ORDER BY shared_items DESC, entity_key ASC
                    LIMIT ?
                    """,
                    [*item_ids, *matched_keys, limit],
                )
                co_occurring = [
                    {
                        "entity_key": r["entity_key"],
                        "entity_name": r["entity_name"],
                        "entity_type": r["entity_type"],
                        "shared_items": int(r["shared_items"] or 0),
                    }
                    for r in await co_cur.fetchall()
                ]

    # If entity index hasn't been populated yet, gracefully surface matching items via FTS
    if not matched_entities and not related_items:
        fts = await container.item_service.list_items(
            page=1,
            page_size=limit,
            is_archived=False,
            quality_scope="trusted",
            q=query,
        )
        related_items = [_compact_item(it) for it in fts.items]

    return {
        "query": query,
        "matched_entities": matched_entities,
        "co_occurring_entities": co_occurring,
        "related_items": related_items,
        "source": "sqlite_fallback",
    }


async def _read_telemetry_resource(container: AppContainer) -> Any:
    intel = getattr(container, "intelligence_service", None)
    if intel is not None:
        for method_name in ("get_telemetry_analytics", "get_telemetry", "telemetry_analytics"):
            fn = getattr(intel, method_name, None)
            if callable(fn):
                return _to_serializable(await fn())

    # Fallback direct SQLite telemetry computation matching TelemetryAnalyticsResponse
    async with container.db.connect() as conn:
        totals_cur = await conn.execute(
            """
            SELECT
                COUNT(*) AS total_all,
                SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END) AS total_active,
                SUM(CASE WHEN is_archived = 0 AND quality_level IS NOT NULL THEN 1 ELSE 0 END) AS audited,
                SUM(CASE WHEN is_archived = 0 AND quality_level = 'high' THEN 1 ELSE 0 END) AS high_cnt,
                SUM(CASE WHEN is_archived = 0 AND quality_level IN ('low', 'caution') THEN 1 ELSE 0 END) AS quar_cnt,
                AVG(CASE WHEN is_archived = 0 AND signal_score IS NOT NULL THEN signal_score END) AS avg_sig
            FROM items
            """
        )
        trow = await totals_cur.fetchone()

        plat_cur = await conn.execute(
            """
            SELECT
                source_type,
                COUNT(*) AS total_items,
                SUM(CASE WHEN quality_level IS NOT NULL THEN 1 ELSE 0 END) AS audited_items,
                SUM(CASE WHEN quality_level = 'high' THEN 1 ELSE 0 END) AS high_count,
                SUM(CASE WHEN quality_level = 'normal' THEN 1 ELSE 0 END) AS normal_count,
                SUM(CASE WHEN quality_level = 'low' THEN 1 ELSE 0 END) AS low_count,
                SUM(CASE WHEN quality_level = 'caution' THEN 1 ELSE 0 END) AS caution_count,
                AVG(CASE WHEN signal_score IS NOT NULL THEN signal_score END) AS avg_signal_score
            FROM items
            WHERE is_archived = 0
            GROUP BY source_type
            ORDER BY COALESCE(AVG(signal_score), 0) DESC, total_items DESC
            """
        )
        plat_rows = await plat_cur.fetchall()

        cat_cur = await conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(category), ''), '未分类') AS name, COUNT(*) AS cnt
            FROM items
            WHERE is_archived = 0
            GROUP BY name
            ORDER BY cnt DESC, name ASC
            LIMIT 12
            """
        )
        top_categories = [{"name": r["name"], "count": int(r["cnt"])} for r in await cat_cur.fetchall()]

        ent_cnt = int((await (await conn.execute("SELECT COUNT(DISTINCT entity_key) AS c FROM item_entities")).fetchone())["c"])
        dos_cnt = int((await (await conn.execute("SELECT COUNT(*) AS c FROM dossiers")).fetchone())["c"])
        rad_cnt = int((await (await conn.execute("SELECT COUNT(*) AS c FROM radar_feeds")).fetchone())["c"])
        rul_cnt = int((await (await conn.execute("SELECT COUNT(*) AS c FROM auto_rules WHERE is_enabled = 1")).fetchone())["c"])

    total_all = int(trow["total_all"] or 0)
    total_active = int(trow["total_active"] or 0)
    audited = int(trow["audited"] or 0)
    high_cnt = int(trow["high_cnt"] or 0)
    quar_cnt = int(trow["quar_cnt"] or 0)
    avg_sig = round(float(trow["avg_sig"] or 0.0), 2)
    snr = round((audited - quar_cnt) / audited, 3) if audited > 0 else 1.0

    leaderboard = []
    for r in plat_rows:
        aud = int(r["audited_items"] or 0)
        hc = int(r["high_count"] or 0)
        lc = int(r["low_count"] or 0)
        cc = int(r["caution_count"] or 0)
        leaderboard.append(
            {
                "source_type": r["source_type"],
                "total_items": int(r["total_items"] or 0),
                "audited_items": aud,
                "high_count": hc,
                "normal_count": int(r["normal_count"] or 0),
                "low_count": lc,
                "caution_count": cc,
                "avg_signal_score": round(float(r["avg_signal_score"] or 0.0), 2),
                "high_ratio": round(hc / aud, 3) if aud > 0 else 0.0,
                "quarantine_ratio": round((lc + cc) / aud, 3) if aud > 0 else 0.0,
            }
        )

    return {
        "total_active_items": total_active,
        "total_all_items": total_all,
        "audited_items": audited,
        "avg_signal_score": avg_sig,
        "signal_to_noise_ratio": snr,
        "high_signal_count": high_cnt,
        "quarantine_count": quar_cnt,
        "entity_count": ent_cnt,
        "dossier_count": dos_cnt,
        "radar_feed_count": rad_cnt,
        "active_rule_count": rul_cnt,
        "platform_leaderboard": leaderboard,
        "top_categories": top_categories,
    }


async def _read_recent_resource(container: AppContainer) -> dict[str, Any]:
    res = await container.item_service.list_items(
        page=1,
        page_size=15,
        is_archived=False,
        quality_scope="trusted",
    )
    return {
        "resource": "echobox://recent",
        "quality_scope": "trusted",
        "total_trusted_active": res.total,
        "returned": len(res.items),
        "items": [_compact_item(it) for it in res.items],
    }


async def _read_dossiers_resource(container: AppContainer) -> dict[str, Any]:
    intel = getattr(container, "intelligence_service", None)
    if intel is not None:
        for method_name in ("list_dossiers", "get_dossiers"):
            fn = getattr(intel, method_name, None)
            if callable(fn):
                dossiers_raw = _to_serializable(await fn())
                if isinstance(dossiers_raw, list):
                    return {
                        "resource": "echobox://dossiers",
                        "total": len(dossiers_raw),
                        "dossiers": dossiers_raw,
                    }
                return {"resource": "echobox://dossiers", "data": dossiers_raw}

    async with container.db.connect() as conn:
        cur = await conn.execute(
            """
            SELECT id, title, topic, collection_id, item_count, conflict_count,
                   avg_signal_score, dossier_json, created_at, updated_at
            FROM dossiers
            ORDER BY created_at DESC
            LIMIT 30
            """
        )
        rows = await cur.fetchall()

    dossiers: list[dict[str, Any]] = []
    for r in rows:
        exec_summary = ""
        confidence_score = 75
        try:
            parsed = json.loads(r["dossier_json"] or "{}")
            if isinstance(parsed, dict):
                exec_summary = str(parsed.get("executive_summary") or "")
                if parsed.get("confidence_score") is not None:
                    confidence_score = int(parsed["confidence_score"])
        except Exception:
            pass
        dossiers.append(
            {
                "id": r["id"],
                "title": r["title"],
                "topic": r["topic"],
                "collection_id": r["collection_id"],
                "item_count": int(r["item_count"] or 0),
                "conflict_count": int(r["conflict_count"] or 0),
                "avg_signal_score": r["avg_signal_score"],
                "confidence_score": confidence_score,
                "executive_summary": exec_summary,
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    return {
        "resource": "echobox://dossiers",
        "total": len(dossiers),
        "dossiers": dossiers,
    }


# ==============================================================================
# MCP Tool Execution Handlers
# ==============================================================================


async def _exec_echobox_search(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")

    mode = str(args.get("mode") or "fts").strip().lower()
    if mode not in ("fts", "semantic"):
        raise ValueError("mode 仅支持 'fts' 或 'semantic'")

    source_type_raw = args.get("source_type")
    source_type = str(source_type_raw).strip().lower() if source_type_raw is not None else None
    if source_type in ("", "all"):
        source_type = None
    elif source_type is not None and source_type not in _VALID_SOURCE_TYPES:
        raise ValueError(f"不支持的 source_type: {source_type}")

    quality_scope = str(args.get("quality_scope") or "trusted").strip().lower()
    if quality_scope not in _VALID_QUALITY_SCOPES:
        raise ValueError(f"不支持的 quality_scope: {quality_scope}")

    limit = _parse_int_arg(args.get("limit"), name="limit", default=10, min_val=1, max_val=30)

    if mode == "semantic":
        sem = await container.item_service.semantic_search(
            q=query,
            source_type=source_type,
            is_archived=False,
            quality_scope=quality_scope,
            limit=limit,
        )
        return {
            "mode": "semantic",
            "query": sem.query,
            "quality_scope": quality_scope,
            "used_ai": sem.used_ai,
            "expanded_terms": sem.expanded_terms,
            "fallback_note": sem.fallback_note,
            "total": len(sem.hits),
            "items": [
                {
                    **_compact_item(hit.item),
                    "relevance_score": hit.score,
                    "match_reason": hit.reason,
                }
                for hit in sem.hits
            ],
        }

    res = await container.item_service.list_items(
        page=1,
        page_size=limit,
        source_type=source_type,
        is_archived=False,
        quality_scope=quality_scope,
        q=query,
    )
    return {
        "mode": "fts",
        "query": query,
        "quality_scope": quality_scope,
        "total": res.total,
        "returned": len(res.items),
        "items": [_compact_item(it) for it in res.items],
    }


async def _exec_echobox_get_item(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    item_id = str(args.get("item_id") or "").strip()
    if not item_id:
        raise ValueError("item_id 不能为空")

    max_chars = _parse_int_arg(
        args.get("max_content_chars"),
        name="max_content_chars",
        default=_DEFAULT_ITEM_CONTENT_MAX_CHARS,
        min_val=500,
        max_val=_MAX_ITEM_CONTENT_MAX_CHARS,
    )

    detail = await container.item_service.get_detail(item_id)
    if detail is None:
        raise ValueError(f"未找到情报条目: {item_id}")

    raw_body = (detail.parsed_content or detail.raw_text or "").strip()
    is_truncated = len(raw_body) > max_chars
    body_excerpt = (raw_body[:max_chars] + "\n... [正文已截断]") if is_truncated else raw_body

    quality_audit_payload: dict[str, Any] | None = None
    if detail.quality_audit is not None:
        qa = detail.quality_audit
        quality_audit_payload = {
            "quality_level": detail.quality_level or qa.quality_level,
            "signal_score": detail.signal_score if detail.signal_score is not None else qa.signal_score,
            "verdict_reason": qa.verdict_reason,
            "red_flags": qa.red_flags,
            "fact_check": qa.fact_check,
            "critical_counterpoints": qa.critical_counterpoints,
            "safety_warning": qa.safety_warning,
            "ad_promo_likelihood": qa.ad_promo_likelihood,
            "quality_override": detail.quality_override,
        }
    elif detail.quality_level is not None or detail.signal_score is not None:
        quality_audit_payload = {
            "quality_level": detail.quality_level,
            "signal_score": detail.signal_score,
            "verdict_reason": detail.verdict_reason,
            "red_flags": detail.red_flags,
            "quality_override": detail.quality_override,
        }

    return {
        "id": detail.id,
        "title": detail.parsed_title or "未命名情报",
        "source_type": detail.source_type,
        "connector": detail.connector,
        "status": detail.status,
        "raw_url": detail.raw_url,
        "canonical_url": detail.canonical_url,
        "category": detail.category,
        "tags": detail.tags,
        "user_note": detail.user_note,
        "is_read": detail.is_read,
        "is_starred": detail.is_starred,
        "is_archived": detail.is_archived,
        "collection_ids": detail.collection_ids,
        "summary_tldr": detail.summary_tldr,
        "summary_blocks": detail.summary_blocks,
        "quality_audit": quality_audit_payload,
        "todos": [
            {
                "id": t.id,
                "title": t.title,
                "due_hint": t.due_hint,
                "due_date": t.due_date,
                "priority": t.priority,
                "is_completed": t.is_completed,
            }
            for t in detail.todos
        ],
        "related_items": [
            {
                "id": r.id,
                "title": r.parsed_title or "未命名情报",
                "source_type": r.source_type,
                "quality_level": r.quality_level,
                "signal_score": r.signal_score,
            }
            for r in detail.related_items
        ],
        "parsed_content": body_excerpt,
        "parsed_content_truncated": is_truncated,
        "parsed_content_total_chars": len(raw_body),
        "created_at": detail.created_at,
        "updated_at": detail.updated_at,
    }


async def _exec_echobox_ingest(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    raw_url = args.get("raw_url")
    raw_text = args.get("raw_text")
    user_note = args.get("user_note")
    collection_id = args.get("collection_id")

    req = IngestRequest(
        connector="mcp_agent",
        raw_url=str(raw_url) if raw_url is not None else None,
        raw_text=str(raw_text) if raw_text is not None else None,
        user_note=str(user_note) if user_note is not None else None,
        collection_id=str(collection_id).strip() or None if collection_id is not None else None,
        append_note_on_duplicate=bool(user_note and str(user_note).strip()),
    )

    clean_url = (req.raw_url or "").strip() or None
    clean_text = (req.raw_text or "").strip() or None
    clean_note = (req.user_note or "").strip() or None
    if not (clean_url or clean_text or clean_note):
        raise ValueError("请至少提供 raw_url 或 raw_text 中的一项")

    payload = IngestPayload(
        connector="mcp_agent",
        raw_url=clean_url,
        raw_text=clean_text,
        user_note=clean_note,
        collection_id=req.collection_id,
        append_note_on_duplicate=req.append_note_on_duplicate,
    )
    resp = await container.item_service.ingest(payload)
    out = resp.model_dump()
    out["message"] = (
        "链接已存在（自动去重命中）"
        if resp.deduplicated
        else "已成功提交至 EchoBox 后台 AI 解析与 V3.1 鉴真队列"
    )
    return out


async def _exec_echobox_list_todos(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    raw_completed = args.get("completed")
    if raw_completed is None:
        completed = "false"
    elif isinstance(raw_completed, bool):
        completed = "true" if raw_completed else "false"
    else:
        completed = str(raw_completed).strip().lower()

    if completed not in ("false", "true", "all"):
        raise ValueError("completed 仅支持 'false'、'true' 或 'all'")

    todos = await container.todo_service.list_todos(completed=completed)
    return {
        "completed_filter": completed,
        "total": len(todos),
        "todos": [t.model_dump() for t in todos],
    }


async def _exec_echobox_create_todo(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    title = args.get("title")
    if title is None or not str(title).strip():
        raise ValueError("title 不能为空")

    due_hint = args.get("due_hint")
    priority = str(args.get("priority") or "normal").strip().lower()
    item_id = args.get("item_id")

    req = TodoCreateRequest(
        title=str(title),
        due_hint=str(due_hint) if due_hint is not None else None,
        priority=priority,  # type: ignore[arg-type]
        item_id=str(item_id).strip() or None if item_id is not None else None,
    )
    todo = await container.todo_service.create_todo(req)
    return todo.model_dump()


async def _exec_echobox_graph_neighbors(container: AppContainer, args: dict[str, Any]) -> Any:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")

    limit = _parse_int_arg(args.get("limit"), name="limit", default=10, min_val=1, max_val=50)

    intel = getattr(container, "intelligence_service", None)
    if intel is not None and callable(getattr(intel, "get_entity_neighbors", None)):
        res = await _call_entity_neighbors(intel, query=query, limit=limit)
        return _to_serializable(res)

    return await _fallback_graph_neighbors(container, query=query, limit=limit)


async def _exec_echobox_ask_kb(container: AppContainer, args: dict[str, Any]) -> dict[str, Any]:
    question = str(args.get("question") or "").strip()
    if not question:
        raise ValueError("question 不能为空")
    if len(question) > 4000:
        raise ValueError("question 长度不能超过 4000 字符")

    col_raw = args.get("collection_id")
    collection_id = str(col_raw).strip() or None if col_raw is not None else None

    src_raw = args.get("source_type")
    source_type = str(src_raw).strip().lower() if src_raw is not None else None
    if source_type in ("", "all"):
        source_type = None
    elif source_type is not None and source_type not in _VALID_SOURCE_TYPES:
        raise ValueError(f"不支持的 source_type: {source_type}")

    include_quarantined = _parse_bool_arg(
        args.get("include_quarantined"),
        name="include_quarantined",
        default=False,
    )

    res = await container.item_service.chat_with_kb(
        message=question,
        collection_id=collection_id,
        source_type=source_type,
        include_quarantined=include_quarantined,
    )
    return {
        "question": question,
        "answer": res.assistant_message.content,
        "cited_items": [c.model_dump() for c in res.assistant_message.cited_items],
        "message_id": res.assistant_message.id,
        "created_at": res.assistant_message.created_at,
    }


_TOOL_DISPATCH: dict[str, Any] = {
    "echobox_search": _exec_echobox_search,
    "echobox_get_item": _exec_echobox_get_item,
    "echobox_ingest": _exec_echobox_ingest,
    "echobox_list_todos": _exec_echobox_list_todos,
    "echobox_create_todo": _exec_echobox_create_todo,
    "echobox_graph_neighbors": _exec_echobox_graph_neighbors,
    "echobox_ask_kb": _exec_echobox_ask_kb,
}


# ==============================================================================
# MCP Streamable HTTP Endpoints (/mcp)
# ==============================================================================


@router.post(
    "/mcp",
    summary="MCP Streamable HTTP (JSON-RPC 2.0) 协议主入口",
    description="兼容 MCP 2025-03-26 / 2024-11-05 协议标准，供 Claude Desktop、Cursor、Antigravity 等外部 Agent 直连。",
)
async def mcp_rpc_endpoint(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> Response:
    # Read bounded request body
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > _MAX_MCP_BODY_BYTES:
            return _jsonrpc_error(
                None,
                -32600,
                "Invalid Request: payload exceeds 2 MB limit",
                http_status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        buf.extend(chunk)

    try:
        payload = json.loads(buf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _jsonrpc_error(
            None,
            -32700,
            f"Parse error: {exc}",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    if not isinstance(payload, dict):
        return _jsonrpc_error(
            None,
            -32600,
            "Invalid Request: expected a single JSON-RPC 2.0 request object",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    req_id = payload.get("id")
    has_id = "id" in payload
    jsonrpc = payload.get("jsonrpc")
    method = payload.get("method")

    if jsonrpc != "2.0" or not isinstance(method, str) or not method.strip():
        return _jsonrpc_error(
            req_id if has_id else None,
            -32600,
            "Invalid Request: 'jsonrpc' must be '2.0' and 'method' must be a non-empty string",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    # JSON-RPC 2.0 Notification (no "id" field, e.g. notifications/initialized) -> 202 Accepted
    if not has_id:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    raw_params = payload.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return _jsonrpc_error(req_id, -32602, "Invalid params: 'params' must be a JSON object")

    session_headers = {"Mcp-Session-Id": MCP_SESSION_ID}

    # --- initialize ---
    if method == "initialize":
        requested_ver = params.get("protocolVersion")
        negotiated = (
            requested_ver
            if isinstance(requested_ver, str) and requested_ver in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                },
                "serverInfo": {
                    "name": MCP_SERVER_NAME,
                    "title": MCP_SERVER_TITLE,
                    "version": MCP_SERVER_VERSION,
                },
                "instructions": MCP_INSTRUCTIONS,
            },
            headers=session_headers,
        )

    # --- ping ---
    if method == "ping":
        return _jsonrpc_result(req_id, {}, headers=session_headers)

    # --- tools/list ---
    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": MCP_TOOLS}, headers=session_headers)

    # --- tools/call ---
    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'name' must be a non-empty string")
        tool_name = tool_name.strip()

        raw_args = params.get("arguments")
        if raw_args is None:
            tool_args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            tool_args = raw_args
        else:
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be a JSON object")

        handler = _TOOL_DISPATCH.get(tool_name)
        if handler is None:
            return _jsonrpc_result(req_id, _tool_err(f"Unknown tool: {tool_name}"), headers=session_headers)

        try:
            tool_output = await handler(container, tool_args)
            return _jsonrpc_result(req_id, _tool_ok(tool_output), headers=session_headers)
        except ValidationError as exc:
            err_detail = "; ".join(e.get("msg", str(e)) for e in exc.errors()) or str(exc)
            return _jsonrpc_result(req_id, _tool_err(err_detail), headers=session_headers)
        except ValueError as exc:
            return _jsonrpc_result(req_id, _tool_err(str(exc)), headers=session_headers)
        except Exception as exc:
            logger.warning("MCP tool '%s' failed: %s", tool_name, type(exc).__name__)
            error = _tool_err(f"Tool execution failed ({type(exc).__name__})")
            return _jsonrpc_result(req_id, error, headers=session_headers)

    # --- resources/list ---
    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": MCP_RESOURCES}, headers=session_headers)

    # --- resources/read ---
    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'uri' must be a non-empty string")
        uri = uri.strip()

        try:
            if uri == "echobox://telemetry":
                data = await _read_telemetry_resource(container)
            elif uri == "echobox://recent":
                data = await _read_recent_resource(container)
            elif uri == "echobox://dossiers":
                data = await _read_dossiers_resource(container)
            else:
                return _jsonrpc_error(
                    req_id,
                    -32002,
                    f"Resource not found: {uri}",
                    data={"uri": uri},
                    headers=session_headers,
                )
        except Exception as exc:
            logger.warning("MCP resource read '%s' failed: %s", uri, type(exc).__name__)
            return _jsonrpc_error(
                req_id,
                -32603,
                f"Internal error while reading resource '{uri}' ({type(exc).__name__})",
                headers=session_headers,
            )

        return _jsonrpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": _dumps_json(data),
                    }
                ]
            },
            headers=session_headers,
        )

    # --- Unknown method ---
    return _jsonrpc_error(
        req_id,
        -32601,
        f"Method not found: {method}",
        headers=session_headers,
    )


@router.get(
    "/mcp",
    summary="MCP 服务端发现与健康自检元数据",
    description="返回 EchoBox MCP Streamable HTTP 端点的版本、传输模式及已注册工具/资源数量。",
)
async def mcp_discovery() -> dict[str, Any]:
    return {
        "server": MCP_SERVER_NAME,
        "title": MCP_SERVER_TITLE,
        "version": MCP_SERVER_VERSION,
        "transport": "streamable-http",
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "tools_count": len(MCP_TOOLS),
        "resources_count": len(MCP_RESOURCES),
        "tools": [t["name"] for t in MCP_TOOLS],
        "resources": [r["uri"] for r in MCP_RESOURCES],
    }


@router.delete(
    "/mcp",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="终止 MCP 会话（Streamable HTTP 协议兼容）",
)
async def mcp_terminate_session() -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT)
