from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from typing import Any

import lxml.html

from app.core.http_client import get_shared_http_client
from app.core.net_guard import safe_http_get
from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext

logger = logging.getLogger(__name__)

_NON_REPO_OWNERS = frozenset(
    {
        "settings", "explore", "search", "notifications", "topics", "login", "signup",
        "orgs", "organizations", "marketplace", "sponsors", "features", "pricing",
        "enterprise", "about", "trending", "collections", "events", "issues", "pulls",
    }
)
_GH_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_MAX_GH_BYTES = 4 * 1024 * 1024

_GH_HEADERS = {
    "User-Agent": "EchoBox-GitHub-Parser/1.0 (https://github.com)",
    "Accept": "application/vnd.github+json",
}


def parse_github_url(url: str) -> dict[str, str] | None:
    """Extract {owner, repo, kind, number, tag} from a GitHub repository/issue/PR/release URL."""
    if not url:
        return None
    parsed = urllib.parse.urlparse(url.strip())
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if owner.lower() in _NON_REPO_OWNERS:
        return None
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not repo or owner in (".", "..") or repo in (".", ".."):
        return None
    if not _GH_IDENT_RE.match(owner) or not _GH_IDENT_RE.match(repo):
        return None
    info = {"owner": owner, "repo": repo, "kind": "repo", "number": "", "tag": ""}
    if len(parts) >= 4 and parts[2] in ("issues", "pull") and parts[3].isdigit():
        info["kind"] = "issue" if parts[2] == "issues" else "pull"
        info["number"] = parts[3]
    elif len(parts) >= 3 and parts[2] == "releases":
        info["kind"] = "releases"
        if len(parts) >= 5 and parts[3] == "tag":
            info["tag"] = urllib.parse.unquote(parts[4]).strip()
    return info


def _parse_gh_html_fallback_sync(html_text: str) -> tuple[str, int | None]:
    if not html_text or not html_text.strip():
        return "", None
    raw = html_text.encode("utf-8", errors="replace")
    parser = lxml.html.HTMLParser(encoding="utf-8", recover=True, remove_comments=True)
    try:
        doc = lxml.html.fromstring(raw, parser=parser)
    except Exception:
        return "", None
    if not isinstance(doc, lxml.html.HtmlElement):
        return "", None
    desc = ""
    stars: int | None = None
    og_vals = doc.xpath(".//meta[@property='og:description']/@content")
    if og_vals and str(og_vals[0]).strip():
        desc = str(og_vals[0]).strip()
    star_vals = doc.xpath(".//*[@id='repo-stars-counter-star']/@title")
    if star_vals:
        raw_s = re.sub(r"[^\d]", "", str(star_vals[0]))
        if raw_s.isdigit():
            stars = int(raw_s)
    return desc, stars


class GitHubParser(BaseParser):
    """Dedicated GitHub repository / issue / release extractor with API + raw README fallback."""

    source_type = SourceType.GITHUB

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        if explicit_source_type:
            return explicit_source_type == SourceType.GITHUB
        return parse_github_url(url or "") is not None

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        url = (data.raw_url or "").strip()
        gh = parse_github_url(url)
        if not gh:
            return ParsedContent(
                source_type=self.source_type,
                title="GitHub 链接解析失败",
                content=data.raw_text or url or "无法识别 GitHub 仓库路径",
                meta={"url": url},
                degraded_reason="github_invalid_url",
            )

        owner, repo, kind, number, rel_tag = gh["owner"], gh["repo"], gh["kind"], gh["number"], gh["tag"]
        full_name = f"{owner}/{repo}"
        repo_url = f"https://github.com/{full_name}"

        description = ""
        stars: int | None = None
        language = ""
        license_name = ""
        topics: list[str] = []
        default_branch = "main"
        readme_text = ""
        release_text = ""
        issue_title = ""
        issue_body = ""
        repo_not_found = False

        client = get_shared_http_client()

        # 1. Fetch repo metadata via GitHub REST API
        try:
            api_resp = await safe_http_get(
                client,
                f"https://api.github.com/repos/{full_name}",
                max_bytes=_MAX_GH_BYTES,
                headers=_GH_HEADERS,
                timeout=15.0,
            )
            if api_resp.status_code == 404:
                repo_not_found = True
            elif api_resp.status_code == 200:
                rj: dict[str, Any] = json.loads(api_resp.text)
                description = str(rj.get("description") or "").strip()
                stars = int(rj.get("stargazers_count") or 0)
                language = str(rj.get("language") or "").strip()
                license_name = str(
                    ((rj.get("license") or {}) if isinstance(rj.get("license"), dict) else {}).get("spdx_id") or ""
                )
                topics = [str(t) for t in (rj.get("topics") or [])[:8]]
                default_branch = str(rj.get("default_branch") or "main").strip()
        except Exception as exc:
            logger.debug("GitHub repo API skipped for %s: %s", full_name, exc)

        # 2. Run independent secondary fetches (HTML meta fallback, Issue/PR, README, Release) concurrently
        if not repo_not_found:
            async def _fetch_html_meta() -> tuple[str, int | None]:
                if description or stars is not None:
                    return description, stars
                try:
                    html_resp = await safe_http_get(
                        client,
                        repo_url,
                        max_bytes=_MAX_GH_BYTES,
                        headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html,application/xhtml+xml"},
                        timeout=15.0,
                    )
                    if html_resp.status_code == 200 and html_resp.content:
                        return await asyncio.to_thread(_parse_gh_html_fallback_sync, html_resp.text)
                except Exception as exc:
                    logger.debug("GitHub HTML metadata fallback skipped for %s: %s", full_name, exc)
                return description, stars

            async def _fetch_issue() -> tuple[str, str]:
                if kind not in ("issue", "pull") or not number:
                    return "", ""
                try:
                    ir = await safe_http_get(
                        client,
                        f"https://api.github.com/repos/{full_name}/issues/{number}",
                        max_bytes=_MAX_GH_BYTES,
                        headers=_GH_HEADERS,
                        timeout=15.0,
                    )
                    if ir.status_code == 200:
                        ij = json.loads(ir.text)
                        return str(ij.get("title") or "").strip(), str(ij.get("body") or "").strip()
                except Exception as exc:
                    logger.debug("GitHub issue fetch skipped for %s#%s: %s", full_name, number, exc)
                return "", ""

            async def _fetch_readme() -> tuple[str, str]:
                raw_headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/plain,*/*"}

                async def _probe(br: str, fn: str) -> str:
                    try:
                        rr = await safe_http_get(
                            client,
                            f"https://raw.githubusercontent.com/{full_name}/{br}/{fn}",
                            max_bytes=_MAX_GH_BYTES,
                            headers=raw_headers,
                            timeout=15.0,
                        )
                        if rr.status_code == 200:
                            readme_txt = rr.text.strip()
                            if len(readme_txt) >= 30:
                                return readme_txt
                    except Exception:
                        pass
                    return ""

                # Fast primary probe (covers ~99% of repositories in 1 request)
                primary = await _probe(default_branch, "README.md")
                if primary:
                    return primary, default_branch

                # Fallback: probe alternate filenames on default branch in parallel, then fallback branches
                alt_filenames = ("README_zh.md", "readme.md", "README.rst")
                alt_results = await asyncio.gather(*(_probe(default_branch, fn) for fn in alt_filenames))
                for txt in alt_results:
                    if txt:
                        return txt, default_branch

                fallback_branches = [b for b in ("main", "master") if b != default_branch]
                all_filenames = ("README.md", "README_zh.md", "readme.md", "README.rst")
                for br in fallback_branches:
                    br_results = await asyncio.gather(*(_probe(br, fn) for fn in all_filenames))
                    for txt in br_results:
                        if txt:
                            return txt, br
                return "", default_branch

            async def _fetch_release() -> str:
                try:
                    rel_url = (
                        f"https://api.github.com/repos/{full_name}/releases/tags/{urllib.parse.quote(rel_tag, safe='')}"
                        if rel_tag
                        else f"https://api.github.com/repos/{full_name}/releases/latest"
                    )
                    rel_resp = await safe_http_get(
                        client,
                        rel_url,
                        max_bytes=_MAX_GH_BYTES,
                        headers=_GH_HEADERS,
                        timeout=15.0,
                    )
                    if rel_resp.status_code == 200:
                        rel = json.loads(rel_resp.text)
                        tag = str(rel.get("tag_name") or "").strip()
                        rbody = str(rel.get("body") or "").strip()
                        if tag:
                            return f"版本：{tag}\n{rbody[:2000]}".strip()
                except Exception:
                    pass
                return ""

            html_res, issue_res, readme_res, release_res = await asyncio.gather(
                _fetch_html_meta(),
                _fetch_issue(),
                _fetch_readme(),
                _fetch_release(),
                return_exceptions=True,
            )
            if not isinstance(html_res, Exception):
                description, stars = html_res
            if not isinstance(issue_res, Exception):
                issue_title, issue_body = issue_res
            if not isinstance(readme_res, Exception):
                readme_text, default_branch = readme_res
            if not isinstance(release_res, Exception):
                release_text = release_res

        final_title = (
            f"{full_name} #{number}: {issue_title}" if issue_title else f"GitHub · {full_name}"
        )
        meta_bits = []
        if stars is not None:
            meta_bits.append(f"⭐ {stars:,}")
        if language:
            meta_bits.append(f"语言：{language}")
        if license_name and license_name != "NOASSERTION":
            meta_bits.append(f"协议：{license_name}")
        if topics:
            meta_bits.append(f"标签：{', '.join(topics)}")

        sections = [f"项目名称：{full_name}", f"项目地址：{url or repo_url}"]
        if meta_bits:
            sections.append("仓库指标：" + " | ".join(meta_bits))
        if description:
            sections.append(f"一句话简介：{description}")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if issue_body:
            sections.append(f"{'PR' if kind == 'pull' else 'Issue'} #{number}（{issue_title}）：\n{issue_body[:8000]}")
        if release_text:
            sections.append(f"最新 Release 动态：\n{release_text}")
        if readme_text:
            sections.append(f"README 文档：\n{readme_text[:15000]}")

        degraded_reason = None
        if not readme_text and not issue_body and not description:
            degraded_reason = "github_content_unavailable"
            sections.append("【说明】未能读取该 GitHub 仓库的公开 README（可能是私有仓库或网络受限）。")

        return ParsedContent(
            source_type=self.source_type,
            title=final_title,
            content="\n\n".join(sections),
            meta={
                "owner": owner,
                "repo": repo,
                "full_name": full_name,
                "url": url or repo_url,
                "stars": stars,
                "language": language,
                "license": license_name,
                "topics": topics,
                "default_branch": default_branch,
                "has_readme": bool(readme_text),
            },
            degraded_reason=degraded_reason,
        )
