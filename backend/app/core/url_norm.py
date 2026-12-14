from __future__ import annotations

import re
import urllib.parse

# Query parameters strictly used for analytics/sharing tracking (stripped for URL deduplication)
_TRACKING_PARAM_EXACT = frozenset(
    {
        "vd_source",
        "spm_id_from",
        "from_spmid",
        "share_source",
        "share_medium",
        "share_plat",
        "share_session_id",
        "share_tag",
        "share_times",
        "share_from",
        "share_id",
        "share_from_user_hidden",
        "bbid",
        "buvid",
        "ts",
        "unique_k",
        "mid",
        "up_id",
        "is_story_h5",
        "xhsshare",
        "xsec_source",
        "xsec_token",
        "appuid",
        "apptime",
        "si",
        "feature",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "igshid",
        "ref",
        "ref_src",
        "ref_url",
        "chksm",
        "scene",
        "subscene",
        "clicktime",
        "enterid",
        "mpshare",
        "srcid",
        "sharer_shareinfo",
        "sharer_shareinfo_first",
        "from",
        "isappinstalled",
        "is_share",
        "hy_source",
        "source",
        "s",
        "t",
        "seid",
        "plat_id",
        "start_progress",
        "from_source",
        "msource",
        "bsource",
    }
)
_TRACKING_PREFIXES = ("utm_", "spm_", "share_", "wx_", "xhs_")

_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_HEYBOX_PATH_RE = re.compile(r"/app/bbs/link/([0-9A-Za-z]+)", re.IGNORECASE)
_YT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
_X_STATUS_RE = re.compile(r"^/([^/]+)/status/(\d+)", re.IGNORECASE)
_XHS_NOTE_RE = re.compile(r"/(?:explore|discovery/item|notes)/([0-9a-fA-F]{16,32})")
_ZHIHU_ANS_RE = re.compile(r"^/question/(\d+)/answer/(\d+)")
_ZHIHU_P_RE = re.compile(r"^/p/(\d+)")
_DOUYIN_PATH_RE = re.compile(r"/(?:share/)?(video|note|slides)/(\d{15,22})", re.IGNORECASE)
_DOUYIN_ID_RE = re.compile(r"^\d{15,22}$")


def _is_tracking_param(key: str, host: str) -> bool:
    k = key.strip().lower()
    if not k:
        return True
    # Keep WeChat MP `mid` and `sn` and `__biz` and `idx`
    if host.endswith("mp.weixin.qq.com") and k in ("__biz", "mid", "idx", "sn"):
        return False
    # Keep Bilibili `p` (part page)
    if (host == "bilibili.com" or host.endswith(".bilibili.com")) and k == "p":
        return False
    # Keep YouTube `v`, `list` (strip `t` timestamp for dedupe so same video at different sec deduplicates)
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com") and k in ("v", "list"):
        return False
    if k in _TRACKING_PARAM_EXACT:
        return True
    return any(k.startswith(pref) for pref in _TRACKING_PREFIXES)


def normalize_url(raw_url: str | None) -> str | None:
    """Produce a deterministic canonical URL for deduplication by stripping tracking params and normalizing platform paths."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    s = raw_url.strip()
    if not s:
        return None

    try:
        parsed = urllib.parse.urlparse(s)
    except Exception:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None

    host = parsed.hostname.lower().rstrip(".")
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    path = parsed.path or "/"
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

    # 1. HeyBox canonicalization
    if host == "xiaoheihe.cn" or host.endswith(".xiaoheihe.cn") or host == "heybox.cn" or host.endswith(".heybox.cn"):
        link_id = None
        for k, vals in qs.items():
            if k.lower() in ("link_id", "linkid") and vals:
                link_id = vals[0].strip()
                break
        if not link_id:
            m = _HEYBOX_PATH_RE.search(path)
            if m:
                link_id = m.group(1)
        if link_id and re.fullmatch(r"[0-9A-Za-z]+", link_id):
            return f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}"

    # 2. Bilibili canonicalization (keep ?p=N only when N > 1)
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        m = _BVID_RE.search(path)
        if m:
            bvid = m.group(1)
            p_raw = (qs.get("p") or ["1"])[0].strip()
            if p_raw.isdigit() and int(p_raw) > 1:
                return f"https://www.bilibili.com/video/{bvid}?p={int(p_raw)}"
            return f"https://www.bilibili.com/video/{bvid}"

    # 3. YouTube canonicalization
    if host in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        vid = None
        if host == "youtu.be":
            seg = path.strip("/").split("/")[0] if path.strip("/") else ""
            if _YT_ID_RE.fullmatch(seg):
                vid = seg
        else:
            if path.startswith("/watch"):
                v = (qs.get("v") or [""])[0].strip()
                if _YT_ID_RE.fullmatch(v):
                    vid = v
            else:
                for prefix in ("/shorts/", "/embed/", "/live/", "/v/"):
                    if path.startswith(prefix):
                        seg = path[len(prefix) :].split("/")[0]
                        if _YT_ID_RE.fullmatch(seg):
                            vid = seg
                        break
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"

    # 4. X / Twitter canonicalization
    if host in (
        "x.com", "www.x.com", "mobile.x.com",
        "twitter.com", "www.twitter.com", "mobile.twitter.com",
        "fxtwitter.com", "vxtwitter.com", "fixupx.com",
    ):
        m = _X_STATUS_RE.match(path)
        if m:
            return f"https://x.com/{m.group(1).lower()}/status/{m.group(2)}"

    # 5. Xiaohongshu canonicalization (strip xsec_token for dedupe)
    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"):
        m = _XHS_NOTE_RE.search(path)
        if m:
            return f"https://www.xiaohongshu.com/explore/{m.group(1)}"

    # 6. Zhihu canonicalization
    if host in ("zhihu.com", "www.zhihu.com", "m.zhihu.com"):
        m = _ZHIHU_ANS_RE.match(path)
        if m:
            return f"https://www.zhihu.com/question/{m.group(1)}/answer/{m.group(2)}"
    if host == "zhuanlan.zhihu.com":
        m = _ZHIHU_P_RE.match(path)
        if m:
            return f"https://zhuanlan.zhihu.com/p/{m.group(1)}"

    # 7. Douyin canonicalization
    if host == "douyin.com" or host.endswith(".douyin.com") or host == "iesdouyin.com" or host.endswith(".iesdouyin.com"):
        m = _DOUYIN_PATH_RE.search(path)
        if m:
            kind = m.group(1).lower()
            sub = "note" if kind in ("note", "slides") else "video"
            return f"https://www.douyin.com/{sub}/{m.group(2)}"
        for qk in ("modal_id", "aweme_id"):
            vals = qs.get(qk)
            if vals:
                cand = vals[0].strip()
                if _DOUYIN_ID_RE.fullmatch(cand):
                    sub = "note" if ("/note" in path.lower() or "/slides" in path.lower()) else "video"
                    return f"https://www.douyin.com/{sub}/{cand}"
        if host == "v.douyin.com":
            seg = path.strip("/").split("/")[0] if path.strip("/") else ""
            if seg:
                return f"https://v.douyin.com/{seg}"

    # Generic cleanup: strip tracking query params, drop fragment, normalize trailing slash
    kept_pairs: list[tuple[str, str]] = []
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if not _is_tracking_param(k, host):
            kept_pairs.append((k, v))
    kept_pairs.sort(key=lambda kv: (kv[0].lower(), kv[1]))
    clean_query = urllib.parse.urlencode(kept_pairs)

    clean_path = re.sub(r"/{2,}", "/", path)
    if len(clean_path) > 1:
        clean_path = clean_path.rstrip("/")

    netloc = f"{host}:{port}" if port else host
    return urllib.parse.urlunparse((scheme, netloc, clean_path, "", clean_query, ""))
