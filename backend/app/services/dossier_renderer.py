from __future__ import annotations

import html
import json
import re
from typing import Any

from app.models.schemas import (
    DossierActionStep, DossierComparisonMatrix, DossierConflictItem, DossierConsensusItem,
    DossierContent, DossierDetail, KbCitedItem,
)


_ENTITY_SKIP_VALUES = frozenset(
    {
        "无", "暂无", "未知", "其他", "未分类", "待定", "正常", "一般", "免费", "收费",
        "none", "null", "n/a", "na", "unknown", "other", "true", "false",
        "http", "https", "www", "com", "cn", "org", "net", "io",
        "github.com", "bilibili.com", "xiaoheihe.cn", "douyin.com", "zhihu.com", "xiaohongshu.com", "youtube.com",
    }
)
_PURE_NUM_OR_DATE_RE = re.compile(r"^[\d\s.,:%¥$€+\-/~至年月日时分秒]+$")
_URL_LIKE_RE = re.compile(r"^(?:https?://|www\.)", re.IGNORECASE)
_DOMAIN_LIKE_RE = re.compile(r"^[a-z0-9.-]+\.(?:com|cn|org|net|io|ai|dev|app|tv|me)(?:/.*)?$", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


def _normalize_entity_key(name: str) -> str:
    return _SPACE_RE.sub(" ", (name or "").strip()).lower()


def extract_entities_from_row(row: dict[str, Any]) -> list[tuple[str, str, str, float]]:
    """Extract normalized (entity_key, entity_name, entity_type, weight) tuples from an item row."""
    found: dict[str, tuple[str, str, float]] = {}

    def _add(raw_name: str, etype: str, weight: float) -> None:
        clean = _SPACE_RE.sub(" ", str(raw_name or "").strip()).strip("#·•,，;；:：()（）[]【】")
        if len(clean) < 2 or len(clean) > 36:
            return
        key = _normalize_entity_key(clean)
        if not key or key in _ENTITY_SKIP_VALUES:
            return
        if _URL_LIKE_RE.match(clean) or _DOMAIN_LIKE_RE.match(clean) or _PURE_NUM_OR_DATE_RE.match(clean):
            return
        prev = found.get(key)
        if prev is None or weight > prev[2]:
            found[key] = (clean, etype, weight)

    # 1. Structured entity blocks from Stage-1 AI summary (highest semantic precision)
    raw_blocks = row.get("summary_blocks_json")
    if raw_blocks:
        try:
            sobj = json.loads(raw_blocks) if isinstance(raw_blocks, str) else raw_blocks
            for blk in (sobj.get("blocks") or []) if isinstance(sobj, dict) else []:
                if isinstance(blk, dict) and blk.get("type") == "entities":
                    for ent in blk.get("items") or []:
                        if not isinstance(ent, dict):
                            continue
                        val = str(ent.get("value") or "").strip()
                        if not val or _URL_LIKE_RE.match(val) or "://" in val or _DOMAIN_LIKE_RE.match(val):
                            continue
                        # Split compact lists like "RTX 5070 / RX 9070" into individual entity mentions
                        parts = [p.strip() for p in re.split(r"[/|、,，]+", val) if p.strip()]
                        if len(parts) <= 4:
                            for p in parts:
                                _add(p, "entity", 1.5)
                        elif len(val) <= 36:
                            _add(val, "entity", 1.4)
        except Exception:
            pass

    # 2. Item tags
    raw_tags = row.get("tags_json")
    if raw_tags:
        try:
            tags = json.loads(raw_tags) if isinstance(raw_tags, str) else raw_tags
            if isinstance(tags, list):
                for t in tags[:10]:
                    _add(str(t), "tag", 1.2)
        except Exception:
            pass

    # 3. Meaningful category
    cat = str(row.get("category") or "").strip()
    if cat and cat not in ("未分类", "其他"):
        _add(cat, "category", 0.9)

    ordered = sorted(found.items(), key=lambda kv: (-kv[1][2], kv[0]))[:16]
    return [(k, v[0], v[1], v[2]) for k, v in ordered]


def _coerce_dossier_content(raw: dict[str, Any], max_citation: int, fallback_topic: str) -> DossierContent:
    def _clean_cites(vals: Any) -> list[int]:
        if isinstance(vals, int):
            vals = [vals]
        out: list[int] = []
        if isinstance(vals, list):
            for v in vals:
                try:
                    n = int(v)
                    if 1 <= n <= max_citation and n not in out:
                        out.append(n)
                except (TypeError, ValueError):
                    continue
        return out

    title = str(raw.get("title") or f"{fallback_topic} · 跨源决策研报").strip()[:64]
    exec_sum = str(raw.get("executive_summary") or "").strip()[:1600]
    try:
        conf = max(1, min(100, int(float(raw.get("confidence_score", 75)))))
    except (TypeError, ValueError):
        conf = 75

    consensus: list[DossierConsensusItem] = []
    for c in raw.get("consensus_points") or []:
        if isinstance(c, dict) and str(c.get("claim") or "").strip():
            consensus.append(
                DossierConsensusItem(
                    claim=str(c["claim"]).strip()[:300],
                    evidence=str(c.get("evidence") or "").strip()[:400],
                    citation_indices=_clean_cites(c.get("citation_indices")),
                )
            )
        elif isinstance(c, str) and c.strip():
            consensus.append(DossierConsensusItem(claim=c.strip()[:300]))

    conflicts: list[DossierConflictItem] = []
    for cf in raw.get("contradictions") or []:
        if not isinstance(cf, dict):
            continue
        topic_s = str(cf.get("topic") or "").strip()
        pos_a = str(cf.get("position_a") or "").strip()
        pos_b = str(cf.get("position_b") or "").strip()
        if not (topic_s and (pos_a or pos_b)):
            continue
        sev = str(cf.get("severity") or "medium").strip().lower()
        if sev not in ("high", "medium", "low"):
            sev = "medium"
        conflicts.append(
            DossierConflictItem(
                topic=topic_s[:160],
                position_a=pos_a[:360],
                position_b=pos_b[:360],
                citations_a=_clean_cites(cf.get("citations_a")),
                citations_b=_clean_cites(cf.get("citations_b")),
                verdict=str(cf.get("verdict") or "").strip()[:400],
                severity=sev,  # type: ignore[arg-type]
            )
        )

    matrix_raw = raw.get("comparison_matrix")
    cols: list[str] = []
    rows: list[list[str]] = []
    if isinstance(matrix_raw, dict):
        cols = [str(x).strip()[:48] for x in (matrix_raw.get("columns") or []) if str(x).strip()][:8]
        for r in (matrix_raw.get("rows") or [])[:12]:
            if isinstance(r, list) and r:
                cells = [str(x).strip()[:200] for x in r[: max(1, len(cols) or 8)]]
                if cols:
                    while len(cells) < len(cols):
                        cells.append("")
                rows.append(cells)

    playbook: list[DossierActionStep] = []
    for st in raw.get("action_playbook") or []:
        if isinstance(st, dict) and str(st.get("step") or "").strip():
            prio = str(st.get("priority") or "normal").strip().lower()
            if prio not in ("high", "normal", "low"):
                prio = "normal"
            playbook.append(
                DossierActionStep(
                    step=str(st["step"]).strip()[:300],
                    priority=prio,  # type: ignore[arg-type]
                    expected_impact=str(st.get("expected_impact") or "").strip()[:240],
                )
            )
        elif isinstance(st, str) and st.strip():
            playbook.append(DossierActionStep(step=st.strip()[:300]))

    blind_spots = [
        str(b).strip()[:240]
        for b in (raw.get("blind_spots") or [])
        if str(b or "").strip()
    ][:6]

    return DossierContent(
        title=title,
        executive_summary=exec_sum or "已完成跨源交叉比对与要点提炼。",
        confidence_score=conf,
        consensus_points=consensus[:10],
        contradictions=conflicts[:8],
        comparison_matrix=DossierComparisonMatrix(columns=cols, rows=rows),
        action_playbook=playbook[:8],
        blind_spots=blind_spots,
    )


def render_dossier_markdown(
    content: DossierContent,
    topic: str,
    cited_items: list[KbCitedItem],
    avg_signal_score: float | None,
) -> str:
    sig_str = f"{avg_signal_score:.2f}/5.0" if avg_signal_score else "N/A"
    lines: list[str] = [
        f"# {content.title}",
        "",
        f"> **研报主题**：{topic} · **样本来源**：{len(cited_items)} 条情报 · **平均信号分**：{sig_str} · **置信度**：{content.confidence_score}%",
        "",
        "## 一、核心决策总览",
        "",
        content.executive_summary,
    ]
    if content.consensus_points:
        lines.extend(["", "## 二、跨源核心共识", ""])
        for cp in content.consensus_points:
            cites = " ".join(f"[{i}]" for i in cp.citation_indices)
            ev = f" — {cp.evidence}" if cp.evidence else ""
            lines.append(f"- **{cp.claim}**{ev} {cites}".strip())

    if content.contradictions:
        lines.extend(["", "## 三、观点冲突与打假雷达", ""])
        for idx, cf in enumerate(content.contradictions, start=1):
            ca = " ".join(f"[{i}]" for i in cf.citations_a)
            cb = " ".join(f"[{i}]" for i in cf.citations_b)
            lines.append(f"### {idx}. {cf.topic}（严重度：{cf.severity}）")
            lines.append(f"- **立场 A** {ca}：{cf.position_a}")
            lines.append(f"- **立场 B** {cb}：{cf.position_b}")
            if cf.verdict:
                lines.append(f"- **循证裁决**：{cf.verdict}")
            lines.append("")

    if content.comparison_matrix.columns and content.comparison_matrix.rows:
        lines.extend(["", "## 四、方案与维度对比矩阵", ""])
        cols = content.comparison_matrix.columns
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("| " + " | ".join("---" for _ in cols) + " |")
        for row in content.comparison_matrix.rows:
            safe_cells = [c.replace("|", "\\|").replace("\n", " ") for c in row]
            lines.append("| " + " | ".join(safe_cells) + " |")

    if content.action_playbook:
        lines.extend(["", "## 五、可执行落地清单", ""])
        for st in content.action_playbook:
            imp = f"（预期收益：{st.expected_impact}）" if st.expected_impact else ""
            lines.append(f"- [ ] **[{st.priority.upper()}]** {st.step}{imp}")

    if content.blind_spots:
        lines.extend(["", "## 六、信息盲区与待验证项", ""])
        for b in content.blind_spots:
            lines.append(f"- {b}")

    if cited_items:
        lines.extend(["", "## 引用情报溯源", ""])
        for idx, ci in enumerate(cited_items, start=1):
            lines.append(f"- **[{idx}]** {ci.title}（`{ci.source_type}` · {ci.category}）")

    return "\n".join(lines).strip() + "\n"


def render_dossier_html(detail: DossierDetail) -> str:
    """Render a standalone, publication-grade executive HTML briefing."""
    c = detail.content
    e = html.escape
    sig_str = f"{detail.avg_signal_score:.2f} / 5.0" if detail.avg_signal_score else "N/A"

    consensus_html = "".join(
        f"""<div class="item-card"><div class="item-head"><b>{e(cp.claim)}</b>
        <span class="cites">{"".join(f'<span class="cite">[{i}]</span>' for i in cp.citation_indices)}</span></div>
        {f'<p class="muted">{e(cp.evidence)}</p>' if cp.evidence else ''}</div>"""
        for cp in c.consensus_points
    )

    conflict_html = "".join(
        f"""<div class="conflict-card sev-{e(cf.severity)}">
        <div class="conflict-title">⚔️ {e(cf.topic)} <span class="badge">{e(cf.severity.upper())}</span></div>
        <div class="conflict-grid">
          <div class="side side-a"><div class="side-lbl">立场 A {" ".join(f"[{i}]" for i in cf.citations_a)}</div><div>{e(cf.position_a)}</div></div>
          <div class="side side-b"><div class="side-lbl">立场 B {" ".join(f"[{i}]" for i in cf.citations_b)}</div><div>{e(cf.position_b)}</div></div>
        </div>
        {f'<div class="verdict"><b>循证裁决：</b>{e(cf.verdict)}</div>' if cf.verdict else ''}
        </div>"""
        for cf in c.contradictions
    )

    matrix_html = ""
    if c.comparison_matrix.columns and c.comparison_matrix.rows:
        ths = "".join(f"<th>{e(col)}</th>" for col in c.comparison_matrix.columns)
        trs = "".join(
            "<tr>" + "".join(f"<td>{e(cell)}</td>" for cell in row) + "</tr>"
            for row in c.comparison_matrix.rows
        )
        matrix_html = f'<section><h2>方案对比矩阵</h2><div class="tbl-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div></section>'

    playbook_html = "".join(
        f"""<li class="step prio-{e(st.priority)}"><span class="p-tag">{e(st.priority.upper())}</span>
        <div><b>{e(st.step)}</b>{f'<div class="muted">{e(st.expected_impact)}</div>' if st.expected_impact else ''}</div></li>"""
        for st in c.action_playbook
    )

    blind_html = "".join(f"<li>{e(b)}</li>" for b in c.blind_spots)
    cited_html = "".join(
        f'<li><span class="cite">[{idx}]</span> <b>{e(ci.title)}</b> <span class="muted">({e(ci.source_type)} · {e(ci.category)})</span></li>'
        for idx, ci in enumerate(detail.cited_items, start=1)
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{e(c.title)} · EchoBox Decision Dossier</title>
<style>
  :root {{ --bg:#131314; --card:#1e1f20; --surf:#282a2c; --bd:rgba(227,227,227,.13); --txt:#e3e3e3; --mut:#9aa0a6; --acc:#8ab4f8; --ok:#81c995; --warn:#fdd663; --err:#f28b82; }}
  @media print {{ :root {{ --bg:#ffffff; --card:#ffffff; --surf:#f0f4f9; --bd:#dde3ea; --txt:#1f1f1f; --mut:#5f6368; --acc:#1a73e8; --ok:#137333; --warn:#b06000; --err:#c5221f; }} }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px 20px 64px; background:var(--bg); color:var(--txt); font-family:"Google Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC",sans-serif; line-height:1.65; }}
  .wrap {{ max-width:920px; margin:0 auto; }}
  header {{ position:relative; overflow:hidden; background:var(--card); border:1px solid var(--bd); border-radius:22px; padding:26px 28px; margin-bottom:22px; }}
  header::before {{ content:""; position:absolute; top:0; left:0; right:0; height:4px; background:linear-gradient(90deg,#4285f4 0%,#34a853 35%,#fbbc04 70%,#ea4335 100%); }}
  .eyebrow {{ font-family:"Roboto Mono",ui-monospace,monospace; font-size:12px; letter-spacing:.06em; text-transform:uppercase; color:var(--acc); margin-bottom:8px; }}
  h1 {{ margin:0 0 12px; font-size:26px; line-height:1.3; }}
  .meta {{ display:flex; flex-wrap:wrap; gap:14px; font-family:"Roboto Mono",ui-monospace,monospace; font-size:12.5px; color:var(--mut); }}
  .meta b {{ color:var(--txt); }}
  section {{ background:var(--card); border:1px solid var(--bd); border-radius:20px; padding:20px 24px; margin-bottom:18px; }}
  h2 {{ margin:0 0 14px; font-size:16px; color:var(--acc); letter-spacing:.02em; }}
  .summary {{ font-size:15px; margin:0; }}
  .muted {{ color:var(--mut); font-size:13.5px; margin:4px 0 0; }}
  .item-card {{ background:var(--surf); border:1px solid var(--bd); border-radius:10px; padding:12px 14px; margin-bottom:10px; }}
  .item-head {{ display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }}
  .cite {{ font-family:ui-monospace,monospace; font-size:11.5px; padding:1px 6px; border-radius:5px; background:rgba(56,189,248,.16); color:var(--acc); margin-left:4px; }}
  .conflict-card {{ background:var(--surf); border:1px solid var(--bd); border-left:3px solid var(--warn); border-radius:10px; padding:14px; margin-bottom:12px; }}
  .conflict-card.sev-high {{ border-left-color:var(--err); }}
  .conflict-title {{ font-weight:700; margin-bottom:10px; display:flex; justify-content:space-between; align-items:center; }}
  .badge {{ font-family:ui-monospace,monospace; font-size:11px; padding:2px 7px; border-radius:99px; background:rgba(251,113,133,.16); color:var(--err); }}
  .conflict-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
  @media(max-width:640px) {{ .conflict-grid {{ grid-template-columns:1fr; }} }}
  .side {{ background:var(--card); border:1px solid var(--bd); border-radius:8px; padding:10px 12px; font-size:13.5px; }}
  .side-lbl {{ font-size:11.5px; font-weight:700; color:var(--mut); margin-bottom:4px; }}
  .verdict {{ margin-top:10px; padding:9px 12px; border-radius:8px; background:rgba(52,211,153,.1); border:1px solid rgba(52,211,153,.28); font-size:13.5px; }}
  .tbl-wrap {{ overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
  th,td {{ text-align:left; padding:9px 12px; border-bottom:1px solid var(--bd); }}
  th {{ color:var(--acc); background:var(--surf); }}
  .steps {{ list-style:none; padding:0; margin:0; display:flex; flex-direction:column; gap:10px; }}
  .step {{ display:flex; gap:10px; align-items:flex-start; background:var(--surf); border:1px solid var(--bd); border-radius:10px; padding:11px 13px; }}
  .p-tag {{ font-family:ui-monospace,monospace; font-size:11px; font-weight:700; padding:2px 7px; border-radius:6px; background:rgba(56,189,248,.16); color:var(--acc); }}
  .step.prio-high .p-tag {{ background:rgba(251,113,133,.18); color:var(--err); }}
  ul.plain {{ margin:0; padding-left:20px; }}
  ul.plain li {{ margin-bottom:6px; }}
  footer {{ text-align:center; font-family:ui-monospace,monospace; font-size:12px; color:var(--mut); margin-top:24px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="eyebrow">ECHOBOX V4.0 // EXECUTIVE DECISION DOSSIER</div>
    <h1>{e(c.title)}</h1>
    <div class="meta">
      <span>主题: <b>{e(detail.topic)}</b></span>
      <span>样本量: <b>{detail.item_count} 条</b></span>
      <span>平均信号分: <b>{e(sig_str)}</b></span>
      <span>冲突检出: <b>{detail.conflict_count} 项</b></span>
      <span>结论置信度: <b>{c.confidence_score}%</b></span>
      <span>生成时间: <b>{e(detail.created_at[:16].replace("T", " "))} UTC</b></span>
    </div>
  </header>
  <section><h2>核心决策总览</h2><p class="summary">{e(c.executive_summary)}</p></section>
  {f'<section><h2>跨源核心共识</h2>{consensus_html}</section>' if consensus_html else ''}
  {f'<section><h2>观点冲突与打假雷达</h2>{conflict_html}</section>' if conflict_html else ''}
  {matrix_html}
  {f'<section><h2>可执行落地清单</h2><ul class="steps">{playbook_html}</ul></section>' if playbook_html else ''}
  {f'<section><h2>信息盲区与待验证项</h2><ul class="plain">{blind_html}</ul></section>' if blind_html else ''}
  {f'<section><h2>引用情报溯源</h2><ul class="plain">{cited_html}</ul></section>' if cited_html else ''}
  <footer>Generated by EchoBox Personal Intelligence OS · Grounded Multi-Source Synthesis</footer>
</div>
</body>
</html>"""
