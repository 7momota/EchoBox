from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_FIXED_TZ_FALLBACKS: dict[str, tzinfo] = {
    "asia/shanghai": timezone(timedelta(hours=8)),
    "asia/chongqing": timezone(timedelta(hours=8)),
    "asia/hong_kong": timezone(timedelta(hours=8)),
    "asia/taipei": timezone(timedelta(hours=8)),
    "asia/singapore": timezone(timedelta(hours=8)),
    "asia/tokyo": timezone(timedelta(hours=9)),
    "asia/seoul": timezone(timedelta(hours=9)),
    "utc": timezone.utc,
    "etc/utc": timezone.utc,
    "gmt": timezone.utc,
}

_WEEKDAY_MAP: dict[str, int] = {
    "一": 0,
    "1": 0,
    "二": 1,
    "2": 1,
    "三": 2,
    "3": 2,
    "四": 3,
    "4": 3,
    "五": 4,
    "5": 4,
    "六": 5,
    "6": 5,
    "日": 6,
    "天": 6,
    "7": 6,
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_STRICT_ISO_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})\s*$")
_EXPLICIT_YMD_RE = re.compile(r"(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?(?!\d)")
_EXPLICIT_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号](?!\d)")
_EXPLICIT_CN_MD_RE = re.compile(r"([一二三四五六七八九十]{1,3})\s*月\s*([一二三四五六七八九十]{1,3})\s*[日号]")

_DAYS_AFTER_ARABIC_RE = re.compile(r"(?<!\d)(\d{1,3})\s*(?:天|日)\s*(?:后|之后|以后|内)")
_DAYS_AFTER_CN_RE = re.compile(r"([一二两三四五六七八九十]{1,3})\s*(?:天|日)\s*(?:后|之后|以后)")
_DAYS_AFTER_EN_RE = re.compile(r"\bin\s+(\d{1,3})\s+days?\b", re.IGNORECASE)

_NEXT_NEXT_WEEK_ZH_RE = re.compile(r"下下(?:周|星期|礼拜)\s*([一二三四五六日天1-7])")
_NEXT_WEEK_ZH_RE = re.compile(r"下(?:周|星期|礼拜)\s*([一二三四五六日天1-7])")
_THIS_WEEK_ZH_RE = re.compile(r"(?:本|这)(?:周|星期|礼拜)\s*([一二三四五六日天1-7])")
_BARE_WEEK_ZH_RE = re.compile(r"(?<![上下本这])(?:周|星期|礼拜)\s*([一二三四五六日天1-7])")

_NEXT_WEEK_EN_RE = re.compile(
    r"\bnext\s+(monday|mon|tuesday|tues?|wednesday|wed|thursday|thurs?|friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)
_THIS_WEEK_EN_RE = re.compile(
    r"\bthis\s+(monday|mon|tuesday|tues?|wednesday|wed|thursday|thurs?|friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)

_TODAY_RE = re.compile(r"(?:今天|今日|今晚|今早|今晨|今夜|当天|today)", re.IGNORECASE)
_TOMORROW_RE = re.compile(r"(?:明天|明日|明早|明晚|明晨|tomorrow)", re.IGNORECASE)
_DAY_AFTER_TOMORROW_RE = re.compile(r"后天")
_TWO_DAYS_AFTER_TOMORROW_RE = re.compile(r"大后天")

_NEXT_MONTH_END_RE = re.compile(r"下个?月底")
_THIS_MONTH_END_RE = re.compile(r"(?:本|这个)?月底")

_VAGUE_RANGE_RE = re.compile(
    r"(?:下个?月初|下月初|月初|上旬|中旬|下旬|过几天|过两天|这几天|近期|有空|抽空|以后|改天|择日|待定|(?<![一二三四五六日天])周末|someday|later|soon)",
    re.IGNORECASE,
)

_CANCEL_COMPLETED_RE = re.compile(
    r"(?:先不买|不买了|暂不买|暂不购买|不再买|不用买|先不[做去发要办]|别[做买发去办]了?|"
    r"不用[做去发办]了?|无需再|算了|作废|已取消|取消了|取消采购|取消购买|取消计划|"
    r"已完成|已经完成|已处理|已经处理|已解决|已经解决|已发送|已发给|已经发|已经买|搞定了|做完了|办妥了)"
)
_ACTION_CANCEL_OBJECT_RE = re.compile(
    r"^(?:去|记得|务必|需要|帮我)?取消(?:订阅|自动续费|续费|会员|订单|预约|预定|关注|绑定|授权|套餐|扣费)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[。！？；;!\?\n,，]+")
_TITLE_STOPWORDS = frozenset(
    "请把将给和与在的了要需得去做到一下个这那我你他她它安排联系确认购买发送处理提交查看跟进完成提醒计划准备"
)


def resolve_timezone(tz_name: str = "Asia/Shanghai") -> tzinfo:
    """Resolve IANA timezone with safe Windows fallback when tzdata is absent."""
    cleaned = (tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return _FIXED_TZ_FALLBACKS.get(cleaned.lower(), timezone(timedelta(hours=8)))


def parse_anchor_datetime(raw: datetime | str | None, tz_name: str = "Asia/Shanghai") -> datetime:
    """Normalize an optional datetime or ISO timestamp into the target timezone."""
    tz = resolve_timezone(tz_name)
    if raw is None:
        return datetime.now(tz)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return datetime.now(tz)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return datetime.now(tz)
    else:
        dt = raw
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _safe_calendar_date(year: int, month: int, day: int) -> date | None:
    if year < 1970 or year > 2100 or month < 1 or month > 12:
        return None
    _, max_day = calendar.monthrange(year, month)
    if day < 1 or day > max_day:
        return None
    return date(year, month, day)


def _parse_strict_iso_date(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    m = _STRICT_ISO_RE.match(value)
    if not m:
        return None
    d = _safe_calendar_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return d.isoformat() if d is not None else None


def _parse_cn_number(token: str) -> int | None:
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token in _CN_DIGITS:
        return _CN_DIGITS[token]
    if token == "十":
        return 10
    if "十" in token:
        parts = token.split("十", 1)
        left, right = parts[0], parts[1]
        tens = 1 if not left else _CN_DIGITS.get(left)
        ones = 0 if not right else _CN_DIGITS.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    return None


def _month_end(year: int, month: int) -> date:
    _, last_day = calendar.monthrange(year, month)
    return date(year, month, last_day)


def build_temporal_anchor(
    anchor_dt: datetime | None = None,
    tz_name: str = "Asia/Shanghai",
) -> tuple[date, str]:
    """Return (local_anchor_date, compact_7day_lookup_anchor_text) for deterministic prompt grounding."""
    local_dt = parse_anchor_datetime(anchor_dt, tz_name=tz_name)
    anchor = local_dt.date()
    tz_label = (tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    week_monday = anchor - timedelta(days=anchor.weekday())
    next_monday = week_monday + timedelta(days=7)

    segments: list[str] = [
        f"今日={anchor.isoformat()}（{_WEEKDAY_ZH[anchor.weekday()]}）",
        f"明日={(anchor + timedelta(days=1)).isoformat()}（{_WEEKDAY_ZH[(anchor.weekday() + 1) % 7]}）",
        f"后天={(anchor + timedelta(days=2)).isoformat()}（{_WEEKDAY_ZH[(anchor.weekday() + 2) % 7]}）",
        f"大后天={(anchor + timedelta(days=3)).isoformat()}（{_WEEKDAY_ZH[(anchor.weekday() + 3) % 7]}）",
    ]
    # Include remaining days of current week (at least 本周六/本周日)
    for wd in range(anchor.weekday() + 1, 7):
        day_d = week_monday + timedelta(days=wd)
        segments.append(f"本{_WEEKDAY_ZH[wd]}={day_d.isoformat()}")
    if anchor.weekday() == 6:
        segments.append(f"本周日={anchor.isoformat()}")

    # Next week Mon..Sun
    for wd in range(5):
        day_d = next_monday + timedelta(days=wd)
        segments.append(f"下{_WEEKDAY_ZH[wd]}={day_d.isoformat()}")
    segments.append(f"本月底={_month_end(anchor.year, anchor.month).isoformat()}")

    anchor_text = f"时间锚点（时区 {tz_label}）：" + "｜".join(segments)
    return anchor, anchor_text


def _resolve_explicit_date(text: str, anchor: date) -> tuple[bool, str | None]:
    """Check for explicit calendar dates (YYYY-MM-DD / YYYY年M月D日 / M月D日).

    Returns (matched_explicit_pattern, resolved_iso_or_none).
    When an invalid calendar date like 2026-02-30 is matched, returns (True, None)
    so callers do NOT fall through to relative heuristics.
    """
    m_ymd = _EXPLICIT_YMD_RE.search(text)
    if m_ymd:
        d = _safe_calendar_date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        return True, (d.isoformat() if d is not None else None)

    m_md = _EXPLICIT_MD_RE.search(text)
    month_val: int | None = None
    day_val: int | None = None
    if m_md:
        month_val = int(m_md.group(1))
        day_val = int(m_md.group(2))
    else:
        m_cn_md = _EXPLICIT_CN_MD_RE.search(text)
        if m_cn_md:
            month_val = _parse_cn_number(m_cn_md.group(1))
            day_val = _parse_cn_number(m_cn_md.group(2))

    if month_val is not None and day_val is not None:
        cand = _safe_calendar_date(anchor.year, month_val, day_val)
        if cand is None:
            # Handle Feb 29 when rolling forward into an upcoming leap year
            if month_val == 2 and day_val == 29:
                next_cand = _safe_calendar_date(anchor.year + 1, 2, 29)
                if next_cand is not None and anchor.month >= 11:
                    return True, next_cand.isoformat()
            return True, None
        if (anchor - cand).days > 60:
            rolled = _safe_calendar_date(anchor.year + 1, month_val, day_val)
            return True, (rolled.isoformat() if rolled is not None else None)
        return True, cand.isoformat()

    return False, None


def _resolve_relative_only(text: str, anchor: date) -> str | None:
    """Resolve purely relative Chinese/English expressions against anchor."""
    # 1. Exact day offsets (check longest phrases first: 大后天 before 后天)
    if _TWO_DAYS_AFTER_TOMORROW_RE.search(text):
        return (anchor + timedelta(days=3)).isoformat()
    if _DAY_AFTER_TOMORROW_RE.search(text):
        return (anchor + timedelta(days=2)).isoformat()
    if _TOMORROW_RE.search(text):
        return (anchor + timedelta(days=1)).isoformat()
    if _TODAY_RE.search(text):
        return anchor.isoformat()

    # 2. N days later (Arabic / Chinese / English)
    m_ar = _DAYS_AFTER_ARABIC_RE.search(text)
    if m_ar:
        n = int(m_ar.group(1))
        if 0 <= n <= 365:
            return (anchor + timedelta(days=n)).isoformat()
    m_cn = _DAYS_AFTER_CN_RE.search(text)
    if m_cn:
        n = _parse_cn_number(m_cn.group(1))
        if n is not None and 0 <= n <= 99:
            return (anchor + timedelta(days=n)).isoformat()
    m_en = _DAYS_AFTER_EN_RE.search(text)
    if m_en:
        n = int(m_en.group(1))
        if 0 <= n <= 365:
            return (anchor + timedelta(days=n)).isoformat()

    # 3. Week-based expressions
    week_monday = anchor - timedelta(days=anchor.weekday())

    m_nnw = _NEXT_NEXT_WEEK_ZH_RE.search(text)
    if m_nnw:
        wd = _WEEKDAY_MAP[m_nnw.group(1)]
        return (week_monday + timedelta(days=14 + wd)).isoformat()

    m_nw = _NEXT_WEEK_ZH_RE.search(text)
    if m_nw:
        wd = _WEEKDAY_MAP[m_nw.group(1)]
        return (week_monday + timedelta(days=7 + wd)).isoformat()

    m_nw_en = _NEXT_WEEK_EN_RE.search(text)
    if m_nw_en:
        wd = _WEEKDAY_MAP[m_nw_en.group(1).lower()]
        return (week_monday + timedelta(days=7 + wd)).isoformat()

    m_tw = _THIS_WEEK_ZH_RE.search(text)
    if m_tw:
        wd = _WEEKDAY_MAP[m_tw.group(1)]
        return (week_monday + timedelta(days=wd)).isoformat()

    m_tw_en = _THIS_WEEK_EN_RE.search(text)
    if m_tw_en:
        wd = _WEEKDAY_MAP[m_tw_en.group(1).lower()]
        return (week_monday + timedelta(days=wd)).isoformat()

    m_bw = _BARE_WEEK_ZH_RE.search(text)
    if m_bw:
        wd = _WEEKDAY_MAP[m_bw.group(1)]
        offset = wd if wd >= anchor.weekday() else 7 + wd
        return (week_monday + timedelta(days=offset)).isoformat()

    # 4. Month-end expressions (explicitly exclude 月初 / 上中下旬)
    if _NEXT_MONTH_END_RE.search(text):
        ny = anchor.year + (1 if anchor.month == 12 else 0)
        nm = 1 if anchor.month == 12 else anchor.month + 1
        return _month_end(ny, nm).isoformat()
    if _THIS_MONTH_END_RE.search(text) and "上月底" not in text and "上个月底" not in text:
        return _month_end(anchor.year, anchor.month).isoformat()

    return None


def resolve_relative_date(hint: str | None, anchor: date) -> str | None:
    """Deterministically resolve Chinese/English explicit or relative dates against anchor.

    Returns canonical YYYY-MM-DD or None for vague ranges / invalid calendar dates.
    """
    if not hint or not isinstance(hint, str):
        return None
    text = hint.strip()
    if not text:
        return None

    matched_explicit, explicit_iso = _resolve_explicit_date(text, anchor)
    if matched_explicit:
        return explicit_iso

    rel_iso = _resolve_relative_only(text, anchor)
    if rel_iso is not None:
        return rel_iso

    return None


def validate_and_normalize_todo_date(
    due_date: str | None,
    due_hint: str | None,
    anchor: date,
    *,
    allow_relative: bool = True,
) -> str | None:
    """Validate LLM-produced due_date and deterministically reconcile with due_hint."""
    valid_due = _parse_strict_iso_date(due_date)
    hint_text = (due_hint or "").strip()

    if hint_text:
        matched_explicit, explicit_iso = _resolve_explicit_date(hint_text, anchor)
        if matched_explicit:
            return explicit_iso

        rel_iso = _resolve_relative_only(hint_text, anchor)
        if rel_iso is not None:
            return rel_iso if allow_relative else None

        # If hint is explicitly a vague range ("下个月初" / "周末" / "有空看看"),
        # discard any fabricated due_date from the model.
        if _VAGUE_RANGE_RE.search(hint_text):
            return None

    return valid_due


def _extract_content_terms(text: str) -> set[str]:
    """Extract informative tokens/2-grams for clause-level subject overlap checking."""
    terms: set[str] = set()
    # English/numeric tokens
    for tok in re.findall(r"[A-Za-z0-9_]{2,}", text.lower()):
        terms.add(tok)
    # Chinese character runs (filter stopwords)
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        filtered = "".join(ch for ch in run if ch not in _TITLE_STOPWORDS)
        if len(filtered) >= 2:
            for i in range(len(filtered) - 1):
                terms.add(filtered[i : i + 2])
    return terms


def is_cancelled_or_completed_todo(title: str, source_snippet: str = "") -> bool:
    """Detect explicitly cancelled or already-completed tasks while avoiding active '取消订阅' false hits."""
    clean_title = (title or "").strip()
    if not clean_title:
        return False

    # Active tasks like "取消自动续费" / "取消会员" are legitimate todos to execute!
    if _ACTION_CANCEL_OBJECT_RE.match(clean_title) and not re.search(
        r"(?:已取消|取消了|已完成|已经处理|不用|算了|先不)", clean_title
    ):
        return False

    if _CANCEL_COMPLETED_RE.search(clean_title):
        return True

    snippet = (source_snippet or "").strip()
    if not snippet or not _CANCEL_COMPLETED_RE.search(snippet):
        return False

    title_terms = _extract_content_terms(clean_title)
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(snippet) if c.strip()]
    if not clauses:
        return False

    # Short single-clause cancellation snippet directly describing the task
    if len(clauses) == 1 and len(clauses[0]) <= 40 and _CANCEL_COMPLETED_RE.search(clauses[0]):
        if not title_terms:
            return True
        clause_terms = _extract_content_terms(clauses[0])
        return bool(title_terms & clause_terms)

    # Multi-clause snippet: require cancellation marker in the SAME clause that mentions the task's subject
    for clause in clauses:
        if not _CANCEL_COMPLETED_RE.search(clause):
            continue
        if _ACTION_CANCEL_OBJECT_RE.match(clause):
            continue
        clause_terms = _extract_content_terms(clause)
        if title_terms & clause_terms:
            return True
    return False
