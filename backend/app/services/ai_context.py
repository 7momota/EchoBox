from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

ContentKind = Literal[
    "memo",
    "chat",
    "wechat_article",
    "article",
    "technical_doc",
    "research",
    "contract",
    "notice",
    "tutorial",
    "review",
    "video",
    "screenshot",
    "voice_memo",
    "meeting",
    "release_notes",
    "unknown",
]

# ==============================================================================
# Deterministic Content-Kind Classification (Zero LLM)
# ==============================================================================

_CHAT_LINE_PATTERNS = (
    re.compile(r"^.{1,24}\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}"),
    re.compile(r"^.{1,24}\s+\d{1,2}:\d{2}(?::\d{2})?$"),
    re.compile(r"^\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*[\u4e00-\u9fffA-Za-z0-9_\-]{1,20}\s*[:：]\s*.+"),
    re.compile(r"^[\u4e00-\u9fffA-Za-z0-9_\-]{1,16}\s*[:：]\s*.{2,}"),
)

_MEETING_MARKERS = ("会议纪要", "参会", "议程", "决议", "行动项", "action items", "minutes", "同步会", "周会")
_RELEASE_MARKERS = (
    "release notes",
    "changelog",
    "更新日志",
    "版本更新",
    "发版说明",
    "breaking changes",
    "what's changed",
)
_VERSION_RE = re.compile(r"\bv?\d+\.\d+(?:\.\d+)?\b", re.IGNORECASE)
_RESEARCH_MARKERS = (
    "abstract",
    "摘要",
    "introduction",
    "methodology",
    "experiments",
    "references",
    "参考文献",
    "arxiv",
    "doi:",
    "et al.",
    "样本量",
    "对照组",
    "显著性",
    "表 1",
    "table 1",
)
_CONTRACT_MARKERS = ("甲方", "乙方", "违约责任", "合同期限", "保密协议", "服务协议", "付款方式", "争议解决", "签署日期")
_NOTICE_MARKERS = ("的通知", "截止时间", "截止日期", "提交材料", "报名截止", "联系人", "联系电话", "特此通知")
_TECH_DOC_MARKERS = (
    "installation",
    "quick start",
    "configuration",
    "api reference",
    "安装步骤",
    "快速开始",
    "环境变量",
    "配置说明",
    "命令行",
    "docker compose",
    "pip install",
    "npm install",
    "uv sync",
    "cargo ",
)
_REVIEW_MARKERS = ("评测", "测评", "实测", "横评", "对比", "体验报告", "避坑", "优缺点", "值不值得买", "benchmark")
_TUTORIAL_MARKERS = ("教程", "指南", "手把手", "保姆级", "实战", "步骤如下", "how to", "step-by-step", "walkthrough")


def _looks_like_chat_transcript(text: str) -> bool:
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:80]
    if len(lines) < 3:
        return False

    timestamp_hits = 0
    speaker_prefixes: set[str] = set()
    speaker_lines = 0

    for ln in lines:
        if (
            _CHAT_LINE_PATTERNS[0].match(ln)
            or _CHAT_LINE_PATTERNS[1].match(ln)
            or _CHAT_LINE_PATTERNS[2].match(ln)
        ):
            timestamp_hits += 1
        elif _CHAT_LINE_PATTERNS[3].match(ln):
            prefix = re.split(r"[:：]", ln, maxsplit=1)[0].strip()
            # Exclude metadata headers like "来源：" / "链接：" / "标题：" / "https:"
            if prefix.lower() not in {"http", "https", "来源", "链接", "标题", "作者", "时间", "标签", "分类", "备注", "摘要"}:
                speaker_prefixes.add(prefix)
                speaker_lines += 1

    if timestamp_hits >= 3:
        return True
    if speaker_lines >= 4 and len(speaker_prefixes) >= 2:
        return True
    return False


def detect_content_kind(
    source_type: str,
    title: str = "",
    content: str = "",
    meta: dict[str, Any] | None = None,
) -> str:
    """Zero-LLM deterministic content-kind classifier using metadata and structural signals."""
    st = (source_type or "text").strip().lower()
    m = meta or {}
    title_l = (title or "").strip().lower()
    head_sample = (content or "")[:4000]
    head_l = head_sample.lower()
    combined_l = f"{title_l}\n{head_l}"

    # 1. High-precision metadata signals
    url_hint = str(m.get("canonical_url") or m.get("url") or m.get("raw_url") or "").lower()
    if m.get("is_wechat_mp") or "mp.weixin.qq.com" in url_hint:
        return "wechat_article"

    zip_mode = str(m.get("zip_mode") or "chat_text").lower()
    if m.get("from_wechat_zip") and zip_mode in ("chat_text", "chat", ""):
        return "meeting" if sum(1 for k in _MEETING_MARKERS if k in combined_l) >= 2 else "chat"

    if str(m.get("kf_msgtype") or "").lower() == "merged_msg" and not m.get("is_wechat_mp"):
        return "meeting" if sum(1 for k in _MEETING_MARKERS if k in combined_l) >= 2 else "chat"

    if str(m.get("feed_type") or "").lower() == "github_releases" or "/releases/" in url_hint:
        return "release_notes"

    # 2. Direct media source types
    if st == "image":
        return "screenshot"
    if st == "voice":
        if sum(1 for k in _MEETING_MARKERS if k in combined_l) >= 2:
            return "meeting"
        return "voice_memo"

    # 3. Structural & genre classification
    if any(k in title_l for k in _RELEASE_MARKERS) or (
        any(k in head_l[:800] for k in _RELEASE_MARKERS) and _VERSION_RE.search(title_l + " " + head_l[:600])
    ):
        return "release_notes"

    if st in ("text", "document", "web") and _looks_like_chat_transcript(content):
        if sum(1 for k in _MEETING_MARKERS if k in combined_l) >= 2:
            return "meeting"
        return "chat"

    if sum(1 for k in _MEETING_MARKERS if k in combined_l) >= 2 and st in ("text", "document"):
        return "meeting"

    if sum(1 for k in _CONTRACT_MARKERS if k in combined_l) >= 2:
        return "contract"

    if sum(1 for k in _RESEARCH_MARKERS if k in combined_l) >= 3:
        return "research"

    if sum(1 for k in _NOTICE_MARKERS if k in combined_l) >= 2 and st in ("document", "text", "web"):
        return "notice"

    has_code_fence = "```" in head_sample
    tech_hits = sum(1 for k in _TECH_DOC_MARKERS if k in combined_l)
    if st == "github":
        return "technical_doc"
    if (has_code_fence and tech_hits >= 1) or tech_hits >= 3:
        return "technical_doc"

    if st in ("bilibili", "youtube", "douyin"):
        return "video"

    if (
        sum(1 for k in _REVIEW_MARKERS if k in title_l) >= 1
        or sum(1 for k in _REVIEW_MARKERS if k in head_l[:1200]) >= 2
    ):
        return "review"

    if sum(1 for k in _TUTORIAL_MARKERS if k in title_l) >= 1:
        return "tutorial"

    if st == "text":
        return "memo" if len((content or "").strip()) <= 600 else "article"

    if st in ("web", "zhihu", "heybox", "xiaohongshu", "x", "document"):
        return "article"

    return "unknown"


# ==============================================================================
# Focus Keyword Extraction & Token Estimation
# ==============================================================================

_FOCUS_SPLIT_RE = re.compile(r"[\s,，、;；。！？!?:：/\\|（）()\[\]【】《》\"'“”‘’]+")
_FOCUS_CONNECTOR_RE = re.compile(
    r"(?:重点关注|重点提取|重点分析|重点看|帮我看看|帮我提取|帮我分析|"
    r"请提取|请关注|关注一下|看看|以及|并且|还有|或者|和|与|及|跟|的|了)"
)
_FOCUS_STOPWORDS = frozenset({
    "重点", "关注", "提取", "分析", "总结", "整理", "一下", "这个", "那个", "内容",
    "文章", "视频", "是否", "如何", "怎么", "什么", "哪些", "可以", "需要", "有没有",
    "focus", "check", "summary", "about", "with", "from", "that", "this", "the", "and", "for",
})


def extract_focus_keywords(
    user_note: str = "",
    directive: dict[str, Any] | None = None,
) -> list[str]:
    """Extract compact, high-signal focus keywords from user_note and directive metadata."""
    sources: list[str] = []
    if user_note and user_note.strip():
        sources.append(user_note.strip())
    if isinstance(directive, dict):
        for key in ("instruction", "collection_hint", "remind_hint"):
            val = str(directive.get(key) or "").strip()
            if val:
                sources.append(val)

    if not sources:
        return []

    keywords: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        t = term.strip()
        low = t.lower()
        if len(t) < 2 or len(t) > 24 or low in _FOCUS_STOPWORDS or low in seen:
            return
        seen.add(low)
        keywords.append(t)

    for src in sources:
        for chunk in _FOCUS_SPLIT_RE.split(src):
            if not chunk or chunk.startswith("http"):
                continue
            # Preserve English/numeric technical tokens first
            for en in re.findall(r"[A-Za-z][A-Za-z0-9._\-]{1,23}|\d+(?:\.\d+)?[A-Za-z%]+", chunk):
                _add(en)
            # Split Chinese phrases by connectors
            for part in _FOCUS_CONNECTOR_RE.split(chunk):
                clean = part.strip()
                if not clean:
                    continue
                if len(clean) <= 10:
                    _add(clean)
                else:
                    # Extract Chinese runs and compact windows
                    for run in re.findall(r"[\u4e00-\u9fff]{2,}", clean):
                        if len(run) <= 8:
                            _add(run)
                        else:
                            for i in range(0, len(run) - 1, 4):
                                seg = run[i : i + 4]
                                if len(seg) >= 2:
                                    _add(seg)
            if len(keywords) >= 20:
                return keywords[:20]

    return keywords[:20]


def estimate_tokens(text: str) -> int:
    """Zero-dependency heuristic token estimator for mixed Chinese/English/code text."""
    if not text:
        return 0
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]", text))
    other_chars = len(text) - cjk_chars
    # Roughly ~0.65 token per CJK char + ~0.28 token per ASCII/Latin char
    return max(1, int(cjk_chars * 0.65 + other_chars * 0.28))


# ==============================================================================
# Signal-Preserving Structural Context Compressor (10% / 55% / 20% / 15%)
# ==============================================================================

_COMMENT_SECTION_RE = re.compile(
    r"(?:^|\n)(?=(?:【(?:评论区热评|热门评论|精选评论|评论区|UP主置顶评论|热评)】|#{1,3}\s*评论区|---+\s*评论))",
    re.MULTILINE,
)
_TIMESTAMP_LINE_RE = re.compile(r"^\s*\[?\d{1,2}:\d{2}(?::\d{2})?\]?(?:\s|$)")
_HEADING_LINE_RE = re.compile(
    r"^(?:#{1,6}\s+\S|【[^】]{1,40}】|[一二三四五六七八九十]+[、.．]\s*\S|\d{1,2}[、.．]\s+\S)"
)
_TABLE_ROW_RE = re.compile(r"^\s*\|.+\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")

_CONCLUSION_RE = re.compile(
    r"(?:结论|总结|核心观点|最终决定|最终方案|决定|建议|推荐|核心发现|要点|综上所述|tl;dr|takeaway|conclusion|verdict|decision)",
    re.IGNORECASE,
)
_DEADLINE_TODO_RE = re.compile(
    r"(?:截止|之前|提醒|明天|后天|下周|本周|月底|待办|计划|承诺|务必|必须|跟进|deadline|due\b|todo\b|action item)",
    re.IGNORECASE,
)
_NUMBER_UNIT_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:%|‰|元|块|万|亿|美元|美金|\$|¥|€|GB|MB|KB|TB|"
    r"ms|秒|分钟|小时|天|月|年|fps|Hz|GHz|MHz|W|mAh|mm|cm|kg|g|倍|折|人|例|篇|条)"
    r"|\bv\d+\.\d+(?:\.\d+)?\b)",
    re.IGNORECASE,
)
_CAVEAT_ERRATA_RE = re.compile(
    r"(?:但是|不过|然而|注意|缺点|短板|局限|限制|风险|避坑|勘误|更正|修正|例外|前提|适用条件|"
    r"警告|不适合|失效|caveat|limitation|warning|errata|however|update:|note:)",
    re.IGNORECASE,
)
_QUOTE_RE = re.compile(r"(?:^>\s+\S|「[^」]{6,}」|“[^”]{6,}”)")
_FLUFF_PROMO_RE = re.compile(
    r"(?:一键三连|点赞收藏|点赞关注|关注公众号|扫码进群|加微信|点击在看|欢迎转发|转发抽奖|领券下单|点击下方链接|"
    r"左下角链接|评论区扣|私信领取|like and subscribe|subscribe to|sponsored by|affiliate link|广告推广)",
    re.IGNORECASE,
)
_NUM_SIGNATURE_RE = re.compile(r"\d+(?:\.\d+)?%?")


@dataclass
class _Block:
    index: int
    kind: str  # "code" | "table" | "timestamp" | "heading" | "paragraph"
    text: str
    score: float = 0.0
    focus_hits: int = 0


def _split_long_paragraph(text: str, target_len: int = 500) -> list[str]:
    if len(text) <= target_len + 150:
        return [text]
    sentences = re.split(r"(?<=[。！？!?；;\n])", text)
    chunks: list[str] = []
    buf = ""
    for sent in sentences:
        if not sent:
            continue
        if buf and len(buf) + len(sent) > target_len:
            chunks.append(buf.strip())
            buf = sent
        else:
            buf += sent
    if buf.strip():
        chunks.append(buf.strip())
    # Hard split if single sentence has no Chinese/English punctuation
    final: list[str] = []
    for ch in chunks:
        if len(ch) <= target_len + 250:
            final.append(ch)
        else:
            for start in range(0, len(ch), target_len):
                final.append(ch[start : start + target_len])
    return final


def _trim_code_block(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    lines = text.splitlines()
    if len(lines) <= 4:
        return text[:max_len]
    open_fence = lines[0]
    close_fence = lines[-1] if lines[-1].strip().startswith("```") else "```"
    inner = lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]
    marker = "# ...省略部分代码..."
    avail = max(80, max_len - len(open_fence) - len(close_fence) - len(marker) - 4)
    head_budget = int(avail * 0.6)
    tail_budget = avail - head_budget

    head_lines: list[str] = []
    used = 0
    for ln in inner:
        if used + len(ln) + 1 > head_budget and head_lines:
            break
        head_lines.append(ln)
        used += len(ln) + 1

    tail_lines: list[str] = []
    used = 0
    for ln in reversed(inner[len(head_lines) :]):
        if used + len(ln) + 1 > tail_budget and tail_lines:
            break
        tail_lines.append(ln)
        used += len(ln) + 1
    tail_lines.reverse()

    return "\n".join([open_fence, *head_lines, marker, *tail_lines, close_fence])


def _trim_table_block(text: str, max_len: int) -> str:
    """Keep Markdown table header + separator intact while trimming excess middle rows."""
    if len(text) <= max_len:
        return text
    lines = text.splitlines()
    if len(lines) <= 3:
        return text[:max_len]
    header = lines[:2]
    body = lines[2:]
    header_str = "\n".join(header)
    marker = "| ...省略部分表格行... |"
    avail = max(80, max_len - len(header_str) - len(marker) - 4)
    head_budget = int(avail * 0.6)
    tail_budget = avail - head_budget

    kept_head: list[str] = []
    used = 0
    for row in body:
        if used + len(row) + 1 > head_budget and kept_head:
            break
        kept_head.append(row)
        used += len(row) + 1

    kept_tail: list[str] = []
    used = 0
    for row in reversed(body[len(kept_head) :]):
        if used + len(row) + 1 > tail_budget and kept_tail:
            break
        kept_tail.append(row)
        used += len(row) + 1
    kept_tail.reverse()

    return "\n".join([*header, *kept_head, marker, *kept_tail])


def _segment_into_blocks(text: str, max_single_block: int) -> list[_Block]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[_Block] = []
    n = len(lines)
    i = 0

    def _push(kind: str, raw: str) -> None:
        cleaned = raw.strip()
        if not cleaned:
            return
        if kind == "code" and len(cleaned) > max_single_block:
            cleaned = _trim_code_block(cleaned, max_single_block)
        elif kind == "table" and len(cleaned) > max_single_block:
            cleaned = _trim_table_block(cleaned, max_single_block)
        blocks.append(_Block(index=len(blocks), kind=kind, text=cleaned))

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # 1. Fenced code block (atomic)
        if stripped.startswith("```"):
            code_lines = [line]
            i += 1
            while i < n:
                code_lines.append(lines[i])
                if lines[i].strip().startswith("```"):
                    i += 1
                    break
                i += 1
            _push("code", "\n".join(code_lines))
            continue

        # 2. Markdown pipe table (header + rows bound together)
        if _TABLE_ROW_RE.match(line) and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            tbl_lines = [line, lines[i + 1]]
            i += 2
            while i < n and _TABLE_ROW_RE.match(lines[i]):
                tbl_lines.append(lines[i])
                i += 1
            _push("table", "\n".join(tbl_lines))
            continue

        # 3. Timestamp transcript lines (keep [MM:SS] bound to its line, group into ~420 char blocks)
        if _TIMESTAMP_LINE_RE.match(line):
            ts_lines: list[str] = []
            ts_chars = 0
            while i < n and _TIMESTAMP_LINE_RE.match(lines[i]):
                cur = lines[i].strip()
                if ts_lines and ts_chars + len(cur) + 1 > 420:
                    _push("timestamp", "\n".join(ts_lines))
                    ts_lines = []
                    ts_chars = 0
                ts_lines.append(cur)
                ts_chars += len(cur) + 1
                i += 1
            if ts_lines:
                _push("timestamp", "\n".join(ts_lines))
            continue

        # 4. Standalone heading line
        if _HEADING_LINE_RE.match(stripped) and len(stripped) <= 90:
            _push("heading", stripped)
            i += 1
            continue

        # 5. Paragraph block (accumulate until blank line or structural delimiter)
        para_lines = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if (
                not nxt_s
                or nxt_s.startswith("```")
                or _TIMESTAMP_LINE_RE.match(nxt)
                or (_TABLE_ROW_RE.match(nxt) and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
                or (_HEADING_LINE_RE.match(nxt_s) and len(nxt_s) <= 90)
            ):
                break
            para_lines.append(nxt)
            i += 1
        para_text = "\n".join(para_lines).strip()
        for chunk in _split_long_paragraph(para_text, target_len=520):
            _push("paragraph", chunk)

    return blocks


def _char_bigrams(text: str) -> set[str]:
    compact = re.sub(r"[\s\W_]+", "", text.lower())
    if len(compact) < 4:
        return {compact} if compact else set()
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _score_blocks(blocks: list[_Block], focus_keywords: list[str]) -> None:
    lower_kw = [k.lower() for k in focus_keywords if k]
    seen_signatures: list[tuple[set[str], set[str]]] = []

    for blk in blocks:
        txt = blk.text
        low = txt.lower()
        score = 0.0

        # +8 per user focus keyword hit (capped at +24)
        hits = 0
        for kw in lower_kw:
            if kw in low:
                hits += 1
        blk.focus_hits = hits
        if hits:
            score += min(24.0, hits * 8.0)

        # +7 conclusions / decisions
        if _CONCLUSION_RE.search(txt):
            score += 7.0

        # +7 deadlines / task commitments
        if _DEADLINE_TODO_RE.search(txt):
            score += 7.0

        # +5 numbers / units / prices / versions / structured specs
        if _NUMBER_UNIT_RE.search(txt) or blk.kind in ("code", "table"):
            score += 5.0

        # +5 caveats / limitations / errata
        if _CAVEAT_ERRATA_RE.search(txt):
            score += 5.0

        # +3 headings / section anchors / quotes
        if blk.kind == "heading":
            score += 3.0
        elif blk.kind == "timestamp":
            score += 3.0
        if _QUOTE_RE.search(txt):
            score += 3.0

        # -5 promo / subscribe / follow-us fluff
        if _FLUFF_PROMO_RE.search(txt):
            score -= 5.0

        # -6 near-duplicate penalty (preserve blocks introducing distinct numbers!)
        if len(txt) >= 36 and blk.kind not in ("code", "table", "heading"):
            grams = _char_bigrams(txt)
            nums = set(_NUM_SIGNATURE_RE.findall(txt))
            if grams:
                for prev_grams, prev_nums in seen_signatures[-30:]:
                    union_len = len(grams | prev_grams)
                    if union_len == 0:
                        continue
                    jaccard = len(grams & prev_grams) / union_len
                    if jaccard >= 0.72:
                        # Do NOT drop if this block brings distinct numeric evidence
                        if not (nums - prev_nums):
                            score -= 6.0
                        break
                seen_signatures.append((grams, nums))

        blk.score = score


def _compress_single_section(
    text: str,
    max_chars: int,
    focus_keywords: list[str],
) -> tuple[str, dict[str, Any]]:
    orig_len = len(text)
    if orig_len <= max_chars:
        return text, {
            "truncated": False,
            "original_chars": orig_len,
            "kept_chars": orig_len,
            "compression_ratio": 1.0,
            "total_blocks": 1 if text else 0,
            "kept_blocks": 1 if text else 0,
            "head_kept": True,
            "tail_kept": True,
            "focus_hits": 0,
        }

    max_single = max(350, int(max_chars * 0.35))
    blocks = _segment_into_blocks(text, max_single_block=max_single)
    if not blocks:
        clipped = text[:max_chars]
        return clipped, {
            "truncated": True,
            "original_chars": orig_len,
            "kept_chars": len(clipped),
            "compression_ratio": round(len(clipped) / max(1, orig_len), 3),
            "total_blocks": 0,
            "kept_blocks": 0,
            "head_kept": True,
            "tail_kept": False,
            "focus_hits": 0,
        }

    _score_blocks(blocks, focus_keywords)

    # Reserve space for omission markers (~4%, min 80 chars, max 420 chars)
    marker_reserve = min(420, max(80, int(max_chars * 0.04)))
    budget = max(200, max_chars - marker_reserve)

    head_target = int(budget * 0.10)
    tail_target = int(budget * 0.15)
    anchor_target = int(budget * 0.20)

    selected: set[int] = set()
    used_chars = 0

    def _try_add(idx: int, limit: int | None = None) -> bool:
        nonlocal used_chars
        if idx in selected:
            return False
        cost = len(blocks[idx].text) + 2
        cap = budget if limit is None else min(budget, limit)
        if used_chars + cost > cap:
            return False
        selected.add(idx)
        used_chars += cost
        return True

    # Phase 1: ~10% Head (always guarantee first block fits)
    head_used = 0
    for idx in range(len(blocks)):
        cost = len(blocks[idx].text) + 2
        if not selected:
            if cost <= budget:
                selected.add(idx)
                used_chars += cost
                head_used += cost
            continue
        if head_used + cost <= head_target and used_chars + cost <= budget:
            selected.add(idx)
            used_chars += cost
            head_used += cost
        else:
            break

    # Phase 2: ~15% Tail (always preserve end conclusions / caveats / errata)
    tail_used = 0
    tail_selected_any = False
    for idx in range(len(blocks) - 1, -1, -1):
        if idx in selected:
            break
        cost = len(blocks[idx].text) + 2
        # Always include the last block (or last non-fluff block) if within budget
        if not tail_selected_any:
            if cost <= budget - used_chars:
                selected.add(idx)
                used_chars += cost
                tail_used += cost
                tail_selected_any = True
                if blocks[idx].score >= 0:
                    continue
                # If very last block was pure promo fluff, keep pulling one more real tail block
                continue
            break
        if tail_used + cost <= tail_target and used_chars + cost <= budget:
            selected.add(idx)
            used_chars += cost
            tail_used += cost
        else:
            break

    # Phase 3: ~20% Distributed section anchors across the middle span
    remaining_indices = [i for i in range(len(blocks)) if i not in selected]
    if remaining_indices and anchor_target > 0:
        num_buckets = min(6, max(2, len(remaining_indices) // 3))
        bucket_size = max(1, len(remaining_indices) // num_buckets)
        anchor_used = 0
        for b in range(num_buckets):
            start = b * bucket_size
            end = len(remaining_indices) if b == num_buckets - 1 else (b + 1) * bucket_size
            bucket_ids = remaining_indices[start:end]
            if not bucket_ids:
                continue
            # Prefer a heading or highest-scoring block in this section bucket
            best_idx = max(
                bucket_ids,
                key=lambda i: (1 if blocks[i].kind == "heading" else 0, blocks[i].score, -i),
            )
            cost = len(blocks[best_idx].text) + 2
            if anchor_used + cost <= anchor_target and used_chars + cost <= budget:
                selected.add(best_idx)
                used_chars += cost
                anchor_used += cost

    # Phase 4: ~55% (+ leftover budget) Highest-signal blocks
    candidates = [i for i in range(len(blocks)) if i not in selected]
    candidates.sort(key=lambda i: (blocks[i].score, -i), reverse=True)
    for idx in candidates:
        if blocks[idx].score <= -4.0 and used_chars >= int(budget * 0.6):
            continue
        _try_add(idx)

    # Restore exact original document order with concise omission markers
    ordered = sorted(selected)
    pieces: list[str] = []
    for pos, idx in enumerate(ordered):
        if pos > 0:
            prev_idx = ordered[pos - 1]
            if idx > prev_idx + 1:
                omitted_chars = sum(len(blocks[k].text) for k in range(prev_idx + 1, idx))
                if omitted_chars > 0:
                    pieces.append(f"[...省略约{omitted_chars}字次要内容...]")
        pieces.append(blocks[idx].text)

    if ordered and ordered[-1] < len(blocks) - 1:
        omitted_tail = sum(len(blocks[k].text) for k in range(ordered[-1] + 1, len(blocks)))
        if omitted_tail > 0:
            pieces.append(f"[...省略约{omitted_tail}字尾部次要内容...]")

    result = "\n\n".join(pieces)
    if len(result) > max_chars:
        # Rare edge case when omission markers exceeded reserve: drop lowest-priority middle blocks
        while len(result) > max_chars and len(ordered) > 2:
            drop_idx = min(ordered[1:-1], key=lambda i: (blocks[i].score, i))
            ordered.remove(drop_idx)
            pieces = []
            for pos, idx in enumerate(ordered):
                if pos > 0 and idx > ordered[pos - 1] + 1:
                    omitted_chars = sum(len(blocks[k].text) for k in range(ordered[pos - 1] + 1, idx))
                    pieces.append(f"[...省略约{omitted_chars}字次要内容...]")
                pieces.append(blocks[idx].text)
            result = "\n\n".join(pieces)
        if len(result) > max_chars:
            result = result[: max_chars - 12].rstrip() + "\n[...已截断...]"

    focus_hits = sum(blocks[i].focus_hits for i in ordered)
    return result, {
        "truncated": True,
        "original_chars": orig_len,
        "kept_chars": len(result),
        "compression_ratio": round(len(result) / max(1, orig_len), 3),
        "total_blocks": len(blocks),
        "kept_blocks": len(ordered),
        "head_kept": 0 in ordered,
        "tail_kept": (len(blocks) - 1) in ordered,
        "focus_hits": focus_hits,
    }


def compress_for_llm(
    content: str,
    *,
    max_chars: int = 12000,
    focus_keywords: list[str] | None = None,
    source_type: str = "",
) -> tuple[str, dict[str, Any]]:
    """Compress long content while preserving code, tables with headers, timestamps, head, and tail.

    Allocates ~10% head, ~55% top-signal blocks, ~20% distributed section anchors, and ~15% tail,
    with separate budget protection for comment sections when present.
    """
    raw = content or ""
    limit = max(400, int(max_chars))
    if len(raw) <= limit:
        return raw, {
            "truncated": False,
            "original_chars": len(raw),
            "kept_chars": len(raw),
            "compression_ratio": 1.0,
            "total_blocks": 1 if raw else 0,
            "kept_blocks": 1 if raw else 0,
            "head_kept": True,
            "tail_kept": True,
            "focus_hits": 0,
            "source_type": source_type,
        }

    kw = [k for k in (focus_keywords or []) if k]

    # Allocate dedicated budget to comments if a distinct comment section exists
    m_cmt = _COMMENT_SECTION_RE.search(raw)
    if m_cmt and m_cmt.start() > 400 and len(raw) - m_cmt.start() > 400:
        body_part = raw[: m_cmt.start()].rstrip()
        cmt_part = raw[m_cmt.start() :].lstrip()
        cmt_budget = min(len(cmt_part), max(1000, int(limit * 0.22)))
        body_budget = max(400, limit - cmt_budget - 4)

        body_out, body_meta = _compress_single_section(body_part, body_budget, kw)
        cmt_out, cmt_meta = _compress_single_section(cmt_part, cmt_budget, kw)
        combined = f"{body_out}\n\n{cmt_out}"
        return combined, {
            "truncated": bool(body_meta["truncated"] or cmt_meta["truncated"]),
            "original_chars": len(raw),
            "kept_chars": len(combined),
            "compression_ratio": round(len(combined) / max(1, len(raw)), 3),
            "total_blocks": body_meta["total_blocks"] + cmt_meta["total_blocks"],
            "kept_blocks": body_meta["kept_blocks"] + cmt_meta["kept_blocks"],
            "head_kept": body_meta["head_kept"],
            "tail_kept": body_meta["tail_kept"] or cmt_meta["tail_kept"],
            "focus_hits": body_meta["focus_hits"] + cmt_meta["focus_hits"],
            "comment_budget_split": True,
            "source_type": source_type,
        }

    out, meta = _compress_single_section(raw, limit, kw)
    meta["source_type"] = source_type
    return out, meta
