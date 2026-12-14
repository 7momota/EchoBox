from __future__ import annotations

import html
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.config import Settings
from app.core.db import Database
from app.core.events import EventBus
from app.core.tz import get_local_tz
from app.models.domain import new_id, utc_now_iso
from app.models.schemas import (
    AutoRuleActions,
    AutoRuleConditions,
    AutoRuleCreateRequest,
    AutoRuleResponse,
    AutoRuleUpdateRequest,
    DailyActivityPoint,
    DossierActionStep,
    DossierComparisonMatrix,
    DossierConflictItem,
    DossierConsensusItem,
    DossierContent,
    DossierDetail,
    DossierGenerateRequest,
    DossierListItem,
    FacetEntry,
    GraphEdge,
    GraphNode,
    KbCitedItem,
    KnowledgeGraphResponse,
    KnowledgeGraphSummary,
    PlatformTelemetryStat,
    SummaryOutput,
    TelemetryAnalyticsResponse,
)
from app.services.item_service import ItemService, _item_search_text, _parse_quality_audit
from app.services.llm_service import LLMService, summary_to_search_text

logger = logging.getLogger(__name__)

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


class IntelligenceService:
    """V4.0 Knowledge Graph, Executive Telemetry, Decision Dossiers & Auto-Routing Rules Engine."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        item_service: ItemService,
        llm_service: LLMService,
        event_bus: EventBus,
        wecom_connector: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.item_service = item_service
        self.llm_service = llm_service
        self.event_bus = event_bus
        self.wecom_connector = wecom_connector
        self._backfilled_once = False
        self._graph_cache: dict[tuple[Any, ...], tuple[int, KnowledgeGraphResponse]] = {}
        self._analytics_cache: tuple[int, str, TelemetryAnalyticsResponse] | None = None
        self._enabled_rules_cache: list[AutoRuleResponse] | None = None

    def _invalidate_rules_cache(self) -> None:
        self._enabled_rules_cache = None

    # ==========================================================================
    # 1. Knowledge Graph & Entity Indexing
    # ==========================================================================

    async def sync_item_entities(self, item_id: str) -> int:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "SELECT id, category, tags_json, summary_blocks_json, created_at FROM items WHERE id = ?",
                (item_id,),
            )
            row = await cur.fetchone()
            if not row:
                return 0
            entities = extract_entities_from_row(dict(row))
            now = row["created_at"] or utc_now_iso()
            await conn.execute("DELETE FROM item_entities WHERE item_id = ?", (item_id,))
            if entities:
                await conn.executemany(
                    """
                    INSERT OR REPLACE INTO item_entities (item_id, entity_key, entity_name, entity_type, weight, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [(item_id, k, name, etype, weight, now) for k, name, etype, weight in entities],
                )
            await conn.commit()
            return len(entities)

    async def backfill_entities_if_needed(self, force: bool = False) -> int:
        if self._backfilled_once and not force:
            return 0
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT i.id, i.category, i.tags_json, i.summary_blocks_json, i.created_at
                FROM items i
                WHERE i.status IN ('completed', 'degraded')
                  AND NOT EXISTS (SELECT 1 FROM item_entities ie WHERE ie.item_id = i.id)
                LIMIT 500
                """
            )
            rows = await cur.fetchall()
            if not rows:
                self._backfilled_once = True
                return 0
            inserts: list[tuple[str, str, str, str, float, str]] = []
            for r in rows:
                now = r["created_at"] or utc_now_iso()
                for k, name, etype, weight in extract_entities_from_row(dict(r)):
                    inserts.append((r["id"], k, name, etype, weight, now))
            if inserts:
                await conn.executemany(
                    """
                    INSERT OR REPLACE INTO item_entities (item_id, entity_key, entity_name, entity_type, weight, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    inserts,
                )
                await conn.commit()
            self._backfilled_once = len(rows) < 500
            return len(rows)

    async def on_item_completed(self, item_id: str) -> None:
        await self.sync_item_entities(item_id)
        await self.evaluate_item_rules(item_id)

    async def get_knowledge_graph(
        self,
        *,
        max_items: int = 80,
        min_entity_degree: int = 1,
        source_type: str | None = None,
        collection_id: str | None = None,
        include_quarantined: bool = False,
    ) -> KnowledgeGraphResponse:
        await self.backfill_entities_if_needed()
        max_items = max(5, min(150, max_items))
        min_entity_degree = max(1, min(10, min_entity_degree))
        cache_key = (max_items, min_entity_degree, source_type or "", collection_id or "", bool(include_quarantined))
        cached = self._graph_cache.get(cache_key)
        if cached is not None and cached[0] == self.db.data_version:
            return cached[1]

        where = ["i.is_archived = 0", "i.status IN ('completed', 'degraded')"]
        params: list[Any] = []
        if source_type and source_type != "all":
            where.append("i.source_type = ?")
            params.append(source_type)
        if collection_id:
            where.append(
                "EXISTS (SELECT 1 FROM collection_items ci WHERE ci.item_id = i.id AND ci.collection_id = ?)"
            )
            params.append(collection_id)
        if not include_quarantined:
            where.append("(i.quality_level IS NULL OR i.quality_level NOT IN ('low', 'caution'))")

        async with self.db.connect() as conn:
            cur = await conn.execute(
                f"""
                SELECT i.id, i.parsed_title, i.source_type, i.category, i.quality_level, i.signal_score
                FROM items i
                WHERE {' AND '.join(where)}
                ORDER BY i.created_at DESC
                LIMIT ?
                """,
                [*params, max_items],
            )
            item_rows = list(await cur.fetchall())
            if not item_rows:
                return KnowledgeGraphResponse()

            item_ids = [r["id"] for r in item_rows]
            ph = ",".join("?" for _ in item_ids)
            ecur = await conn.execute(
                f"""
                SELECT item_id, entity_key, entity_name, entity_type, weight
                FROM item_entities
                WHERE item_id IN ({ph})
                """,
                item_ids,
            )
            ent_rows = list(await ecur.fetchall())

        ent_items: dict[str, set[str]] = defaultdict(set)
        ent_meta: dict[str, tuple[str, str, float]] = {}
        item_ent_keys: dict[str, set[str]] = defaultdict(set)
        for er in ent_rows:
            ek = er["entity_key"]
            iid = er["item_id"]
            ent_items[ek].add(iid)
            item_ent_keys[iid].add(ek)
            prev = ent_meta.get(ek)
            if prev is None or float(er["weight"]) > prev[2]:
                ent_meta[ek] = (er["entity_name"], er["entity_type"], float(er["weight"]))

        # Filter entities by minimum degree, gracefully falling back to degree >= 1 if empty
        kept_keys = [k for k, s in ent_items.items() if len(s) >= min_entity_degree]
        if not kept_keys and min_entity_degree > 1:
            kept_keys = list(ent_items.keys())
        kept_keys.sort(key=lambda k: (-len(ent_items[k]), -ent_meta[k][2], k))
        kept_keys = kept_keys[:55]
        kept_set = set(kept_keys)

        nodes: list[GraphNode] = []
        edges: list[GraphEdge] = []
        item_degree: Counter[str] = Counter()

        for ek in kept_keys:
            name, etype, w = ent_meta[ek]
            deg = len(ent_items[ek])
            nodes.append(
                GraphNode(
                    id=f"ent:{ek}",
                    kind="entity",
                    label=name,
                    entity_type=etype,
                    degree=deg,
                    weight=round(w * deg, 2),
                )
            )
            for iid in ent_items[ek]:
                edges.append(GraphEdge(source=f"item:{iid}", target=f"ent:{ek}", kind="mentions", weight=w))
                item_degree[iid] += 1

        # Inverted-index co-occurrence counting (O(sum deg(e)^2) over actual shared hubs instead of O(N^2) set intersections)
        pair_counts: Counter[tuple[str, str]] = Counter()
        for ek in kept_keys:
            members = sorted(ent_items[ek])
            m_len = len(members)
            if m_len < 2 or m_len > 60:
                continue
            for i in range(m_len):
                a = members[i]
                for j in range(i + 1, m_len):
                    pair_counts[(a, members[j])] += 1
        co_pairs = [(cnt, a, b) for (a, b), cnt in pair_counts.items() if cnt >= 2]
        co_pairs.sort(key=lambda x: -x[0])
        for shared, a, b in co_pairs[:120]:
            edges.append(GraphEdge(source=f"item:{a}", target=f"item:{b}", kind="co_occurs", weight=float(shared)))
            item_degree[a] += 1
            item_degree[b] += 1

        isolated = 0
        for r in item_rows:
            iid = r["id"]
            deg = item_degree.get(iid, 0)
            if deg == 0:
                isolated += 1
            nodes.append(
                GraphNode(
                    id=f"item:{iid}",
                    kind="item",
                    label=(r["parsed_title"] or "未命名情报")[:40],
                    source_type=r["source_type"],
                    category=r["category"] or "未分类",
                    quality_level=r["quality_level"],
                    signal_score=r["signal_score"],
                    degree=deg,
                    weight=float(r["signal_score"] or 3),
                    item_id=iid,
                )
            )

        n_cnt = len(nodes)
        density = round((2.0 * len(edges)) / (n_cnt * (n_cnt - 1)), 4) if n_cnt > 1 else 0.0
        top_hubs = [
            {"key": k, "name": ent_meta[k][0], "type": ent_meta[k][1], "count": len(ent_items[k])}
            for k in kept_keys[:10]
        ]

        res = KnowledgeGraphResponse(
            nodes=nodes,
            edges=edges,
            summary=KnowledgeGraphSummary(
                total_nodes=n_cnt,
                total_edges=len(edges),
                item_nodes=len(item_rows),
                entity_nodes=len(kept_keys),
                top_hubs=top_hubs,
                isolated_items=isolated,
                density=density,
            ),
        )
        if len(self._graph_cache) >= 24:
            self._graph_cache.pop(next(iter(self._graph_cache)), None)
        self._graph_cache[cache_key] = (self.db.data_version, res)
        return res

    async def get_entity_neighbors(self, query: str, limit: int = 12) -> dict[str, Any]:
        await self.backfill_entities_if_needed()
        q_clean = _normalize_entity_key(query)
        limit = max(1, min(30, limit))
        if not q_clean:
            return {"query": "", "matched_entities": [], "items": [], "related_entities": []}

        like_pat = f"%{q_clean}%"
        async with self.db.connect() as conn:
            ecur = await conn.execute(
                """
                SELECT entity_key, entity_name, entity_type, COUNT(DISTINCT item_id) AS cnt
                FROM item_entities
                WHERE entity_key LIKE ? OR LOWER(entity_name) LIKE ?
                GROUP BY entity_key
                ORDER BY cnt DESC, entity_key ASC
                LIMIT 10
                """,
                (like_pat, like_pat),
            )
            matched = [
                {"key": r["entity_key"], "name": r["entity_name"], "type": r["entity_type"], "count": int(r["cnt"])}
                for r in await ecur.fetchall()
            ]
            if not matched:
                return {"query": query, "matched_entities": [], "items": [], "related_entities": []}

            keys = [m["key"] for m in matched]
            ph = ",".join("?" for _ in keys)
            icur = await conn.execute(
                f"""
                SELECT DISTINCT i.id, i.parsed_title, i.source_type, i.category, i.summary_tldr,
                       i.quality_level, i.signal_score, i.created_at
                FROM items i
                INNER JOIN item_entities ie ON ie.item_id = i.id
                WHERE ie.entity_key IN ({ph}) AND i.is_archived = 0
                ORDER BY COALESCE(i.signal_score, 3) DESC, i.created_at DESC
                LIMIT ?
                """,
                [*keys, limit],
            )
            item_rows = list(await icur.fetchall())
            item_ids = [r["id"] for r in item_rows]
            related_entities: list[dict[str, Any]] = []
            if item_ids:
                iph = ",".join("?" for _ in item_ids)
                rcur = await conn.execute(
                    f"""
                    SELECT entity_key, entity_name, entity_type, COUNT(DISTINCT item_id) AS cnt
                    FROM item_entities
                    WHERE item_id IN ({iph}) AND entity_key NOT IN ({ph})
                    GROUP BY entity_key
                    ORDER BY cnt DESC
                    LIMIT 12
                    """,
                    [*item_ids, *keys],
                )
                related_entities = [
                    {"key": r["entity_key"], "name": r["entity_name"], "type": r["entity_type"], "count": int(r["cnt"])}
                    for r in await rcur.fetchall()
                ]

        return {
            "query": query,
            "matched_entities": matched,
            "items": [
                {
                    "id": r["id"],
                    "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"],
                    "category": r["category"] or "未分类",
                    "tldr": r["summary_tldr"] or "",
                    "quality_level": r["quality_level"],
                    "signal_score": r["signal_score"],
                    "created_at": r["created_at"],
                }
                for r in item_rows
            ],
            "related_entities": related_entities,
        }

    # ==========================================================================
    # 2. Executive Telemetry Analytics
    # ==========================================================================

    async def get_telemetry_analytics(self) -> TelemetryAnalyticsResponse:
        await self.backfill_entities_if_needed()
        tz = get_local_tz(self.settings.tz)
        today_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        today_key = today_local.strftime("%Y-%m-%d")
        if (
            self._analytics_cache is not None
            and self._analytics_cache[0] == self.db.data_version
            and self._analytics_cache[1] == today_key
        ):
            return self._analytics_cache[2]

        start_30d = today_local - timedelta(days=29)
        start_30d_utc = start_30d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        async with self.db.connect() as conn:
            # 1. Single scalar counts query across all tables
            sc_cur = await conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM items) AS total_all,
                    (SELECT COUNT(DISTINCT entity_key) FROM item_entities) AS ent_cnt,
                    (SELECT COUNT(*) FROM dossiers) AS dossier_cnt,
                    (SELECT COUNT(*) FROM radar_feeds WHERE is_enabled = 1) AS radar_cnt,
                    (SELECT COUNT(*) FROM auto_rules WHERE is_enabled = 1) AS rule_cnt
                """
            )
            sc_row = await sc_cur.fetchone()
            total_all = int(sc_row["total_all"])
            ent_cnt = int(sc_row["ent_cnt"])
            dossier_cnt = int(sc_row["dossier_cnt"])
            radar_cnt = int(sc_row["radar_cnt"])
            rule_cnt = int(sc_row["rule_cnt"])

            # 2. Platform SNR aggregation pushed into SQL
            plat_cur = await conn.execute(
                """
                SELECT COALESCE(NULLIF(source_type, ''), 'web') AS st,
                       COUNT(*) AS total,
                       SUM(CASE WHEN quality_level IN ('high','normal','low','caution') THEN 1 ELSE 0 END) AS audited,
                       SUM(CASE WHEN quality_level = 'high' THEN 1 ELSE 0 END) AS high_c,
                       SUM(CASE WHEN quality_level = 'normal' THEN 1 ELSE 0 END) AS normal_c,
                       SUM(CASE WHEN quality_level = 'low' THEN 1 ELSE 0 END) AS low_c,
                       SUM(CASE WHEN quality_level = 'caution' THEN 1 ELSE 0 END) AS caution_c,
                       COALESCE(SUM(signal_score), 0) AS score_sum,
                       COUNT(signal_score) AS score_n
                FROM items
                WHERE is_archived = 0
                GROUP BY st
                ORDER BY total DESC, st ASC
                """
            )
            plat_rows = await plat_cur.fetchall()

            # 3. Top categories pushed into SQL
            cat_cur = await conn.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(category), ''), '未分类') AS cat, COUNT(*) AS cnt
                FROM items
                WHERE is_archived = 0
                GROUP BY cat
                ORDER BY cnt DESC, cat ASC
                LIMIT 12
                """
            )
            top_categories = [FacetEntry(name=r["cat"], count=int(r["cnt"])) for r in await cat_cur.fetchall()]

            # 4. Top entities using covering index
            top_ent_cur = await conn.execute(
                """
                SELECT entity_name, COUNT(DISTINCT item_id) AS cnt
                FROM item_entities
                GROUP BY entity_key
                ORDER BY cnt DESC, entity_name ASC
                LIMIT 16
                """
            )
            top_entities = [FacetEntry(name=r["entity_name"], count=int(r["cnt"])) for r in await top_ent_cur.fetchall()]

            # 5. Indexed 30-day capture activity scan (uses idx_items_created_at)
            act_cur = await conn.execute(
                "SELECT created_at, quality_level FROM items WHERE created_at >= ?",
                (start_30d_utc,),
            )
            act_rows = list(await act_cur.fetchall())

        total_active = 0
        total_score = 0
        scored_cnt = 0
        audited_cnt = 0
        high_cnt = 0
        quarantine_cnt = 0
        leaderboard: list[PlatformTelemetryStat] = []
        for r in plat_rows:
            tot = int(r["total"] or 0)
            aud = int(r["audited"] or 0)
            hi = int(r["high_c"] or 0)
            no = int(r["normal_c"] or 0)
            lo = int(r["low_c"] or 0)
            ca = int(r["caution_c"] or 0)
            s_sum = int(r["score_sum"] or 0)
            s_n = int(r["score_n"] or 0)
            total_active += tot
            audited_cnt += aud
            high_cnt += hi
            quarantine_cnt += lo + ca
            total_score += s_sum
            scored_cnt += s_n
            leaderboard.append(
                PlatformTelemetryStat(
                    source_type=r["st"],
                    total_items=tot,
                    audited_items=aud,
                    high_count=hi,
                    normal_count=no,
                    low_count=lo,
                    caution_count=ca,
                    avg_signal_score=round(s_sum / s_n, 2) if s_n else 0.0,
                    high_ratio=round((hi / aud) * 100.0, 1) if aud else 0.0,
                    quarantine_ratio=round(((lo + ca) / aud) * 100.0, 1) if aud else 0.0,
                )
            )

        day_counts: dict[str, list[int]] = {
            (start_30d + timedelta(days=i)).strftime("%Y-%m-%d"): [0, 0] for i in range(30)
        }
        for ar in act_rows:
            raw_ts = ar["created_at"] or ""
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).astimezone(tz)
                dk = dt.strftime("%Y-%m-%d")
                if dk in day_counts:
                    day_counts[dk][0] += 1
                    if ar["quality_level"] == "high":
                        day_counts[dk][1] += 1
            except Exception:
                continue

        activity_30d = [
            DailyActivityPoint(date=dk, count=vals[0], high_count=vals[1])
            for dk, vals in day_counts.items()
        ]
        snr = round(((audited_cnt - quarantine_cnt) / audited_cnt) * 100.0, 1) if audited_cnt else 100.0
        avg_signal = round(total_score / scored_cnt, 2) if scored_cnt else 0.0

        res = TelemetryAnalyticsResponse(
            total_active_items=total_active,
            total_all_items=total_all,
            audited_items=audited_cnt,
            avg_signal_score=avg_signal,
            signal_to_noise_ratio=snr,
            high_signal_count=high_cnt,
            quarantine_count=quarantine_cnt,
            entity_count=ent_cnt,
            dossier_count=dossier_cnt,
            radar_feed_count=radar_cnt,
            active_rule_count=rule_cnt,
            platform_leaderboard=leaderboard,
            activity_30d=activity_30d,
            top_categories=top_categories,
            top_entities=top_entities,
        )
        self._analytics_cache = (self.db.data_version, today_key, res)
        return res

    # ==========================================================================
    # 3. Cross-Source Synthesis Decision Dossiers & Contradiction Radar
    # ==========================================================================

    async def generate_dossier(self, req: DossierGenerateRequest) -> DossierDetail:
        topic = req.topic.strip()
        q_scope = None if req.include_quarantined else "trusted"

        # 1. Support explicit batch-selected item_ids OR gather via FTS/collection/tag
        selected_ids: list[str] = []
        if req.item_ids:
            selected_ids = list(dict.fromkeys(x.strip() for x in req.item_ids if x and x.strip()))[: req.max_items]
        else:
            listed = await self.item_service.list_items(
                page=1,
                page_size=req.max_items,
                source_type=req.source_type,
                tag=req.tag,
                is_archived=None if req.collection_id else False,
                collection_id=req.collection_id,
                quality_scope=q_scope,
                q=None if (req.collection_id and topic == "专题综合研报") else topic,
            )
            selected_ids = [it.id for it in listed.items]

        if len(selected_ids) < 2 and req.collection_id:
            # Pull all items in the scoped collection if topic keyword narrowed too tightly
            col_all = await self.item_service.list_items(
                page=1,
                page_size=req.max_items,
                source_type=req.source_type,
                is_archived=None,
                collection_id=req.collection_id,
                quality_scope=q_scope,
            )
            for it in col_all.items:
                if it.id not in selected_ids:
                    selected_ids.append(it.id)
                if len(selected_ids) >= req.max_items:
                    break

        if not selected_ids:
            # Fallback to semantic search across vault
            sem = await self.item_service.semantic_search(
                q=topic,
                source_type=req.source_type,
                is_archived=None if req.collection_id else False,
                collection_id=req.collection_id,
                quality_scope=q_scope,
                limit=req.max_items,
            )
            selected_ids = [h.item.id for h in sem.hits[: req.max_items]]

        if not selected_ids:
            raise ValueError("该主题下暂无匹配的情报条目，请更换关键词、放宽筛选条件或先收藏相关资料。")

        placeholders = ",".join("?" for _ in selected_ids)
        async with self.db.connect() as conn:
            cur = await conn.execute(f"SELECT * FROM items WHERE id IN ({placeholders})", selected_ids)
            row_map = {r["id"]: r for r in await cur.fetchall()}

        context_items: list[dict[str, Any]] = []
        cited_items: list[KbCitedItem] = []
        signal_scores: list[int] = []

        for iid in selected_ids[: req.max_items]:
            r = row_map.get(iid)
            if not r:
                continue
            summary_txt = r["summary_tldr"] or ""
            if r["summary_blocks_json"]:
                try:
                    sobj = SummaryOutput.model_validate_json(r["summary_blocks_json"])
                    summary_txt = summary_to_search_text(sobj)
                except Exception:
                    pass
            audit_obj = _parse_quality_audit(r["quality_audit_json"])
            sc = r["signal_score"]
            if sc is not None:
                signal_scores.append(int(sc))
            context_items.append(
                {
                    "id": r["id"],
                    "title": r["parsed_title"] or "未命名情报",
                    "source_type": r["source_type"],
                    "category": r["category"] or "未分类",
                    "signal_score": sc,
                    "quality_level": r["quality_level"],
                    "verdict_reason": audit_obj.verdict_reason if audit_obj else "",
                    "critical_counterpoints": audit_obj.critical_counterpoints if audit_obj else [],
                    "user_note": r["user_note"] or "",
                    "summary_text": summary_txt,
                    "raw_content": r["parsed_content"] or r["raw_text"] or "",
                }
            )
            cited_items.append(
                KbCitedItem(
                    id=r["id"],
                    title=r["parsed_title"] or "未命名情报",
                    source_type=r["source_type"],
                    category=r["category"] or "未分类",
                )
            )

        raw_dossier = await self.llm_service.generate_dossier(topic=topic, context_items=context_items)
        content = _coerce_dossier_content(raw_dossier, max_citation=len(cited_items), fallback_topic=topic)
        avg_sig = round(sum(signal_scores) / len(signal_scores), 2) if signal_scores else None
        md_cache = render_dossier_markdown(content, topic, cited_items, avg_sig)

        did = new_id()
        now = utc_now_iso()
        source_ids = [c.id for c in cited_items]
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO dossiers (
                    id, title, topic, collection_id, source_item_ids_json, dossier_json,
                    markdown_cache, item_count, conflict_count, avg_signal_score, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    content.title,
                    topic,
                    req.collection_id,
                    json.dumps(source_ids),
                    content.model_dump_json(),
                    md_cache,
                    len(source_ids),
                    len(content.contradictions),
                    avg_sig,
                    now,
                    now,
                ),
            )
            await conn.commit()

        self.db.bump_version()
        self.event_bus.publish(
            "dossier_created",
            {"dossier_id": did, "title": content.title, "conflict_count": len(content.contradictions)},
        )

        return DossierDetail(
            id=did,
            title=content.title,
            topic=topic,
            collection_id=req.collection_id,
            item_count=len(source_ids),
            conflict_count=len(content.contradictions),
            avg_signal_score=avg_sig,
            confidence_score=content.confidence_score,
            executive_summary=content.executive_summary,
            cited_items=cited_items,
            content=content,
            markdown_cache=md_cache,
            created_at=now,
            updated_at=now,
        )

    async def list_dossiers(self, limit: int = 30) -> list[DossierListItem]:
        limit = max(1, min(100, limit))
        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT id, title, topic, collection_id, item_count, conflict_count, avg_signal_score,
                       COALESCE(CAST(json_extract(dossier_json, '$.confidence_score') AS INTEGER), 75) AS conf_score,
                       COALESCE(json_extract(dossier_json, '$.executive_summary'), '') AS exec_sum,
                       created_at, updated_at
                FROM dossiers
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return [
            DossierListItem(
                id=r["id"],
                title=r["title"],
                topic=r["topic"],
                collection_id=r["collection_id"],
                item_count=int(r["item_count"] or 0),
                conflict_count=int(r["conflict_count"] or 0),
                avg_signal_score=r["avg_signal_score"],
                confidence_score=int(r["conf_score"] or 75),
                executive_summary=str(r["exec_sum"] or ""),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    async def get_dossier(self, dossier_id: str) -> DossierDetail | None:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,))
            r = await cur.fetchone()
        if not r:
            return None
        source_ids = json.loads(r["source_item_ids_json"] or "[]")
        cited = await self.item_service._hydrate_cited_items(source_ids)
        try:
            content = DossierContent.model_validate_json(r["dossier_json"])
        except Exception:
            content = DossierContent(title=r["title"])
        return DossierDetail(
            id=r["id"],
            title=r["title"],
            topic=r["topic"],
            collection_id=r["collection_id"],
            item_count=int(r["item_count"] or len(cited)),
            conflict_count=int(r["conflict_count"] or len(content.contradictions)),
            avg_signal_score=r["avg_signal_score"],
            confidence_score=content.confidence_score,
            executive_summary=content.executive_summary,
            cited_items=cited,
            content=content,
            markdown_cache=r["markdown_cache"] or "",
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    async def delete_dossier(self, dossier_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM dossiers WHERE id = ?", (dossier_id,))
            await conn.commit()
            if cur.rowcount > 0:
                self.db.bump_version()
                return True
            return False

    async def export_dossier_html(self, dossier_id: str) -> str | None:
        detail = await self.get_dossier(dossier_id)
        if not detail:
            return None
        return render_dossier_html(detail)

    # ==========================================================================
    # 4. Smart Auto-Routing Rules Engine
    # ==========================================================================

    @staticmethod
    def _row_to_rule(r: Any) -> AutoRuleResponse:
        cond = AutoRuleConditions.model_validate_json(r["conditions_json"] or "{}")
        act = AutoRuleActions.model_validate_json(r["actions_json"] or "{}")
        return AutoRuleResponse(
            id=r["id"],
            name=r["name"],
            is_enabled=bool(r["is_enabled"]),
            priority=int(r["priority"] or 10),
            conditions=cond,
            actions=act,
            hit_count=int(r["hit_count"] or 0),
            last_hit_at=r["last_hit_at"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    async def list_rules(self) -> list[AutoRuleResponse]:
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM auto_rules ORDER BY priority ASC, created_at DESC")
            rows = await cur.fetchall()
        return [self._row_to_rule(r) for r in rows]

    async def create_rule(self, req: AutoRuleCreateRequest) -> AutoRuleResponse:
        rid = new_id()
        now = utc_now_iso()
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO auto_rules (id, name, is_enabled, priority, conditions_json, actions_json, hit_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    rid,
                    req.name.strip(),
                    1 if req.is_enabled else 0,
                    req.priority,
                    req.conditions.model_dump_json(),
                    req.actions.model_dump_json(),
                    now,
                    now,
                ),
            )
            await conn.commit()
            self._invalidate_rules_cache()
            self.db.bump_version()
            cur = await conn.execute("SELECT * FROM auto_rules WHERE id = ?", (rid,))
            row = await cur.fetchone()
        return self._row_to_rule(row)

    async def update_rule(self, rule_id: str, req: AutoRuleUpdateRequest) -> AutoRuleResponse | None:
        updates: list[str] = []
        params: list[Any] = []
        if req.name is not None:
            updates.append("name = ?")
            params.append(req.name.strip())
        if req.is_enabled is not None:
            updates.append("is_enabled = ?")
            params.append(1 if req.is_enabled else 0)
        if req.priority is not None:
            updates.append("priority = ?")
            params.append(req.priority)
        if req.conditions is not None:
            updates.append("conditions_json = ?")
            params.append(req.conditions.model_dump_json())
        if req.actions is not None:
            updates.append("actions_json = ?")
            params.append(req.actions.model_dump_json())
        if updates:
            updates.append("updated_at = ?")
            params.append(utc_now_iso())
            params.append(rule_id)
            async with self.db.connect() as conn:
                cur = await conn.execute(f"UPDATE auto_rules SET {', '.join(updates)} WHERE id = ?", params)
                await conn.commit()
                if cur.rowcount == 0:
                    return None
            self._invalidate_rules_cache()
            self.db.bump_version()
        async with self.db.connect() as conn:
            cur = await conn.execute("SELECT * FROM auto_rules WHERE id = ?", (rule_id,))
            row = await cur.fetchone()
        return self._row_to_rule(row) if row else None

    async def delete_rule(self, rule_id: str) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute("DELETE FROM auto_rules WHERE id = ?", (rule_id,))
            await conn.commit()
            if cur.rowcount > 0:
                self._invalidate_rules_cache()
                self.db.bump_version()
                return True
            return False

    async def evaluate_item_rules(self, item_id: str) -> list[str]:
        """Run all enabled Auto-Routing rules against a completed item (cached rule list + cross-index FTS sync)."""
        if self._enabled_rules_cache is None:
            self._enabled_rules_cache = [r for r in await self.list_rules() if r.is_enabled]
        rules = self._enabled_rules_cache
        if not rules:
            return []

        async with self.db.connect() as conn:
            cur = await conn.execute(
                """
                SELECT rowid, id, source_type, category, parsed_title, summary_tldr, user_note,
                       tags_json, quality_level, signal_score, is_starred, is_archived,
                       raw_text, summary_blocks_json
                FROM items WHERE id = ?
                """,
                (item_id,),
            )
            item = await cur.fetchone()
            if not item:
                return []

            existing_tags: list[str] = json.loads(item["tags_json"] or "[]")
            haystack = " ".join(
                [
                    item["parsed_title"] or "",
                    item["summary_tldr"] or "",
                    item["user_note"] or "",
                    item["category"] or "",
                    " ".join(existing_tags),
                ]
            ).lower()

            matched_names: list[str] = []
            matched_rule_ids: list[str] = []
            tags_to_add: list[str] = []
            new_starred: bool | None = None
            new_archived: bool | None = None
            collections_to_add: list[str] = []
            wecom_alerts: list[str] = []
            now = utc_now_iso()

            for rule in rules:
                c = rule.conditions
                if c.source_types and (item["source_type"] or "") not in c.source_types:
                    continue
                if c.categories and (item["category"] or "") not in c.categories:
                    continue
                if c.quality_levels and (item["quality_level"] or "") not in c.quality_levels:
                    continue
                if c.min_signal_score is not None:
                    sc = item["signal_score"]
                    if sc is None or int(sc) < c.min_signal_score:
                        continue
                if c.keywords:
                    kws = [k.strip().lower() for k in c.keywords if k.strip()]
                    if kws and not any(k in haystack for k in kws):
                        continue

                matched_names.append(rule.name)
                matched_rule_ids.append(rule.id)
                a = rule.actions
                if a.add_collection_id:
                    collections_to_add.append(a.add_collection_id.strip())
                for t in a.add_tags:
                    ts = t.strip().lstrip("#")[:32]
                    if ts and ts not in existing_tags and ts not in tags_to_add:
                        tags_to_add.append(ts)
                if a.set_starred is not None:
                    new_starred = a.set_starred
                if a.set_archived is not None:
                    new_archived = a.set_archived
                if a.push_wecom:
                    wecom_alerts.append(rule.name)

            if matched_rule_ids:
                await conn.executemany(
                    "UPDATE auto_rules SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                    [(now, rid) for rid in matched_rule_ids],
                )

            if matched_names:
                set_parts: list[str] = []
                set_params: list[Any] = []
                merged_tags = existing_tags
                if tags_to_add:
                    merged_tags = [*existing_tags, *tags_to_add][:16]
                    set_parts.append("tags_json = ?")
                    set_params.append(json.dumps(merged_tags, ensure_ascii=False))
                if new_starred is not None:
                    set_parts.append("is_starred = ?")
                    set_params.append(1 if new_starred else 0)
                if new_archived is not None:
                    set_parts.append("is_archived = ?")
                    set_params.append(1 if new_archived else 0)
                if set_parts:
                    set_parts.append("updated_at = ?")
                    set_params.append(now)
                    set_params.append(item_id)
                    await conn.execute(f"UPDATE items SET {', '.join(set_parts)} WHERE id = ?", set_params)

                if collections_to_add:
                    uniq_cids = list(dict.fromkeys(collections_to_add))
                    ph = ",".join("?" for _ in uniq_cids)
                    ccur = await conn.execute(f"SELECT id FROM collections WHERE id IN ({ph})", uniq_cids)
                    valid_cids = [r["id"] for r in await ccur.fetchall()]
                    if valid_cids:
                        await conn.executemany(
                            "INSERT OR IGNORE INTO collection_items (collection_id, item_id, added_at) VALUES (?, ?, ?)",
                            [(cid, item_id, now) for cid in valid_cids],
                        )
                        await conn.executemany(
                            "UPDATE collections SET updated_at = ? WHERE id = ?",
                            [(now, cid) for cid in valid_cids],
                        )

                if tags_to_add:
                    # Keep FTS5 index synchronized with rule-added tags
                    summary_text = _item_search_text(item, item["user_note"])
                    await self.db.sync_item_fts(
                        conn,
                        item_id=item_id,
                        title=item["parsed_title"] or "",
                        summary_text=summary_text,
                        tags_text=" ".join([item["category"] or "", *merged_tags]),
                    )
                await conn.commit()
                self.db.bump_version()

        if tags_to_add:
            await self.sync_item_entities(item_id)

        if wecom_alerts and self.wecom_connector is not None and self.wecom_connector.is_enabled():
            try:
                title = item["parsed_title"] or "高信号情报提醒"
                tldr = (item["summary_tldr"] or "点击查看详情")[:120]
                await self.wecom_connector.send_textcard(
                    title=f"⚡ 规则命中：{wecom_alerts[0]}",
                    description=f"<div class=\"highlight\">{html.escape(title)}</div><div class=\"normal\">{html.escape(tldr)}</div>",
                    url=self.settings.card_link(),
                    btntxt="打开情报箱",
                )
            except Exception as exc:
                logger.debug("Auto-rule WeCom alert skipped for %s: %s", item_id, exc)

        if matched_names:
            self.event_bus.publish("rule_triggered", {"item_id": item_id, "rules": matched_names})
        return matched_names
