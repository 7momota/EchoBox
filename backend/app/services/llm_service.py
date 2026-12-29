from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Any, Literal, cast, get_args
from urllib.parse import urlsplit

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, InternalServerError, RateLimitError

from app.models.domain import ImageAttachment, ParsedContent, SourceType
from app.models.schemas import (
    AiActionKind,
    AuditMode,
    DigestBlocks,
    MarkdownFallbackBlock,
    PromptStudioConfig,
    PromptTuning,
    QualityAuditOutput,
    SummaryLens,
    SummaryOutput,
)
from app.services import prompt_builder
from app.services.ai_context import compress_for_llm, detect_content_kind, extract_focus_keywords
from app.services.settings_service import SettingsService
from app.services.temporal_resolver import (
    is_cancelled_or_completed_todo,
    parse_anchor_datetime,
    validate_and_normalize_todo_date,
)

logger = logging.getLogger(__name__)

_TIME_STR_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


# Reasoning models charge thinking and visible output against the same budget.
_MAX_TOKENS = {
    "summarize": 6144,
    "perspective": 5120,
    "ai_action": 4096,
    "quality_audit": 3072,
    "digest": 6144,
    "dossier": 8192,
    "semantic_search": 2560,
}
_INNER_BLOCK_TYPES = frozenset({
    "key_points", "timeline", "comments_insight", "entities", "note_highlight", "markdown_fallback",
})
_RISK = re.compile(
    r"(?a:\brm\s+-[a-z]*[rf][a-z]*\b|\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b)"
    r"|转账|汇款|银行卡|验证码|密码|私钥|助记词|剂量|服药|用药|停药|处方|诈骗",
    re.I,
)
_URL = re.compile(r"(?:https?://|www\.)", re.I)
# The first alternative protects escaped quotes, URLs, code and commas inside strings.
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_THINK = re.compile(_JSON_STRING + r"|<think\b[^>]*>.*?(?:</think\s*>|\Z)", re.I | re.S)
_JSON_NOISE = re.compile(_JSON_STRING + r"|//[^\r\n]*|,\s*(?=[}\]])")


def _strip_reasoning(raw: str) -> str:
    text = (raw or "").strip().lstrip("\ufeff").strip()
    if "<think" in text.lower():
        text = _THINK.sub(lambda m: m[0] if m[0].startswith('"') else "", text)
    return text.strip().lstrip("\ufeff").strip()


def _chat_answer(reply: str) -> str:
    answer = _strip_reasoning(reply)
    if not answer:
        raise ValueError("模型未返回有效回答，请稍后重试")
    return answer


def _complete_json_object(content: str) -> bool:
    # A closed inner block can end in "}" even when its parent is incomplete.
    try:
        text = _strip_reasoning(content)
        if text.startswith("```") and text.endswith("```"):
            text = text[3:-3].strip()
            if text[:4].lower() == "json":
                text = text[4:].lstrip()
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


def _extract_json_object(
    raw_text: str, *, preferred_keys: tuple[str, ...] | None = None, require_preferred: bool = False,
) -> dict[str, Any]:
    """Recover a single model object, preserving literal text inside JSON strings."""
    text = _strip_reasoning(raw_text)
    if not text:
        raise ValueError("Empty LLM response")
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
    decoder = json.JSONDecoder()
    # Remove comments first: they may separate a trailing comma from its closing delimiter.
    if "//" in text:
        text = _JSON_NOISE.sub(lambda m: "" if m[0].startswith("//") else m[0], text)
    text = _JSON_NOISE.sub(lambda m: m[0] if m[0].startswith('"') else "", text)
    first: dict[str, Any] | None = None
    pos = text.find("{")
    while pos >= 0:
        try:
            obj, _ = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                if not preferred_keys or any(key in obj for key in preferred_keys):
                    return obj
                if first is None:
                    first = obj
        except json.JSONDecodeError:
            pass
        pos = text.find("{", pos + 1)
    if first is not None and not require_preferred:
        return first
    raise ValueError("No valid JSON object found in LLM response")


def _clean_strings(values: Any, limit: int = 60) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        if isinstance(value, str):
            clean = " ".join(value.split())[:limit].strip()
            if clean and clean not in result:
                result.append(clean)
            if len(result) == 3:
                break
    return result


def _parse_time_sec(val: Any) -> int:
    if isinstance(val, (int, float)):
        return max(0, int(val))
    s = str(val or "").strip()
    if s.isdigit():
        return int(s)
    m = _TIME_STR_RE.match(s)
    if m:
        h = int(m.group(1) or 0)
        mi = int(m.group(2))
        sec = int(m.group(3))
        return h * 3600 + mi * 60 + sec
    return 0


class InvalidModelOutput(ValueError):
    """An empty, truncated or non-displayable response can be retried by the queue."""


_JSON_FIELD_LINE = re.compile(
    r'(?im)^[ \t>#+*~\x60-]*(?:\d+[.)][ \t]*)?(?:\[[ xX]\][ \t]*)?'
    r'(?:["\x27][^"\x27\r\n]+["\x27]|schema_version|tldr|blocks|extracted_todos|search_keywords)'
    r'[ \t*\x60]*[:：].*$'
)
_FILLER = re.compile(
    r"(?:(?:[嗯唔哦噢啊好呀哈呃额哎哼啦呢]|好的|可以|收到|明白了?|知道了?|是的?|行|ok(?:ay)?)+|"
    r"yes|no|null|none|true|false|json|暂无(?:内容|摘要)?|无|模型未返回内容|核心要点|(?:AI)?(?:总结|摘要))",
    re.I,
)


def _meaningful(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    for line in _JSON_FIELD_LINE.sub("", value).splitlines():
        line = line.strip().lstrip("#>*+- ").strip()
        if line.startswith(("{", "[{", "\x60\x60\x60")):
            continue
        words = "".join(c for c in line if c.isalnum())
        if words and not (len(words) == 1 and words.isascii() and words.isalpha()) and not _FILLER.fullmatch(words):
            return True
    return False


def is_usable_summary(summary: SummaryOutput, fallback: bool, source_title: str = "") -> bool:
    """Check the final display payload. Titles, metadata and todos are not a summary."""
    if not fallback and summary.blocks and all(b.type == "markdown_fallback" for b in summary.blocks):
        return False
    title = source_title.strip()
    placeholders = {title, title[:120], summary.title.strip()} if fallback else set()

    def valid(text: str) -> bool:
        return text.strip().lstrip("# ").strip() not in placeholders and _meaningful(text)

    if valid(summary.tldr):
        return True
    for block in summary.blocks:
        if block.type == "markdown_fallback" and fallback and valid(block.markdown):
            return True
        if block.type == "note_highlight" and _meaningful(block.content):
            return True
        if block.type in ("key_points", "comments_insight") and any(map(_meaningful, block.items)):
            return True
        if block.type == "comments_insight" and _meaningful(block.sentiment):
            return True
        if block.type == "timeline" and any(_meaningful(i.summary) for i in block.items):
            return True
        if block.type == "entities" and any(_meaningful(i.value) for i in block.items):
            return True
    return False


def normalize_summary_payload(
    data: dict[str, Any],
    default_bvid: str | None = None,
    default_youtube_id: str | None = None,
    *,
    anchor: date | None = None,
    source_snippet: str = "",
) -> dict[str, Any]:
    """Coerce common weak-LLM JSON quirks before strict Pydantic validation."""
    if str(data.get("type") or "").strip() in _INNER_BLOCK_TYPES and not any(
        key in data for key in ("tldr", "blocks", "extracted_todos", "category")
    ):
        raise ValueError("Inner summary block cannot be treated as top-level SummaryOutput")
    out = dict(data)
    out.setdefault("schema_version", 1)
    out["title"] = out["title"].strip() if isinstance(out.get("title"), str) else ""
    out["category"] = str(out.get("category") or "未分类").strip() or "未分类"
    out["tldr"] = out["tldr"].strip() if isinstance(out.get("tldr"), str) else ""

    if not _meaningful(out["tldr"]):
        out["tldr"] = ""

    raw_kw = out.get("search_keywords")
    if isinstance(raw_kw, list):
        out["search_keywords"] = " ".join(str(x).strip() for x in raw_kw if str(x).strip())
    elif raw_kw is None:
        out["search_keywords"] = ""
    else:
        out["search_keywords"] = str(raw_kw).strip()

    if not isinstance(out.get("tags"), list):
        out["tags"] = []
    out["tags"] = [str(t).strip() for t in out["tags"] if str(t).strip()][:8]

    raw_blocks = out.get("blocks")
    clean_blocks: list[dict[str, Any]] = []
    if isinstance(raw_blocks, list):
        for blk in raw_blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type", "")).strip()
            btitle = str(blk.get("title") or "").strip()
            if btype == "timeline":
                nb = dict(blk)
                nb["title"] = btitle or "时间线"
                if not nb.get("bvid") and default_bvid:
                    nb["bvid"] = default_bvid
                if not nb.get("youtube_id") and default_youtube_id:
                    nb["youtube_id"] = default_youtube_id
                items = []
                for entry in nb.get("items") or []:
                    if isinstance(entry, dict) and _meaningful(entry.get("summary")):
                        t_sec = _parse_time_sec(entry.get("time_sec", entry.get("time_label")))
                        t_label = str(entry.get("time_label") or f"{t_sec // 60:02d}:{t_sec % 60:02d}")
                        items.append(
                            {
                                "time_sec": t_sec,
                                "time_label": t_label,
                                "summary": str(entry.get("summary") or "").strip(),
                            }
                        )
                nb["items"] = [i for i in items if i["summary"]]
                if nb["items"]:
                    clean_blocks.append(nb)
            elif btype == "key_points":
                raw_pts = blk.get("items")
                if isinstance(raw_pts, str):
                    raw_pts = [raw_pts]
                pts = [p.strip() for p in raw_pts if _meaningful(p)] if isinstance(raw_pts, list) else []
                if pts:
                    clean_blocks.append({"type": "key_points", "title": btitle or "核心要点", "items": pts})
            elif btype == "comments_insight":
                raw_cs = blk.get("items")
                if isinstance(raw_cs, str):
                    raw_cs = [raw_cs]
                cs = [c.strip() for c in raw_cs if _meaningful(c)] if isinstance(raw_cs, list) else []
                sent = blk["sentiment"].strip() if _meaningful(blk.get("sentiment")) else ""
                if cs or sent:
                    clean_blocks.append(
                        {
                            "type": "comments_insight",
                            "title": btitle or "热评补充",
                            "sentiment": sent,
                            "items": cs,
                        }
                    )
            elif btype == "entities":
                ents = []
                for ent in blk.get("items") or []:
                    if isinstance(ent, dict):
                        lbl = str(ent.get("label") or "").strip()
                        val_raw = ent.get("value")
                        val = str(val_raw).strip() if isinstance(val_raw, (str, int, float)) else ""
                        if _meaningful(val):
                            ents.append({"label": lbl or "项目", "value": val})
                if ents:
                    clean_blocks.append({"type": "entities", "title": btitle or "关键信息", "items": ents})
            elif btype == "note_highlight":
                content = str(blk.get("content") or "").strip()
                if _meaningful(blk.get("content")):
                    clean_blocks.append({
                        "type": "note_highlight", "title": btitle or "灵感备忘", "content": content,
                    })
            elif btype == "markdown_fallback":
                md = str(blk.get("markdown") or "").strip()
                if _meaningful(blk.get("markdown")):
                    clean_blocks.append({
                        "type": "markdown_fallback", "title": btitle or "AI 总结", "markdown": md,
                    })
    out["blocks"] = clean_blocks

    out["suggested_questions"] = _clean_strings(out.get("suggested_questions"))
    raw_todos = out.get("extracted_todos")
    clean_todos: list[dict[str, Any]] = []
    if isinstance(raw_todos, list):
        anchor = anchor or parse_anchor_datetime(None).date()
        for td in raw_todos:
            if not isinstance(td, dict) or not isinstance(td.get("title"), str):
                continue
            title = td["title"].strip()[:300]
            if not title or is_cancelled_or_completed_todo(title, source_snippet):
                continue
            prio = str(td.get("priority") or "").strip().lower()
            hint = str(td.get("due_hint") or "").strip() or None
            due = validate_and_normalize_todo_date(str(td.get("due_date") or ""), hint, anchor)
            clean_todos.append({
                "title": title,
                "due_hint": hint,
                "due_date": due,
                "priority": prio if prio in ("low", "high") else "normal",
            })
    out["extracted_todos"] = clean_todos
    if not (out["tldr"] or clean_blocks):
        raise ValueError("Summary contains no usable content")
    return out


def normalize_digest_payload(
    data: dict[str, Any],
    digest_type: str,
    valid_item_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Coerce common weak-LLM quirks in daily/weekly digest JSON and filter hallucinated item IDs."""
    out = dict(data)
    out.setdefault("schema_version", 1)
    out["digest_type"] = "daily" if digest_type == "daily" else "weekly"
    out["title"] = str(out.get("title") or "").strip()
    out["overview"] = str(out.get("overview") or "").strip()

    clean_picks: list[dict[str, Any]] = []
    for p in out.get("top_picks") or []:
        if isinstance(p, dict) and str(p.get("item_id") or "").strip():
            iid = str(p["item_id"]).strip()
            if valid_item_ids is not None and iid not in valid_item_ids:
                continue
            clean_picks.append(
                {
                    "item_id": iid,
                    "title": str(p.get("title") or "未命名情报").strip(),
                    "reason": str(p.get("reason") or "").strip(),
                }
            )
    out["top_picks"] = clean_picks

    clean_clusters: list[dict[str, Any]] = []
    for c in out.get("theme_clusters") or []:
        if isinstance(c, dict) and str(c.get("theme") or "").strip():
            raw_ids = c.get("item_ids") or []
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            filtered_ids = [
                str(x).strip()
                for x in raw_ids
                if str(x).strip() and (valid_item_ids is None or str(x).strip() in valid_item_ids)
            ]
            clean_clusters.append(
                {
                    "theme": str(c["theme"]).strip(),
                    "summary": str(c.get("summary") or "").strip(),
                    "item_ids": filtered_ids,
                }
            )
    out["theme_clusters"] = clean_clusters

    clean_todos: list[dict[str, Any]] = []
    for t in out.get("todo_highlights") or []:
        if isinstance(t, dict) and (t.get("todo_id") or str(t.get("title") or "").strip()):
            clean_todos.append(
                {
                    "todo_id": str(t["todo_id"]).strip() if t.get("todo_id") else None,
                    "title": str(t.get("title") or "").strip(),
                    "due_hint": str(t["due_hint"]).strip() if t.get("due_hint") else None,
                    "is_completed": bool(t.get("is_completed", False)),
                }
            )
    out["todo_highlights"] = clean_todos
    insights = []
    for entry in out.get("insights") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("insight"), str):
            continue
        ids = entry.get("item_ids") or []
        if isinstance(ids, str):
            ids = [ids]
        if not isinstance(ids, list):
            ids = []
        valid = [i for i in ids if isinstance(i, str) and (valid_item_ids is None or i in valid_item_ids)]
        if valid or not ids:
            insights.append({**entry, "item_ids": valid})
    out["insights"] = insights
    out["open_questions"] = _clean_strings(out.get("open_questions"), 160)
    return out


def _recover_summary_fields(text: str) -> dict[str, str]:
    """Read complete root strings even when a later block is cut off."""
    fields: dict[str, str] = {}
    depth = 0
    # Consume other strings whole so escaped quotes and literal braces cannot change depth.
    tokens = r'"(title|tldr|type)"\s*:\s*(' + _JSON_STRING + r')|' + _JSON_STRING + r'|[{}\[\]]'
    for match in re.finditer(tokens, text):
        if match[0] in "{[":
            depth += 1
        elif match[0] in "}]":
            depth -= 1
        elif match[1] and depth == 1:
            try:
                fields[match[1]] = json.loads(match[2]).strip()
            except json.JSONDecodeError:
                continue
    return {} if fields.get("type") in _INNER_BLOCK_TYPES else fields


def parse_summary_output(
    raw_text: str,
    fallback_title: str,
    default_bvid: str | None = None,
    default_youtube_id: str | None = None,
    *,
    anchor: date | None = None,
    source_snippet: str = "",
) -> tuple[SummaryOutput, bool]:
    """Validate LLM output against SummaryOutput; returns (summary, used_fallback)."""
    try:
        obj = _extract_json_object(
            raw_text,
            preferred_keys=("tldr", "blocks", "summary", "extracted_todos", "category"),
            require_preferred=True,
        )
        normalized = normalize_summary_payload(
            obj,
            default_bvid=default_bvid,
            default_youtube_id=default_youtube_id,
            anchor=anchor,
            source_snippet=source_snippet,
        )
        summary = SummaryOutput.model_validate(normalized)
        if not summary.title:
            summary.title = fallback_title
        fallback = bool(summary.blocks) and all(b.type == "markdown_fallback" for b in summary.blocks)
        return summary, fallback
    except Exception as exc:
        logger.warning("LLM JSON validation failed, using markdown_fallback: %s", type(exc).__name__)
        clean = _strip_reasoning(raw_text)
        broken_json = re.match(r"^(?:```(?:json)?\s*)?(?:\{|\[\s*\{)", clean, re.I)
        fields = _recover_summary_fields(clean) if broken_json else {}
        title = fields.get("title") or fallback_title.strip() or "AI 总结"
        first_line = ""
        markdown = "" if broken_json else _JSON_FIELD_LINE.sub("", clean).strip()
        for raw_line in markdown.splitlines():
            line = raw_line.strip().lstrip("#>-* ")
            if line and not line.startswith("```"):
                first_line = re.sub(r"^\[[ xX]\]\s+", "", line)
                break
        first_sentence = fields.get("tldr") or first_line or fallback_title.strip() or title
        fallback = SummaryOutput(
            schema_version=1,
            title=title[:36],
            category="未分类",
            tags=[],
            tldr=first_sentence[:120],
            blocks=[MarkdownFallbackBlock(title="AI 总结", markdown=markdown or first_sentence)],
            extracted_todos=[],
            search_keywords=fallback_title,
        )
        return fallback, True


_QUALITY_LEVEL_ALIASES: dict[str, str] = {
    "high": "high",
    "good": "high",
    "valuable": "high",
    "normal": "normal",
    "medium": "normal",
    "neutral": "normal",
    "ok": "normal",
    "low": "low",
    "spam": "low",
    "ad": "low",
    "ads": "low",
    "promo": "low",
    "fluff": "low",
    "clickbait": "low",
    "caution": "caution",
    "risk": "caution",
    "risky": "caution",
    "danger": "caution",
    "dangerous": "caution",
    "harmful": "caution",
    "warning": "caution",
    "misleading": "caution",
    "scam": "caution",
}
_MEMO_EXEMPT_FLAG_KEYWORDS = ("软广", "带货", "水帖", "注水", "标题党", "引流", "营销", "搬运", "口水")


def normalize_quality_audit_payload(
    data: dict[str, Any],
    *,
    is_personal_memo: bool = False,
) -> dict[str, Any]:
    """Coerce weak-LLM JSON quirks for Stage-2 quality & risk audit output."""
    out: dict[str, Any] = {"schema_version": 1}
    raw_level = str(data.get("quality_level") or "").strip().lower()
    if raw_level not in _QUALITY_LEVEL_ALIASES:
        raise ValueError("Invalid or missing quality_level in audit output")
    level = _QUALITY_LEVEL_ALIASES[raw_level]

    default_score = {"high": 4, "normal": 3, "low": 2, "caution": 1}.get(level, 3)
    try:
        score = int(float(data.get("signal_score", default_score)))
    except (TypeError, ValueError):
        score = default_score
    score = max(1, min(5, score))

    verdict = str(data.get("verdict_reason") or "").strip().replace("\n", " ")[:120]
    fact_check = str(data.get("fact_check") or "").strip()[:600]
    safety_warning = str(data.get("safety_warning") or "").strip()[:400]

    raw_flags = data.get("red_flags")
    if isinstance(raw_flags, str):
        raw_flags = [s.strip() for s in re.split(r"[,，、;；\n]+", raw_flags) if s.strip()]
    flags: list[str] = []
    if isinstance(raw_flags, list):
        for f in raw_flags:
            fs = str(f or "").strip()[:24]
            if fs and fs not in flags:
                flags.append(fs)
            if len(flags) >= 8:
                break

    raw_cp = data.get("critical_counterpoints")
    if isinstance(raw_cp, str):
        raw_cp = [raw_cp]
    counterpoints: list[str] = []
    if isinstance(raw_cp, list):
        for c in raw_cp:
            cs = str(c or "").strip()[:240]
            if cs and cs not in counterpoints:
                counterpoints.append(cs)
            if len(counterpoints) >= 4:
                break

    raw_ad = str(data.get("ad_promo_likelihood") or "none").strip().lower()
    ad_promo = raw_ad if raw_ad in ("none", "suspected", "confirmed") else "none"

    # Hard anti-false-positive guard: personal quick memos / voice notes without URLs
    # are exempt from low-quality/ad quarantine (only genuine safety/scam caution applies).
    if is_personal_memo and level == "low" and not safety_warning:
        level = "normal"
        score = max(3, score)
        flags = [f for f in flags if not any(kw in f for kw in _MEMO_EXEMPT_FLAG_KEYWORDS)]
        ad_promo = "none"
        if not verdict or any(kw in verdict for kw in _MEMO_EXEMPT_FLAG_KEYWORDS):
            verdict = "个人随手备忘/速记，已豁免水帖判定"

    if not verdict:
        verdict = {
            "high": "信息密度较高，具备可执行参考价值",
            "normal": "常规信息参考，无明显风险",
            "low": "内容偏注水或疑似营销软广，参考价值偏低",
            "caution": "存在真实性存疑、观点误导或安全隐患，建议审慎核实",
        }[level]

    out["quality_level"] = level
    out["signal_score"] = score
    out["verdict_reason"] = verdict
    out["red_flags"] = flags
    out["fact_check"] = fact_check
    out["critical_counterpoints"] = counterpoints
    out["safety_warning"] = safety_warning
    out["ad_promo_likelihood"] = ad_promo
    if data.get("evidence_scope") in ("visual", "full", "partial", "summary_only"):
        out["evidence_scope"] = data["evidence_scope"]
    out["blind_spots"] = _clean_strings(data.get("blind_spots"), 240)
    out["evidence_quotes"] = _clean_strings(data.get("evidence_quotes"), 160)
    return out


def parse_quality_audit_output(raw_text: str, *, is_personal_memo: bool = False) -> QualityAuditOutput:
    obj = _extract_json_object(raw_text, preferred_keys=("quality_level",))
    normalized = normalize_quality_audit_payload(obj, is_personal_memo=is_personal_memo)
    return QualityAuditOutput.model_validate(normalized)


def summary_to_search_text(summary: SummaryOutput) -> str:
    """Flatten all structured summary blocks into searchable plain text for FTS5."""
    parts = [summary.title, summary.tldr, summary.search_keywords]
    for blk in summary.blocks:
        if blk.type == "key_points":
            parts.extend(blk.items)
        elif blk.type == "timeline":
            parts.extend(e.summary for e in blk.items)
        elif blk.type == "comments_insight":
            parts.append(blk.sentiment)
            parts.extend(blk.items)
        elif blk.type == "entities":
            parts.extend(f"{e.label} {e.value}" for e in blk.items)
        elif blk.type == "note_highlight":
            parts.append(blk.content)
        elif blk.type == "markdown_fallback":
            parts.append(blk.markdown)
    return "\n".join(p for p in parts if p)


class MissingModelKey(RuntimeError):
    """The requested model slot has no credentials configured."""


# Retain the queue worker's original exception name.
MissingModelKeyError = MissingModelKey


def _normalize_action(action: AiActionKind, data: dict, content: str, anchor: date) -> dict:
    key, fields, limit = {
        "checklist": ("items", ("title", "prerequisite", "done_when"), 8),
        "flashcards": ("cards", ("front", "back", "quote", "source_ref"), 5),
        "counter_questions": ("questions", ("question", "why", "verification"), 3),
    }[action]
    rows = data.get(key)
    if not isinstance(rows, list):
        raise ValueError("Missing action list")
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        entry: dict[str, Any] = {
            k: row[k].strip() if isinstance(row.get(k), str) else "" for k in fields
        }
        if not entry[fields[0]]:
            continue
        if action == "checklist":
            if is_cancelled_or_completed_todo(entry["title"], content):
                continue
            hint = str(row.get("due_hint") or "").strip() or None
            entry.update(
                kind="commitment" if row.get("kind") == "commitment" else "suggestion",
                priority=row.get("priority") if row.get("priority") in ("low", "high") else "normal",
                due_hint=hint,
                due_date=validate_and_normalize_todo_date(str(row.get("due_date") or ""), hint, anchor),
            )
        elif action == "flashcards":
            quote = entry["quote"]
            if not entry["back"] or not 5 <= len(quote) <= 120 or quote not in content:
                continue
            entry["source_ref"] = entry["source_ref"] or "正文"
        result.append(entry)
        if len(result) == limit:
            break
    if rows and not result:
        raise ValueError("Unusable action list")
    return {key: result}


def usable_images(parsed: ParsedContent) -> list[ImageAttachment]:
    """Drop empty attachment placeholders before choosing the slot or claiming visual evidence."""
    return [image for image in parsed.all_images() if image.base64_data and image.base64_data.strip()]


def audit_evidence_scope(
    parsed: ParsedContent, visual: bool,
) -> Literal["full", "partial", "summary_only", "visual"]:
    if visual:
        return "visual"
    content = (parsed.content or "").strip()
    if not content:
        return "summary_only"
    if (len(content) > 9000 or parsed.degraded_reason or parsed.source_type == SourceType.IMAGE
            or parsed.all_images() or (parsed.meta or {}).get("gallery") or (parsed.meta or {}).get("images_count")
            or (parsed.meta or {}).get("images_total_found")
            or prompt_builder.without_attachment_hints(content) != content):
        return "partial"
    return "full"


def _image_content(text: str, images: list[ImageAttachment]) -> str | list[dict[str, Any]]:
    if not images:
        return text
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for idx, img in enumerate(images, 1):
        if len(images) > 1 or img.caption:
            parts.append({"type": "text", "text": f"【配图{idx} {img.caption}】"})
        parts.append({"type": "image_url", "image_url": {"url": f"data:{img.mime};base64,{img.base64_data}"}})
    return parts


def _usage_int(obj: Any, key: str) -> int:
    value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _model_key(slot: str, cfg: dict[str, str]) -> str:
    # Never hash the slot dict. Credentials, query parameters and fragments are not model identity.
    url = urlsplit((cfg.get("base_url") or "").strip())
    identity = [slot, url.scheme, url.hostname, url.port, url.path.rstrip("/"), cfg.get("model", "").strip()]
    return sha256(json.dumps(identity).encode()).hexdigest()


def _scenario_tuning(studio: PromptStudioConfig, parsed: ParsedContent) -> PromptTuning:
    meta = parsed.meta or {}
    overrides = studio.scenario_tunings
    if overrides:
        if meta.get("is_radar") or meta.get("radar_feed_id") or meta.get("connector") == "radar":
            if "radar" in overrides:
                return overrides["radar"]
        kind = detect_content_kind(parsed.source_type, parsed.title, parsed.content, meta)
        scenario = "wechat_chat" if kind == "chat" else kind
        if scenario in overrides:
            return overrides[scenario]
    return overrides.get(parsed.source_type, studio.global_tuning)


@dataclass
class ItemPrompt:
    system: str
    user: str
    slot: str
    meta: dict[str, Any]
    extract_todos: bool = True


async def prepare_item_prompt(
    settings: SettingsService,
    parsed: ParsedContent,
    *,
    created_at: str | None = None,
    directive: dict | None = None,
    lens: str = "default",
    instruction: str = "",
    action: AiActionKind | None = None,
) -> ItemPrompt:
    """Prepare exactly the same prompt and identity for cache lookup and generation."""
    meta = parsed.meta or {}
    tz = getattr(getattr(settings, "settings", None), "tz", "Asia/Shanghai")
    anchor = parse_anchor_datetime(created_at or meta.get("created_at"), tz)
    cfg = await settings.get_llm_config()
    images = usable_images(parsed)
    vision_key = (cfg.get("vision") or {}).get("api_key") or ""
    can_see = parsed.source_type == SourceType.IMAGE or vision_key.strip()
    slot = "vision" if images and can_see else "text"
    common: dict[str, Any] = dict(
        source_type=parsed.source_type,
        title=parsed.title,
        content=parsed.content if slot == "vision" else prompt_builder.without_attachment_hints(parsed.content),
        meta=meta,
        user_note=str(meta.get("user_note") or ""),
        anchor_dt=anchor,
        tz_name=tz,
    )
    if lens not in get_args(SummaryLens):
        raise ValueError("未知的阅读视角")
    extract = True
    if action:
        system, user, info = prompt_builder.build_action_messages(action, **common, instruction=instruction)
    else:
        studio = await settings.get_prompt_studio()
        tuning = _scenario_tuning(studio, parsed)
        extract = tuning.todo_mode != "off"
        system, user, info = prompt_builder.build_summary_messages(
            **common,
            prompts_map=await settings.get_prompts(),
            directive=directive,
            lens=cast(SummaryLens, lens),
            tuning=tuning,
            user_profile=studio.user_profile,
            degraded_reason=parsed.degraded_reason,
            custom_instruction=instruction,
        )
    if slot == "vision":
        digest = sha256(info["input_hash"].encode())
        for image in images:
            digest.update(json.dumps([image.mime, image.caption]).encode())
            digest.update(image.base64_data.encode("ascii"))
        info["input_hash"] = digest.hexdigest()
    info["model_key"] = _model_key(slot, cfg.get(slot) or {})
    return ItemPrompt(system, user, slot, info, extract)


@dataclass
class _ClientEntry:
    client: AsyncOpenAI
    in_use: int = 0
    retired: bool = False

    async def close(self) -> None:
        try:
            await self.client.close()
        except Exception as exc:
            logger.warning("LLM client close failed (%s)", type(exc).__name__)


_JSON_MODE_TTL_SEC = 30 * 60
_MODEL_TIMEOUT_SEC = 90.0


class LLMService:
    """OpenAI-compatible LLM orchestration, pooled clients, retry budgets and usage tracking."""

    def __init__(self, settings_service: SettingsService, usage_service: Any = None) -> None:
        self.settings_service = settings_service
        self.usage_service = usage_service
        self._clients: dict[tuple[str, str], _ClientEntry] = {}
        self._no_json_mode_models: dict[tuple[str, str], float] = {}

    def _get_client(self, base_url: str, api_key: str) -> AsyncOpenAI:
        """Construct a client on cache miss. The acquisition context owns its lifetime."""
        return AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=_MODEL_TIMEOUT_SEC, max_retries=0)

    @asynccontextmanager
    async def _acquire_client(self, base_url: str, api_key: str) -> AsyncIterator[AsyncOpenAI]:
        key = (base_url.strip(), api_key.strip())
        entry = self._clients.get(key)
        evicted = None
        if entry is None:
            entry = _ClientEntry(self._get_client(*key))
            if len(self._clients) >= 8:
                evicted = self._clients.pop(next(iter(self._clients)))
                evicted.retired = True
            self._clients[key] = entry

        # Reserve before the first await. Active contexts own retired clients until release.
        entry.in_use += 1
        try:
            if evicted is not None and not evicted.in_use:
                await evicted.close()
            yield entry.client
        finally:
            entry.in_use -= 1
            if entry.retired and not entry.in_use:
                await entry.close()

    async def close(self) -> None:
        entries = list(self._clients.values())
        self._clients.clear()
        self._no_json_mode_models.clear()
        for entry in entries:
            entry.retired = True
        await asyncio.gather(*(entry.close() for entry in entries if not entry.in_use))

    @staticmethod
    def _is_retryable_error(exc: Exception) -> bool:
        if isinstance(exc, (InvalidModelOutput, RateLimitError, APIConnectionError, APITimeoutError, InternalServerError)):
            return True
        sc = getattr(exc, "status_code", None)
        return sc in (429, 500, 502, 503, 504)

    @staticmethod
    def _json_mode_rejected(exc: Exception) -> bool:
        """Use the provider's actual error field, never other parameters echoed in a request."""
        if getattr(exc, "status_code", None) not in (None, 400, 422):
            return False
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            body = body.get("error", body)
        error = body if isinstance(body, dict) else {}
        param = str(error.get("param") or getattr(exc, "param", "") or "").lower().split(".")[0]
        if param:
            return param in ("response_format", "json_object")
        message = str(error.get("message") or exc).lower()
        if not re.search(r"\b(response_format|json_object)\b", message):
            return False
        if re.search(r"\b(temperature|top_p|max_tokens|frequency_penalty|presence_penalty)\b", message):
            return False
        return bool(re.search(
            r"unsupported|not (?:support|allowed|permitted|available)|only supports?|invalid|unknown|"
            r"unexpected|unrecognized|extra_forbidden|不支持|不兼容|不允许|无效", message,
        ))

    @staticmethod
    def _is_vision_rejected_error(exc: Exception) -> bool:
        status_code = getattr(exc, "status_code", None)
        if status_code in (400, 422):
            return True
        err_low = str(exc).lower()
        return any(
            k in err_low
            for k in (
                "image", "vision", "multimodal", "unsupported", "content type",
                "invalid_request", "deserialize", "variant", "expected string",
                "must be a string", "not a vl", "content",
            )
        )

    async def _chat_complete(
        self,
        slot: str,
        messages: list[dict[str, Any]],
        prefer_json: bool = True,
        temperature: float = 0.2,
        operation: str = "other",
        item_id: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        llm_cfg = (await self.settings_service.get_llm_config()).get(slot) or {}
        api_key = (llm_cfg.get("api_key") or "").strip()
        if not api_key:
            raise MissingModelKey(
                f"尚未配置 {slot} 大模型 API Key，请先在 App「设置」页填入 OpenAI 兼容 Key。"
            )

        model_key = (llm_cfg["base_url"].strip(), llm_cfg["model"].strip())
        kwargs: dict[str, Any] = {
            "model": llm_cfg["model"],
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is None and operation in ("summarize", "quality_audit"):
            max_tokens = _MAX_TOKENS[operation]
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if self._no_json_mode_models.get(model_key, 0) <= time.monotonic():
            self._no_json_mode_models.pop(model_key, None)
        compatibility_retry = False
        if prefer_json and model_key not in self._no_json_mode_models:
            kwargs["response_format"] = {"type": "json_object"}

        length_retried = False
        failures = 0
        max_attempts = 2 if operation == "quality_audit" else 4
        async with self._acquire_client(llm_cfg["base_url"], api_key) as client:
            while True:
                try:
                    resp = await client.chat.completions.create(**kwargs)
                except Exception as exc:
                    failures += 1
                    if failures >= max_attempts:
                        raise
                    if ("response_format" in kwargs and not self._is_retryable_error(exc)
                            and self._json_mode_rejected(exc)):
                        kwargs.pop("response_format")
                        compatibility_retry = True
                        continue
                    # Durable item jobs own transport retries, independent of length recovery.
                    if operation in ("summarize", "quality_audit") and item_id:
                        raise
                    if self._is_retryable_error(exc):
                        delay = (0.8 * (2 ** (failures - 1))) + random.uniform(0.05, 0.35)
                        logger.warning(
                            "Transient LLM error on %s (%s), retrying in %.2fs (attempt %d/%d)",
                            operation,
                            type(exc).__name__,
                            delay,
                            failures,
                            max_attempts,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise
                await self._record_usage(resp, operation, slot, llm_cfg["model"], item_id)
                first_choice = resp.choices[0] if getattr(resp, "choices", None) else None
                if first_choice is None:
                    raise InvalidModelOutput("模型未返回任何候选结果")
                raw = getattr(getattr(first_choice, "message", None), "content", None)
                content = raw.strip() if isinstance(raw, str) else ""
                truncated = getattr(first_choice, "finish_reason", None) == "length"
                if (
                    not length_retried and prefer_json and kwargs.get("max_tokens")
                    and truncated
                    and not _complete_json_object(content)
                ):
                    length_retried = True
                    old_budget = int(kwargs["max_tokens"])
                    kwargs["max_tokens"] = min(16384, old_budget * 2)
                    logger.warning(
                        "Incomplete JSON on %s, retrying max_tokens=%d -> %d, content_len=%d",
                        operation, old_budget, kwargs["max_tokens"], len(content),
                    )
                    continue
                visible = _strip_reasoning(content)
                # Generic unbudgeted probes preserve the raw length signal. Item jobs always have a budget.
                if not visible and (max_tokens or operation != "other" or not truncated):
                    raise InvalidModelOutput("模型返回空内容")
                if prefer_json and visible and not any(c.isalnum() for c in visible):
                    raise InvalidModelOutput("模型未返回可用的 JSON 或正文")
                if prefer_json and max_tokens and truncated and not _complete_json_object(content):
                    if item_id or operation == "summarize":
                        raise InvalidModelOutput("模型扩容后仍未返回完整 JSON")
                elif compatibility_retry and _complete_json_object(content):
                    if len(self._no_json_mode_models) >= 64:
                        self._no_json_mode_models.pop(next(iter(self._no_json_mode_models)))
                    self._no_json_mode_models[model_key] = time.monotonic() + _JSON_MODE_TTL_SEC
                return content

    async def _record_usage(
        self, resp: Any, operation: str, slot: str, model: str, item_id: str | None,
    ) -> None:
        if self.usage_service is not None:
            usage = getattr(resp, "usage", None)
            p_tok = _usage_int(usage, "prompt_tokens")
            c_tok = _usage_int(usage, "completion_tokens")
            t_tok = _usage_int(usage, "total_tokens") or p_tok + c_tok
            details = (usage.get("prompt_tokens_details") if isinstance(usage, dict)
                       else getattr(usage, "prompt_tokens_details", None))
            cached = (
                _usage_int(details, "cached_tokens")
                or _usage_int(usage, "cached_tokens")
                or _usage_int(usage, "prompt_cache_hit_tokens")
            )
            await self.usage_service.record(
                operation=operation,
                slot=slot,
                model=model,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                item_id=item_id,
                **({"cached_tokens": min(p_tok, cached)} if cached else {}),
            )

    async def _item_completion(
        self, parsed: ParsedContent, prompt: ItemPrompt, operation: str, item_id: str | None,
    ) -> str:
        images = usable_images(parsed) if prompt.slot == "vision" else []
        messages = [
            {"role": "system", "content": prompt.system},
            {"role": "user", "content": _image_content(prompt.user, images)},
        ]
        try:
            return await self._chat_complete(
                slot=prompt.slot, messages=messages, prefer_json=True, operation=operation,
                max_tokens=_MAX_TOKENS[operation], item_id=item_id,
            )
        except Exception as exc:
            if (not images or parsed.source_type == SourceType.IMAGE
                    or not self._is_vision_rejected_error(exc)):
                raise
            logger.warning("Vision slot rejected article images (%s), retrying text", type(exc).__name__)
        # Do not cache text-only output as a successful visual analysis.
        cfg = await self.settings_service.get_llm_config()
        prompt.meta["model_key"] = _model_key("text", cfg.get("text") or {})
        messages = [messages[0], {"role": "user", "content": prompt_builder.without_attachment_hints(prompt.user)}]
        return await self._chat_complete(
            slot="text", messages=messages, prefer_json=True, operation=operation,
            max_tokens=_MAX_TOKENS[operation], item_id=item_id,
        )

    async def _summary(
        self, parsed: ParsedContent, prompt: ItemPrompt, operation: str, item_id: str | None,
    ) -> tuple[SummaryOutput, bool]:
        reply = await self._item_completion(parsed, prompt, operation, item_id)
        meta = parsed.meta or {}
        summary, fallback = parse_summary_output(
            reply,
            fallback_title=parsed.title,
            default_bvid=meta.get("bvid"),
            default_youtube_id=meta.get("youtube_id"),
            anchor=date.fromisoformat(prompt.meta["anchor_date"]),
            source_snippet=parsed.content + "\n" + str(meta.get("user_note") or ""),
        )
        if not prompt.extract_todos:
            summary.extracted_todos = []
        if not is_usable_summary(summary, fallback, parsed.title):
            raise InvalidModelOutput("模型未返回可展示的摘要，请重试")
        return summary, fallback

    async def summarize_item(
        self,
        parsed: ParsedContent,
        *,
        directive: dict | None = None,
        created_at: str | None = None,
        lens: str = "default",
        custom_instruction: str = "",
        item_id: str | None = None,
    ) -> tuple[SummaryOutput, bool]:
        prompt = await prepare_item_prompt(
            self.settings_service, parsed, directive=directive, created_at=created_at,
            lens=lens, instruction=custom_instruction,
        )
        return await self._summary(parsed, prompt, "summarize", item_id)

    async def generate_perspective(
        self,
        parsed: ParsedContent,
        *,
        lens: str,
        directive: dict | None = None,
        created_at: str | None = None,
        custom_instruction: str = "",
        item_id: str | None = None,
        prepared: ItemPrompt | None = None,
    ) -> tuple[SummaryOutput, dict]:
        prompt = prepared or await prepare_item_prompt(
            self.settings_service, parsed, directive=directive, created_at=created_at,
            lens=lens, instruction=custom_instruction,
        )
        summary, fallback = await self._summary(parsed, prompt, "perspective", item_id)
        if fallback:
            raise RuntimeError("模型未返回有效的结构化视角，请重试")
        return summary, prompt.meta

    async def run_ai_action(
        self,
        parsed: ParsedContent,
        *,
        action: AiActionKind,
        instruction: str = "",
        created_at: str | None = None,
        item_id: str | None = None,
        prepared: ItemPrompt | None = None,
    ) -> tuple[dict, dict]:
        prompt = prepared or await prepare_item_prompt(
            self.settings_service, parsed, action=action, instruction=instruction, created_at=created_at,
        )
        reply = await self._item_completion(parsed, prompt, "ai_action", item_id)
        try:
            data = _extract_json_object(reply)
            anchor = date.fromisoformat(prompt.meta["anchor_date"])
            result = _normalize_action(action, data, parsed.content, anchor)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("模型未返回有效的加工结果，请重试") from exc
        return result, prompt.meta

    async def audit_item_quality(
        self,
        parsed: ParsedContent,
        summary: SummaryOutput | None = None,
        *,
        raw_url: str | None = None,
        user_note: str | None = None,
        item_id: str | None = None,
        audit_mode: str | None = None,
        include_gallery: bool = True,
    ) -> QualityAuditOutput:
        if audit_mode is not None and audit_mode not in get_args(AuditMode):
            raise ValueError("未知的鉴真模式")
        if audit_mode is None:
            studio = await self.settings_service.get_prompt_studio()
            tuning = studio.scenario_tunings.get("quality_audit", studio.global_tuning)
            audit_mode = tuning.audit_mode
        content = (parsed.content or "").strip()
        meta = parsed.meta or {}
        note = user_note if user_note is not None else str(meta.get("user_note") or "")
        link = raw_url or meta.get("raw_url") or meta.get("canonical_url") or meta.get("url")
        url = str(link or "").strip()
        flat = summary_to_search_text(summary) if summary else ""
        material = "\n".join((parsed.title, content, note, url, flat))
        memo = (
            parsed.source_type in (SourceType.TEXT, SourceType.VOICE)
            and 0 < len(content) < 700
            and not url and not _URL.search(material)
            and detect_content_kind(parsed.source_type, parsed.title, content, meta) in ("memo", "voice_memo")
        )
        if audit_mode != "deep" and (memo or audit_mode == "fast") and not _RISK.search(material):
            skipped = QualityAuditOutput(
                quality_level="normal",
                signal_score=3,
                verdict_reason=("个人随手备忘，跳过外部内容鉴真。" if memo else "快速模式未命中风险关键词，跳过模型鉴真。"),
                evidence_scope="summary_only",
            )
            skipped._skipped = True
            return skipped

        cfg = await self.settings_service.get_llm_config()
        has_text = bool(((cfg.get("text") or {}).get("api_key") or "").strip())
        has_vision = bool(((cfg.get("vision") or {}).get("api_key") or "").strip())
        images = usable_images(parsed) if has_vision and (include_gallery or parsed.source_type == SourceType.IMAGE) else []
        prompts = await self.settings_service.get_prompts()
        while True:
            scope = audit_evidence_scope(parsed, bool(images))
            system, user = prompt_builder.build_audit_messages(
                source_type=parsed.source_type,
                title=(summary.title if summary and summary.title else parsed.title),
                content=content if images else prompt_builder.without_attachment_hints(content),
                summary_category=summary.category if summary else "",
                summary_tags=summary.tags if summary else [],
                summary_tldr=summary.tldr if summary else "",
                summary_flat=flat,
                raw_url=url,
                user_note=note,
                is_personal_memo=memo,
                audit_mode=cast(AuditMode, audit_mode),
                has_visual_input=bool(images),
                limited_evidence=scope == "partial",
                prompts_map=prompts,
            )
            try:
                reply = await self._chat_complete(
                    slot="vision" if images or not has_text else "text",
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": _image_content(user, images)},
                    ],
                    prefer_json=True,
                    temperature=0.15,
                    operation="quality_audit",
                    max_tokens=_MAX_TOKENS["quality_audit"],
                    item_id=item_id,
                )
                break
            except Exception as exc:
                if not (images and has_text and self._is_vision_rejected_error(exc)):
                    raise
                # Rebuild the whole prompt with the correct evidence boundary.
                images = []

        audit = parse_quality_audit_output(reply, is_personal_memo=memo)
        audit.evidence_scope = scope
        audit.evidence_quotes = [q for q in audit.evidence_quotes if q in content and q in user]
        return audit

    async def generate_digest_blocks(
        self,
        digest_type: str,
        period_label: str,
        items_payload: list[dict[str, Any]],
        open_todos_payload: list[dict[str, Any]],
        quarantined_count: int = 0,
    ) -> DigestBlocks:
        studio = await self.settings_service.get_prompt_studio()
        system, user = prompt_builder.build_digest_messages(
            digest_type=digest_type,
            period_label=period_label,
            items_payload=items_payload,
            open_todos_payload=open_todos_payload,
            quarantined_count=quarantined_count,
            prompts_map=await self.settings_service.get_prompts(),
            tuning=studio.scenario_tunings.get(f"{digest_type}_digest", studio.global_tuning),
            user_profile=studio.user_profile,
        )
        raw_reply = await self._chat_complete(
            slot="text",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            prefer_json=True,
            operation="digest",
            max_tokens=_MAX_TOKENS["digest"],
        )
        valid_ids = {str(it["item_id"]) for it in items_payload if it.get("item_id")}
        try:
            obj = _extract_json_object(raw_reply)
            normalized = normalize_digest_payload(obj, digest_type=digest_type, valid_item_ids=valid_ids)
            return DigestBlocks.model_validate(normalized)
        except Exception as exc:
            logger.warning("Digest JSON validation failed: %s", type(exc).__name__)
            return DigestBlocks(
                schema_version=1,
                digest_type="daily" if digest_type == "daily" else "weekly",
                title=f"{'日报' if digest_type == 'daily' else '周报'}（{period_label}）",
                overview=f"本期共汇总 {len(items_payload)} 条情报（模型未返回标准结构化 JSON，已自动精简展示）。",
                top_picks=[],
                theme_clusters=[],
                todo_highlights=[],
            )

    async def study_coach(self, reflection: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
        prompt = prompt_builder.build_study_coach_system(has_second_source=len(sources) > 1)
        raw = await self._chat_complete(
            slot="text", operation="study_coach", temperature=0.15,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps({"reflection": reflection, "sources": sources},
                                                        ensure_ascii=False)},
            ],
        )
        return _extract_json_object(raw)

    async def inquiry_challenge(self, question: str, sources: list[dict[str, str]]) -> dict[str, Any]:
        prompt = prompt_builder.build_inquiry_challenge_system()
        raw = await self._chat_complete(
            slot="text", operation="inquiry_challenge", temperature=0.12,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps({"question": question, "sources": sources},
                                                       ensure_ascii=False)},
            ],
        )
        return _extract_json_object(raw)

    async def semantic_search_items(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_k: int = 20,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Use the configured text LLM for query expansion + semantic retrieval over compact candidates."""
        system_prompt = prompt_builder.build_semantic_search_system()
        user_payload = {
            "query": query,
            "top_k": top_k,
            "candidates": candidates,
        }
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]

        raw_reply = await self._chat_complete(
            slot="text",
            messages=messages,
            prefer_json=True,
            temperature=0.1,
            operation="semantic_search",
            max_tokens=_MAX_TOKENS["semantic_search"],
        )
        obj = _extract_json_object(raw_reply)

        raw_terms = obj.get("expanded_terms") or []
        expanded_terms: list[str] = []
        if isinstance(raw_terms, list):
            for t in raw_terms:
                s = str(t).strip()
                if s and s not in expanded_terms:
                    expanded_terms.append(s[:40])
                if len(expanded_terms) >= 12:
                    break

        valid_ids = {str(c["id"]) for c in candidates if c.get("id")}
        raw_matches = obj.get("matches") or []
        matches: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        if isinstance(raw_matches, list):
            for m in raw_matches:
                if not isinstance(m, dict):
                    continue
                iid = str(m.get("item_id") or m.get("id") or "").strip()
                if not iid or iid not in valid_ids or iid in seen_ids:
                    continue
                try:
                    score = max(1, min(100, int(float(m.get("score", 70)))))
                except (TypeError, ValueError):
                    score = 70
                if score < 45:
                    continue
                reason = str(m.get("reason") or "与搜索意图语义相关").strip()[:80]
                seen_ids.add(iid)
                matches.append({"item_id": iid, "score": score, "reason": reason})

        matches.sort(key=lambda x: x["score"], reverse=True)
        return expanded_terms, matches[:top_k]

    async def chat_with_item(
        self,
        item_context_text: str,
        history: list[dict[str, str]],
        user_message: str,
        images: list[ImageAttachment] | None = None,
        item_id: str | None = None,
        *,
        quality_audit: dict | None = None,
    ) -> tuple[str, bool]:
        studio = await self.settings_service.get_prompt_studio()
        focus = extract_focus_keywords(user_note=user_message)
        context, _ = compress_for_llm(item_context_text, max_chars=18000, focus_keywords=focus)
        if quality_audit:
            warning = {
                k: quality_audit[k] for k in (
                    "quality_level", "signal_score", "verdict_reason", "safety_warning", "red_flags",
                    "critical_counterpoints", "evidence_scope", "blind_spots", "ad_promo_likelihood",
                ) if quality_audit.get(k)
            }
            if warning:
                context = "【AI 鉴真提醒】" + json.dumps(warning, ensure_ascii=False) + "\n\n" + context
        attachments = list(images or [])
        llm_cfg = await self.settings_service.get_llm_config()
        has_vision_key = bool(((llm_cfg.get("vision") or {}).get("api_key") or "").strip())
        use_vision = bool(attachments) and has_vision_key

        def _build_messages(with_imgs: bool) -> list[dict[str, Any]]:
            system_prompt = prompt_builder.build_item_chat_system(
                has_images=with_imgs, user_profile=studio.user_profile,
            )
            if quality_audit:
                system_prompt += "\n如鉴真提醒包含风险、证据缺口或安全警告，回答时明确提示相关限制。"
            ctx_content = _image_content(context, attachments if with_imgs else [])
            msgs: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": ctx_content},
                {"role": "assistant", "content": "请围绕已提供的材料追问。"},
            ]
            for h in history[-16:]:
                role = h.get("role")
                content = str(h.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    msgs.append({"role": role, "content": content})
            msgs.append({"role": "user", "content": user_message.strip()})
            return msgs

        if use_vision:
            try:
                reply = await self._chat_complete(
                    slot="vision",
                    messages=_build_messages(True),
                    prefer_json=False,
                    temperature=0.35,
                    operation="item_chat",
                    item_id=item_id,
                )
                return _chat_answer(reply), True
            except Exception as exc:
                if self._is_vision_rejected_error(exc):
                    logger.warning("Vision chat rejected images (%s), using text", type(exc).__name__)
                else:
                    raise

        reply = await self._chat_complete(
            slot="text",
            messages=_build_messages(False),
            prefer_json=False,
            temperature=0.35,
            operation="item_chat",
            item_id=item_id,
        )
        return _chat_answer(reply), False

    async def chat_with_kb(
        self,
        question: str,
        context_items: list[dict[str, Any]],
        history: list[dict[str, str]],
    ) -> str:
        """Synthesize a cross-item answer from multiple retrieved knowledge-base items."""
        studio = await self.settings_service.get_prompt_studio()
        system_prompt = prompt_builder.build_kb_chat_system(user_profile=studio.user_profile)
        focus = extract_focus_keywords(user_note=question)
        ctx_blocks: list[str] = []
        for idx, it in enumerate(context_items, start=1):
            block = [
                f"=== [{idx}] {it.get('title', '未命名')} "
                f"({it.get('source_type', '')} | {it.get('category', '')}) ===",
            ]
            q_lvl = it.get("quality_level")
            if q_lvl in ("low", "caution"):
                warn_tag = "存疑/高风险" if q_lvl == "caution" else "低质/疑似软广"
                reason = it.get("verdict_reason") or "请审慎参考"
                block.append(f"⚠️ AI 鉴真提醒：该资料被标记为【{warn_tag}】（{reason}），引用时务必向用户提示风险。")
            if it.get("user_note"):
                block.append(f"用户备注：{it['user_note']}")
            if it.get("summary_text"):
                block.append(f"摘要：{it['summary_text'][:1500]}")
            if it.get("raw_content"):
                excerpt, _ = compress_for_llm(
                    str(it["raw_content"]), max_chars=3500, focus_keywords=focus,
                    source_type=str(it.get("source_type") or ""),
                )
                block.append(f"原文/字幕精华：{excerpt}")
            ctx_blocks.append("\n".join(block))

        context_text = (
            "以下是本次从用户情报库召回的相关收藏资料：\n\n" + "\n\n".join(ctx_blocks)
            if ctx_blocks
            else "（当前情报库暂无与该问题直接匹配的历史收藏，请基于通用知识回答并提醒用户。）"
        )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": context_text},
            {"role": "assistant", "content": "已阅读召回的相关收藏资料，请问你想了解什么？"},
        ]
        for h in history[-12:]:
            role = h.get("role")
            content = str(h.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": question.strip()})

        reply = await self._chat_complete(
            slot="text",
            messages=messages,
            prefer_json=False,
            temperature=0.3,
            operation="kb_chat",
        )
        return _chat_answer(reply)

    async def generate_dossier(
        self,
        topic: str,
        context_items: list[dict[str, Any]],
        *,
        dossier_mode: str = "decision",
        custom_criteria: str = "",
    ) -> dict[str, Any]:
        # The shared builder displays titles alongside their citation numbers.
        dated_items = []
        for item in context_items:
            entry = dict(item)
            created = item.get("created_at")
            if created:
                stamp = str(created)[:10]
                entry["title"] = f"{item.get('title') or '未命名'} | 收藏日期:{stamp}"
            dated_items.append(entry)
        system, user = prompt_builder.build_dossier_messages(
            topic=topic,
            context_items=dated_items,
            dossier_mode=dossier_mode,
            custom_criteria=custom_criteria,
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        raw = await self._chat_complete(
            slot="text",
            messages=messages,
            prefer_json=True,
            temperature=0.2,
            operation="dossier",
            max_tokens=_MAX_TOKENS["dossier"],
        )
        return _extract_json_object(raw)
