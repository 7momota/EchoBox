from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from app.core.url_norm import normalize_url
from app.parsers.document_parser import IMAGE_EXTENSIONS, _is_image_bytes, _read_zip_member_bounded, is_document_filename
from app.parsers.voice_parser import is_audio_filename

MAX_ZIP_ENTRIES = 100
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 35 * 1024 * 1024  # 35 MB anti-ZIP-bomb guard
MAX_CHAT_TEXT_BYTES = 512 * 1024  # 512 KB
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MB per extracted media/doc
MAX_EXTRACTED_URLS = 10
MAX_EXTRACTED_FILES = 10

_NON_ARCHIVE_ZIP_EXTS = frozenset(
    {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".apk", ".jar", ".xpi"}
)
_NON_ARCHIVE_ZIP_MARKERS = frozenset(
    {"word/document.xml", "xl/workbook.xml", "ppt/presentation.xml", "AndroidManifest.xml"}
)
_CHAT_TXT_NAMES = frozenset(
    {"聊天记录.txt", "chat_history.txt", "chathistory.txt", "chat.txt", "messages.txt"}
)

_URL_RE = re.compile(r"https?://[^\s<>\"'\]）【】《》「」，。！？；、\u4e00-\u9fff]+", re.IGNORECASE)
_LINK_PREFIX_RE = re.compile(
    r"^[·•\-\*\s]*(?:\[(?:链接|文章|视频|小程序|分享|网页|音乐|链接卡片)\]\s*)+",
    re.IGNORECASE,
)
_PLACEHOLDER_LINE_RE = re.compile(
    r"^[·•\-\*\s]*(?:\[(?:图片|文件|语音|视频|动画表情|表情|位置|名片|通话|合并转发|聊天记录|系统消息)\][^/\r\n]{0,40})+$"
)
_TIMESTAMP_HEADER_RE = re.compile(
    r"^(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*)?\d{1,2}:\d{2}(?::\d{2})?$"
)
_SENDER_HEADER_RE = re.compile(
    r"^[^\r\n:：]{1,32}\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?[:：]?$"
)
_TRAILING_URL_PUNCT = ".,;!?，。；！？）】》'\""


@dataclass
class ExtractedUrlEntry:
    url: str
    title: str = ""
    raw_line: str = ""


@dataclass
class ExtractedFileEntry:
    filename: str
    data: bytes
    kind: str  # "image" | "document" | "audio"


@dataclass
class UnpackedWeChatZip:
    is_chat_export: bool = False
    mode: str = "none"  # "urls" | "files" | "chat_text" | "none"
    urls: list[ExtractedUrlEntry] = field(default_factory=list)
    files: list[ExtractedFileEntry] = field(default_factory=list)
    chat_text: str = ""
    title: str = ""
    extra_prose: str = ""


def _decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        return name.encode("cp437").decode("utf-8")
    except Exception:
        pass
    try:
        return name.encode("cp437").decode("gb18030")
    except Exception:
        return name


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_extracted_url(raw_url: str) -> str:
    return raw_url.strip().rstrip(_TRAILING_URL_PUNCT)


def is_zip_archive(filename: str | None, content_type: str | None, raw_bytes: bytes) -> bool:
    """Detect genuine ZIP archives while excluding Office/APK/EPUB container formats."""
    ext = Path((filename or "").strip()).suffix.lower()
    if ext in _NON_ARCHIVE_ZIP_EXTS:
        return False
    if not raw_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return False
    ct = (content_type or "").lower()
    if ext == ".zip" or ct in ("application/zip", "application/x-zip-compressed", "application/x-zip"):
        return True
    # Extensionless ZIP payload: inspect entries to ensure it is not a DOCX/XLSX/PPTX/APK
    if not ext:
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                names = set(zf.namelist()[:64])
                if names & _NON_ARCHIVE_ZIP_MARKERS:
                    return False
                return True
        except Exception:
            return False
    return False


def _is_chat_txt_candidate(member_name: str, zip_filename: str, total_txt_count: int) -> bool:
    base = Path(member_name).name.lower()
    if not base.endswith(".txt"):
        return False
    if base in _CHAT_TXT_NAMES or base.startswith("聊天记录") or base.startswith("chathistory"):
        return True
    zip_base = Path((zip_filename or "").strip()).name.lower()
    if (zip_base.startswith("聊天记录") or zip_base.startswith("chathistory") or "chat" in zip_base) and total_txt_count == 1:
        return True
    return False


def parse_wechat_chat_text(text: str) -> tuple[list[ExtractedUrlEntry], list[str], str]:
    """Parse WeChat exported `聊天记录.txt` into extracted URLs, substantial prose lines, and clean text."""
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
    non_empty = [ln for ln in lines if ln]

    urls: list[ExtractedUrlEntry] = []
    seen_norm: set[str] = set()
    prose_lines: list[str] = []
    skip_next = False

    for idx, line in enumerate(non_empty):
        if skip_next:
            skip_next = False
            continue

        url_matches = list(_URL_RE.finditer(line))
        if url_matches:
            if len(urls) < MAX_EXTRACTED_URLS:
                # Extract title text before first URL, stripping WeChat `·[链接]` marker
                prefix = line[: url_matches[0].start()].strip()
                cleaned_title = _LINK_PREFIX_RE.sub("", prefix).strip(" :-—·•\t")
                for m in url_matches:
                    u = _clean_extracted_url(m.group(0))
                    if not u:
                        continue
                    norm = normalize_url(u) or u
                    if norm in seen_norm:
                        continue
                    seen_norm.add(norm)
                    urls.append(ExtractedUrlEntry(url=u, title=cleaned_title[:120], raw_line=line))
                    if len(urls) >= MAX_EXTRACTED_URLS:
                        break
            continue

        # Handle two-line WeChat format: `·[链接] 标题` followed by standalone URL on next line
        if _LINK_PREFIX_RE.match(line) and idx + 1 < len(non_empty):
            next_line = non_empty[idx + 1]
            m_next = _URL_RE.fullmatch(next_line)
            if m_next:
                u = _clean_extracted_url(m_next.group(0))
                norm = normalize_url(u) or u
                if norm not in seen_norm and len(urls) < MAX_EXTRACTED_URLS:
                    seen_norm.add(norm)
                    cleaned_title = _LINK_PREFIX_RE.sub("", line).strip(" :-—·•\t")
                    urls.append(
                        ExtractedUrlEntry(
                            url=u,
                            title=cleaned_title[:120],
                            raw_line=f"{line} {u}",
                        )
                    )
                skip_next = True
                continue

        if _PLACEHOLDER_LINE_RE.match(line) or _TIMESTAMP_HEADER_RE.match(line) or _SENDER_HEADER_RE.match(line):
            continue
        prose_lines.append(line)

    cleaned_full = "\n".join(non_empty).strip()
    return urls, prose_lines, cleaned_full


def unpack_wechat_chat_zip(raw_bytes: bytes, filename: str = "") -> UnpackedWeChatZip:
    """Safely inspect a ZIP file and unpack WeChat chat export links, media, or conversation text."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except Exception:
        return UnpackedWeChatZip()

    with zf:
        try:
            return _unpack_members(zf, filename)
        except (ValueError, zipfile.BadZipFile, EOFError):
            return UnpackedWeChatZip()


def _peek_zip_member_head(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int = 16) -> bytes:
    """Safely read at most `max_bytes` from a ZIP member for magic-byte sniffing without full decompression."""
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return b""
    try:
        with zf.open(info) as stream:
            return stream.read(max_bytes)
    except Exception:
        return b""


def _classify_attachment_ext(base: str) -> str | None:
    """Return preliminary kind from filename extension, '' for extensionless sniff, or None to skip."""
    ext = Path(base).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    # WeChat chat exports wrap videos as .mp4; exclude .mp4 from audio attachments so videos don't exhaust budget
    if ext != ".mp4" and is_audio_filename(base):
        return "audio"
    if is_document_filename(base):
        return "document"
    if not ext:
        return ""
    return None


def _unpack_members(zf: zipfile.ZipFile, filename: str) -> UnpackedWeChatZip:
    budget = [MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES]
    sample = None
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if not infos or len(zf.infolist()) > MAX_ZIP_ENTRIES:
        return UnpackedWeChatZip()

    decoded_entries: list[tuple[zipfile.ZipInfo, str, str]] = []
    for info in infos:
        dec_name = _decode_zip_member_name(info).replace("\\", "/")
        if dec_name.startswith("__MACOSX/") or "/__MACOSX/" in dec_name:
            continue
        base = Path(dec_name).name
        if not base or base.startswith("._"):
            continue
        decoded_entries.append((info, dec_name, base))

    if not decoded_entries:
        return UnpackedWeChatZip()

    # Pre-check declared uncompressed size across eligible entries only (skipping .mp4/.silk/.dat videos/blobs)
    eligible_uncompressed = sum(
        max(0, info.file_size)
        for info, _, base in decoded_entries
        if _classify_attachment_ext(base) is not None
    )
    if eligible_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
        return UnpackedWeChatZip()

    txt_entries = [e for e in decoded_entries if e[2].lower().endswith(".txt")]
    chat_txt_entry: tuple[zipfile.ZipInfo, str, str] | None = None
    for entry in txt_entries:
        if _is_chat_txt_candidate(entry[1], filename, len(txt_entries)):
            chat_txt_entry = entry
            break

    # Fallback: single .txt in a small archive whose content looks like a WeChat export
    if chat_txt_entry is None and len(txt_entries) == 1 and len(decoded_entries) <= 15:
        cand_info, cand_name, cand_base = txt_entries[0]
        if cand_info.file_size <= MAX_CHAT_TEXT_BYTES:
            sample = _decode_text_bytes(_read_zip_member_bounded(zf, cand_info, MAX_CHAT_TEXT_BYTES, budget))
            if (
                _LINK_PREFIX_RE.search(sample)
                or _PLACEHOLDER_LINE_RE.search(sample)
                or ("聊天记录" in filename)
            ):
                chat_txt_entry = (cand_info, cand_name, cand_base)

    if chat_txt_entry is None:
        return UnpackedWeChatZip(is_chat_export=False, mode="none")

    chat_info, _, _ = chat_txt_entry
    if chat_info.file_size > MAX_CHAT_TEXT_BYTES:
        return UnpackedWeChatZip(is_chat_export=True, mode="none")

    raw_txt = sample if sample is not None else _decode_text_bytes(
        _read_zip_member_bounded(zf, chat_info, MAX_CHAT_TEXT_BYTES, budget)
    )
    urls, prose_lines, cleaned_full = parse_wechat_chat_text(raw_txt)

    # Collect non-chat attachments inside the same ZIP (filter by extension / 16-byte magic BEFORE decompressing!)
    extracted_files: list[ExtractedFileEntry] = []
    for info, _, base in decoded_entries:
        if info is chat_info:
            continue
        if info.file_size <= 0 or info.file_size > MAX_ATTACHMENT_BYTES:
            continue
        if len(extracted_files) >= MAX_EXTRACTED_FILES:
            break
        kind_hint = _classify_attachment_ext(base)
        if kind_hint is None:
            continue
        if kind_hint == "":
            head = _peek_zip_member_head(zf, info, 16)
            if not _is_image_bytes(head):
                continue
            kind_hint = "image"

        data = _read_zip_member_bounded(zf, info, MAX_ATTACHMENT_BYTES, budget)
        if kind_hint == "image" or _is_image_bytes(data):
            extracted_files.append(ExtractedFileEntry(filename=base, data=data, kind="image"))
        elif kind_hint == "audio":
            extracted_files.append(ExtractedFileEntry(filename=base, data=data, kind="audio"))
        elif kind_hint == "document":
            extracted_files.append(ExtractedFileEntry(filename=base, data=data, kind="document"))

    prose_chars = sum(len(ln) for ln in prose_lines)
    extra_prose = "\n".join(prose_lines).strip()

    # Case 1: Pure link share(s) (1..N links, no binary attachments, little or no surrounding chat prose)
    if urls and not extracted_files and prose_chars < 240 and len(prose_lines) <= 3:
        return UnpackedWeChatZip(
            is_chat_export=True,
            mode="urls",
            urls=urls,
            chat_text=cleaned_full,
            title=urls[0].title or Path(filename).stem[:36],
            extra_prose=extra_prose,
        )

    # Case 2: Pure media / file share(s) wrapped inside WeChat chat export ZIP
    if extracted_files and not urls and prose_chars < 120:
        return UnpackedWeChatZip(
            is_chat_export=True,
            mode="files",
            files=extracted_files,
            chat_text=cleaned_full,
            title=extracted_files[0].filename,
            extra_prose=extra_prose,
        )

    # Case 3: Genuine multi-message chat conversation (possibly with URLs and/or attachments)
    if cleaned_full:
        first_meaningful = (prose_lines[0] if prose_lines else (urls[0].title if urls else ""))[:36]
        title = first_meaningful or "微信聊天记录"
        return UnpackedWeChatZip(
            is_chat_export=True,
            mode="chat_text",
            urls=urls,
            files=extracted_files,
            chat_text=cleaned_full,
            title=title,
            extra_prose=extra_prose,
        )

    return UnpackedWeChatZip(is_chat_export=True, mode="none")
