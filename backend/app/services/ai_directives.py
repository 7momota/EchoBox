from __future__ import annotations

import re
from typing import Any

# Pure reading lenses (not valid inside AiDirective.modifiers)
_PURE_LENSES = frozenset({"concise", "deep", "chat_minutes"})
# Modifier-capable lenses (valid both as SummaryLens and inside AiDirective.modifiers)
_MODIFIER_LENSES = frozenset({"critical", "action", "study", "translate"})
_VALID_MODIFIERS = frozenset({"critical", "action", "study", "translate", "compare"})

_LENS_ALIAS_MAP: dict[str, str] = {
    "省流": "concise",
    "极简": "concise",
    "深度": "deep",
    "精读": "deep",
    "学习": "study",
    "待办": "action",
    "行动": "action",
    "批判": "critical",
    "鉴真": "critical",
    "会议": "chat_minutes",
    "纪要": "chat_minutes",
    "翻译": "translate",
}

_MODIFIER_ONLY_ALIASES: dict[str, str] = {
    "对比": "compare",
}

_PARAM_ALIASES: dict[str, str] = {
    "指令": "instruction",
    "专题": "collection_hint",
    "提醒": "remind_hint",
}

DIRECTIVE_CATALOG: dict[str, dict[str, str]] = {
    "#省流": {"kind": "lens", "value": "concise", "description": "极简省流视角（120字以内核心结论）"},
    "#极简": {"kind": "lens", "value": "concise", "description": "极简省流视角（#省流 同义）"},
    "#深度": {"kind": "lens", "value": "deep", "description": "深度精读视角（完整推导与边界）"},
    "#精读": {"kind": "lens", "value": "deep", "description": "深度精读视角（#深度 同义）"},
    "#学习": {"kind": "lens", "value": "study", "description": "学习笔记视角（概念、易错点与自测）"},
    "#待办": {"kind": "lens", "value": "action", "description": "行动落地视角（步骤与待办聚焦）"},
    "#行动": {"kind": "lens", "value": "action", "description": "行动落地视角（#待办 同义）"},
    "#批判": {"kind": "lens", "value": "critical", "description": "批判鉴真视角（隐含前提与反例）"},
    "#鉴真": {"kind": "lens", "value": "critical", "description": "批判鉴真视角（#批判 同义）"},
    "#会议": {"kind": "lens", "value": "chat_minutes", "description": "会议/聊天纪要视角（决议与责任人）"},
    "#纪要": {"kind": "lens", "value": "chat_minutes", "description": "会议/聊天纪要视角（#会议 同义）"},
    "#翻译": {"kind": "lens", "value": "translate", "description": "精准翻译视角（支持 #翻译:英文）"},
    "#对比": {"kind": "modifier", "value": "compare", "description": "叠加结构化多方案对比要求"},
    "#指令:": {"kind": "param", "value": "instruction", "description": "附加自定义本次分析重点"},
    "#专题:": {"kind": "param", "value": "collection_hint", "description": "指定归档专题提示"},
    "#提醒:": {"kind": "param", "value": "remind_hint", "description": "指定提醒时间提示"},
}

_KNOWN_NAMES_PATTERN = "|".join(
    sorted(
        [*_LENS_ALIAS_MAP.keys(), *_MODIFIER_ONLY_ALIASES.keys(), *_PARAM_ALIASES.keys()],
        key=len,
        reverse=True,
    )
)

# Matches escaped \#known_directive at start of a token position
_ESCAPED_DIRECTIVE_RE = re.compile(rf"^\\(#(?:{_KNOWN_NAMES_PATTERN})(?:[:：][^\s]*)?)(?=\s|$)")

# Matches a recognized directive at start of a string slice:
# Group 1: directive name, Group 2: optional colon, Group 3: optional immediate value after colon
_SIMPLE_DIRECTIVE_RE = re.compile(
    rf"^#({_KNOWN_NAMES_PATTERN})(?:([:：])([^\n]*))?"
)

# Boundary marking the start of a URL or another recognized directive after whitespace
_INLINE_STOP_RE = re.compile(
    rf"(?=\s+(?:https?://|#(?:{_KNOWN_NAMES_PATTERN})(?:[:：]|\s|$)))",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://", re.IGNORECASE)


class _ParseAccumulator:
    """Accumulates parsed directive tokens and resolves lens/modifier precedence cleanly."""

    def __init__(self) -> None:
        self.lens_sequence: list[str] = []
        self.explicit_modifiers: list[str] = []
        self.instructions: list[str] = []
        self.target_language: str | None = None
        self.collection_hint: str | None = None
        self.remind_hint: str | None = None
        self.raw_tokens: list[str] = []

    def add_raw(self, token: str) -> None:
        tok = token.strip()
        if tok and tok not in self.raw_tokens:
            self.raw_tokens.append(tok)

    def add_lens(self, lens: str, raw_token: str, target_lang: str | None = None) -> None:
        self.lens_sequence.append(lens)
        if target_lang:
            self.target_language = target_lang[:32]
        self.add_raw(raw_token)

    def add_modifier(self, mod: str, raw_token: str) -> None:
        if mod in _VALID_MODIFIERS and mod not in self.explicit_modifiers:
            self.explicit_modifiers.append(mod)
        self.add_raw(raw_token)

    def add_param(self, field: str, value: str, raw_token: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            return
        if field == "instruction":
            if cleaned not in self.instructions:
                self.instructions.append(cleaned)
        elif field == "collection_hint":
            self.collection_hint = cleaned[:64]
        elif field == "remind_hint":
            self.remind_hint = cleaned[:64]
        self.add_raw(raw_token)

    def has_any(self) -> bool:
        return bool(
            self.lens_sequence
            or self.explicit_modifiers
            or self.instructions
            or self.target_language
            or self.collection_hint
            or self.remind_hint
        )

    def build(self) -> dict[str, Any] | None:
        if not self.has_any():
            return None

        # Determine primary lens & combined modifiers:
        # - If any pure lens (concise/deep/chat_minutes) is present, the last pure lens wins as primary
        #   and all modifier-capable lenses (critical/action/study/translate) attach as modifiers.
        # - Otherwise, if modifier-capable lenses exist, the last one becomes primary lens and earlier
        #   distinct modifier-capable lenses stay in modifiers.
        pure_selected = [ln for ln in self.lens_sequence if ln in _PURE_LENSES]
        mod_lens_selected = [ln for ln in self.lens_sequence if ln in _MODIFIER_LENSES]

        if pure_selected:
            primary_lens = pure_selected[-1]
            promoted_mods = mod_lens_selected
        elif mod_lens_selected:
            primary_lens = mod_lens_selected[-1]
            promoted_mods = [ln for ln in mod_lens_selected[:-1] if ln != primary_lens]
        else:
            primary_lens = "default"
            promoted_mods = []

        modifiers: list[str] = []
        for m in [*promoted_mods, *self.explicit_modifiers]:
            if m in _VALID_MODIFIERS and m != primary_lens and m not in modifiers:
                modifiers.append(m)

        instruction = "；".join(self.instructions)[:500]
        return {
            "lens": primary_lens,
            "modifiers": modifiers,
            "instruction": instruction,
            "target_language": self.target_language,
            "collection_hint": self.collection_hint,
            "remind_hint": self.remind_hint,
            "raw_tokens": list(self.raw_tokens),
        }


def _consume_line_leading_directives(
    line: str,
    acc: _ParseAccumulator,
    *,
    has_following_lines: bool,
) -> tuple[str, bool, bool]:
    """Parse leading directive tokens from a single line.

    Returns (remaining_line, parsed_any_directive, unescaped_any).
    """
    pos = 0
    n = len(line)
    parsed_any = False
    unescaped_any = False

    while pos < n:
        # Skip horizontal whitespace between leading directives
        ws_start = pos
        while pos < n and line[pos] in " \t\u3000":
            pos += 1
        if pos >= n:
            return "", parsed_any, unescaped_any

        rest = line[pos:]

        # Escaped directive token (e.g. \#深度) renders literal #深度 and halts directive parsing
        m_esc = _ESCAPED_DIRECTIVE_RE.match(rest)
        if m_esc:
            unescaped = m_esc.group(1) + rest[m_esc.end() :]
            prefix = line[ws_start:pos] if not parsed_any else ""
            return prefix + unescaped, parsed_any, True

        if not rest.startswith("#"):
            # First non-directive content reached
            return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

        m = _SIMPLE_DIRECTIVE_RE.match(rest)
        if not m:
            # Unrecognized #普通话题: keep untouched and stop scanning this line
            return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

        name = m.group(1)
        colon = m.group(2)
        after_colon = m.group(3)

        # Case 1: Parameterized directive (#指令:, #专题:, #提醒:)
        if name in _PARAM_ALIASES:
            if not colon:
                # Bare #指令 without colon is not a valid parameterized directive
                return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

            field = _PARAM_ALIASES[name]
            tail = after_colon or ""

            # Determine how much of `tail` belongs to this directive's value:
            # 1) Always stop before a subsequent URL or another recognized #directive.
            stop_m = _INLINE_STOP_RE.search(tail)
            if stop_m:
                val_raw = tail[: stop_m.start()]
                consumed_in_tail = stop_m.start()
            elif field == "instruction":
                if has_following_lines or _URL_RE.search(tail):
                    # Standalone line before body, or URL handled above -> take up to EOL
                    val_raw = tail
                    consumed_in_tail = len(tail)
                else:
                    # Single-line input without URL: take first non-space chunk if trailing content exists
                    sp = re.search(r"[\t \u3000]+", tail.lstrip(" \t\u3000"))
                    if sp and not tail.startswith((" ", "\t", "\u3000")):
                        val_raw = tail[: sp.start()]
                        consumed_in_tail = sp.start()
                    else:
                        val_raw = tail
                        consumed_in_tail = len(tail)
            else:
                # #专题: / #提醒: -> if multiline standalone line, take up to EOL;
                # if single line with trailing text, take single token up to whitespace.
                if has_following_lines:
                    val_raw = tail
                    consumed_in_tail = len(tail)
                else:
                    stripped_tail = tail.lstrip(" \t\u3000")
                    lead_ws = len(tail) - len(stripped_tail)
                    sp = re.search(r"[\t \u3000]+", stripped_tail)
                    if sp:
                        val_raw = stripped_tail[: sp.start()]
                        consumed_in_tail = lead_ws + sp.start()
                    else:
                        val_raw = stripped_tail
                        consumed_in_tail = len(tail)

            val_clean = val_raw.strip()
            if not val_clean:
                # Empty value after colon -> stop and preserve raw text
                return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

            raw_tok = f"#{name}{colon}{val_clean}"
            acc.add_param(field, val_clean, raw_tok)
            parsed_any = True
            pos += len(name) + 1 + len(colon) + consumed_in_tail
            continue

        # Case 2: #翻译 with optional :language
        if name == "翻译":
            if colon:
                tail = after_colon or ""
                sp = re.search(r"[\t \u3000]+", tail)
                lang_raw = tail[: sp.start()] if sp else tail
                lang_clean = lang_raw.strip()
                if lang_clean:
                    acc.add_lens("translate", f"#翻译{colon}{lang_clean}", target_lang=lang_clean)
                    parsed_any = True
                    pos += len(name) + 1 + len(colon) + len(lang_raw)
                    continue
                # Colon with empty language: treat as unrecognized tail
                return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

            # Must end at whitespace or EOL (avoid matching #翻译器)
            after_name_pos = 1 + len(name)
            if after_name_pos < len(rest) and rest[after_name_pos] not in " \t\u3000":
                return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any
            acc.add_lens("translate", "#翻译")
            parsed_any = True
            pos += after_name_pos
            continue

        # Case 3: Standard lens or modifier token (#深度, #批判, #对比, etc.)
        if colon:
            # Unexpected colon on non-parameterized directive -> leave untouched
            return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

        after_name_pos = 1 + len(name)
        if after_name_pos < len(rest) and rest[after_name_pos] not in " \t\u3000":
            # Prefix of a longer hashtag like #深度学习 -> DO NOT match!
            return (rest if parsed_any else line[ws_start:]), parsed_any, unescaped_any

        if name in _LENS_ALIAS_MAP:
            acc.add_lens(_LENS_ALIAS_MAP[name], f"#{name}")
        else:
            acc.add_modifier(_MODIFIER_ONLY_ALIASES[name], f"#{name}")
        parsed_any = True
        pos += after_name_pos

    return "", parsed_any, unescaped_any


def parse_user_directives(
    text: str | None,
    *,
    allow_body_scan: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Safely parse inline #directives from trusted user-authored text.

    Default (allow_body_scan=False): parses only leading directive lines and leading
    directive tokens before regular content starts; mid-paragraph #tags are never touched.
    When allow_body_scan=True: also parses standalone directive-only lines anywhere in text
    (still never parsing mid-paragraph prose).
    """
    if not text:
        return "", None

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    acc = _ParseAccumulator()

    out_lines: list[str] = []
    in_leading_zone = True

    for idx, line in enumerate(lines):
        has_following = any(ln.strip() for ln in lines[idx + 1 :])

        if in_leading_zone:
            if not line.strip():
                if acc.has_any():
                    # Skip blank spacer lines immediately between directive header and body
                    continue
                out_lines.append(line)
                continue

            rem, parsed_any, unescaped_any = _consume_line_leading_directives(
                line, acc, has_following_lines=has_following
            )
            if parsed_any:
                if rem.strip():
                    out_lines.append(rem)
                    in_leading_zone = False
                # Standalone directive line -> stay in leading zone for next directive line
                continue
            if unescaped_any:
                out_lines.append(rem)
                in_leading_zone = False
                continue

            out_lines.append(line)
            in_leading_zone = False
            continue

        # Body zone: only check standalone directive-only lines when explicitly allowed
        if allow_body_scan and line.strip():
            probe_acc = _ParseAccumulator()
            rem, parsed_any, unescaped_any = _consume_line_leading_directives(
                line, probe_acc, has_following_lines=True
            )
            if parsed_any and not rem.strip():
                # Entire line was pure recognized directives -> commit into main accumulator
                _consume_line_leading_directives(line, acc, has_following_lines=True)
                continue
            if unescaped_any and not parsed_any:
                out_lines.append(rem)
                continue

        out_lines.append(line)

    joined = "\n".join(out_lines)
    cleaned = joined.strip() if (acc.has_any() or len(out_lines) != len(lines)) else joined
    return cleaned, acc.build()


def _normalize_directive_dict(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw or not isinstance(raw, dict):
        return None
    lens = str(raw.get("lens") or "default").strip()
    valid_lenses = _PURE_LENSES | _MODIFIER_LENSES | {"default"}
    if lens not in valid_lenses:
        lens = "default"

    raw_mods = raw.get("modifiers") or []
    modifiers: list[str] = []
    if isinstance(raw_mods, list):
        for m in raw_mods:
            ms = str(m or "").strip()
            if ms in _VALID_MODIFIERS and ms != lens and ms not in modifiers:
                modifiers.append(ms)

    instruction = str(raw.get("instruction") or "").strip()[:500]
    target_language = str(raw.get("target_language") or "").strip()[:32] or None
    collection_hint = str(raw.get("collection_hint") or "").strip()[:64] or None
    remind_hint = str(raw.get("remind_hint") or "").strip()[:64] or None
    raw_tokens = [
        str(t).strip()
        for t in (raw.get("raw_tokens") or [])
        if str(t or "").strip()
    ]

    if (
        lens == "default"
        and not modifiers
        and not instruction
        and not target_language
        and not collection_hint
        and not remind_hint
        and not raw_tokens
    ):
        return None

    return {
        "lens": lens,
        "modifiers": modifiers,
        "instruction": instruction,
        "target_language": target_language,
        "collection_hint": collection_hint,
        "remind_hint": remind_hint,
        "raw_tokens": raw_tokens,
    }


def merge_directives(
    primary: dict[str, Any] | None,
    secondary: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge two directive dicts with `primary` taking precedence over `secondary`."""
    p = _normalize_directive_dict(primary)
    s = _normalize_directive_dict(secondary)
    if p is None:
        return s
    if s is None:
        return p

    final_lens = p["lens"] if p["lens"] != "default" else s["lens"]
    modifiers: list[str] = []

    # Preserve secondary's lens as modifier if primary overrode it and secondary lens is modifier-capable
    extra_mods: list[str] = []
    if p["lens"] != "default" and s["lens"] in _MODIFIER_LENSES and s["lens"] != final_lens:
        extra_mods.append(s["lens"])

    for m in [*p["modifiers"], *extra_mods, *s["modifiers"]]:
        if m in _VALID_MODIFIERS and m != final_lens and m not in modifiers:
            modifiers.append(m)

    if p["instruction"] and s["instruction"] and p["instruction"] != s["instruction"]:
        instruction = f"{p['instruction']}；{s['instruction']}"[:500]
    else:
        instruction = (p["instruction"] or s["instruction"])[:500]

    raw_tokens: list[str] = []
    for tok in [*p["raw_tokens"], *s["raw_tokens"]]:
        if tok not in raw_tokens:
            raw_tokens.append(tok)

    return {
        "lens": final_lens,
        "modifiers": modifiers,
        "instruction": instruction,
        "target_language": p["target_language"] or s["target_language"],
        "collection_hint": p["collection_hint"] or s["collection_hint"],
        "remind_hint": p["remind_hint"] or s["remind_hint"],
        "raw_tokens": raw_tokens,
    }
