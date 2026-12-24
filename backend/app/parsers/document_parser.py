from __future__ import annotations

import asyncio
import copy
import io
import logging
import os
import re
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

from lxml import etree

from app.models.domain import ParsedContent, SourceType
from app.parsers.base import BaseParser, ParseInput, ParserContext
from app.parsers.image_parser import ImageParser

logger = logging.getLogger(__name__)

SUPPORTED_DOC_EXTENSIONS = frozenset(
    {
        ".pdf", ".docx", ".md", ".markdown", ".txt", ".csv", ".tsv",
        ".json", ".yaml", ".yml", ".xml", ".html", ".htm", ".log",
        ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".sql", ".sh",
    }
)
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})

MAX_PDF_PAGES = 60
MAX_DOC_CHARS = 18000
MAX_DOCX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # Anti-ZIP-bomb guard (50 MB)


def _read_zip_member_bounded(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int, budget: list[int], *, discard: bool = False,
) -> bytes:
    """Charge actual output to a shared remaining budget, including during DOCX validation."""
    limit = min(max_bytes, budget[0])
    if info.file_size > limit:
        raise ValueError("ZIP 解压体积过大")
    # ZipExtFile truncates to file_size before reporting EOF. Probe one byte
    # beyond the allowance on a copy, preserving the original for comparison.
    # Only stored and deflated members support bounded output in zipfile.
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("不支持的 ZIP 压缩方法")
    probe = copy.copy(info)
    probe.file_size = limit + 1
    out = bytearray()
    size = 0
    try:
        with zf.open(probe) as stream:
            while chunk := stream.read(min(65536, limit + 1 - size)):
                size += len(chunk)
                budget[0] -= len(chunk)
                if size > limit:
                    raise ValueError("ZIP 解压体积过大")
                if not discard:
                    out.extend(chunk)
    except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
        raise ValueError("ZIP 数据损坏") from exc
    if size != info.file_size:
        raise ValueError("ZIP 成员长度不一致")
    return bytes(out)


def is_document_filename(filename: str | None) -> bool:
    if not filename:
        return False
    return Path(filename.strip()).suffix.lower() in SUPPORTED_DOC_EXTENSIONS


def _is_image_bytes(raw_bytes: bytes) -> bool:
    return (
        raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or raw_bytes.startswith(b"\xff\xd8\xff")
        or (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP")
        or raw_bytes.startswith((b"GIF87a", b"GIF89a", b"BM"))
    )


def _safe_doc_filename(filename: str, fallback_ext: str = ".txt") -> str:
    base = Path(filename or f"document{fallback_ext}").name
    raw_ext = Path(base).suffix.lower()
    clean_ext = re.sub(r"[^a-z0-9.]", "", raw_ext)[:12]
    if not clean_ext or not clean_ext.startswith(".") or clean_ext == "." or clean_ext.count(".") > 1:
        clean_ext = fallback_ext
    stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", Path(base).stem).strip("._ ") or "doc"
    return f"{stem[:48]}{clean_ext}"


def _infer_extension_from_bytes(raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"%PDF-"):
        return ".pdf"
    if raw_bytes.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                if "word/document.xml" in zf.namelist():
                    return ".docx"
        except Exception:
            pass
    return ".txt"


def _looks_binary(raw_bytes: bytes) -> bool:
    sample = raw_bytes[:4096]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    non_text = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return (non_text / len(sample)) > 0.15


def extract_text_from_document_bytes(raw_bytes: bytes, filename: str) -> tuple[str, dict, str | None]:
    """Extract readable text from PDF, DOCX, Markdown, TXT, CSV, JSON, or code files.

    Returns (extracted_text, meta, optional_degraded_reason).
    """
    raw_ext = Path(filename or "").suffix.lower()
    ext = raw_ext if raw_ext in SUPPORTED_DOC_EXTENSIONS else _infer_extension_from_bytes(raw_bytes)
    meta: dict = {"ext": ext or ".txt", "size_bytes": len(raw_bytes)}

    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw_bytes))
        total_pages = len(reader.pages)
        meta["pages"] = total_pages
        parts: list[str] = []
        acc_len = 0
        for idx, page in enumerate(reader.pages[:MAX_PDF_PAGES], start=1):
            try:
                page_text = (page.extract_text() or "").strip()
            except Exception:
                page_text = ""
            if page_text:
                chunk = f"--- 第 {idx} 页 ---\n{page_text}"
                parts.append(chunk)
                acc_len += len(chunk)
                if acc_len >= MAX_DOC_CHARS:
                    break
        return "\n\n".join(parts).strip(), meta, None

    if ext == ".docx":
        # Single-pass bounded decompression (anti-ZIP-bomb): validate every member once and retain only word/document.xml
        doc_xml_bytes: bytes | None = None
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            infos = zf.infolist()
            total_uncompressed = sum(max(0, info.file_size) for info in infos)
            if len(infos) > 2000 or total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ValueError("DOCX 解压体积过大，已跳过解析")

            budget = [MAX_DOCX_UNCOMPRESSED_BYTES]
            for info in infos:
                if info.is_dir():
                    continue
                is_main_doc = info.filename == "word/document.xml"
                member_bytes = _read_zip_member_bounded(
                    zf,
                    info,
                    MAX_DOCX_UNCOMPRESSED_BYTES,
                    budget,
                    discard=not is_main_doc,
                )
                if is_main_doc:
                    doc_xml_bytes = member_bytes

        if not doc_xml_bytes:
            raise ValueError("DOCX 缺少 word/document.xml")

        xml_parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
        root = etree.fromstring(doc_xml_bytes, parser=xml_parser)
        ns = (
            root.tag.split("}", 1)[0][1:]
            if isinstance(root.tag, str) and root.tag.startswith("{")
            else "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        )
        w_body = f"{{{ns}}}body"
        w_p = f"{{{ns}}}p"
        w_tbl = f"{{{ns}}}tbl"
        w_tr = f"{{{ns}}}tr"
        w_tc = f"{{{ns}}}tc"
        w_t = f"{{{ns}}}t"
        w_tab = f"{{{ns}}}tab"
        w_br = f"{{{ns}}}br"
        w_cr = f"{{{ns}}}cr"

        def _para_text(p_el: etree._Element) -> str:
            parts_p: list[str] = []
            for node in p_el.iter():
                tag = node.tag
                if tag == w_t and node.text:
                    parts_p.append(node.text)
                elif tag == w_tab:
                    parts_p.append("\t")
                elif tag in (w_br, w_cr):
                    parts_p.append("\n")
            return "".join(parts_p)

        body_el = root.find(w_body)
        lines: list[str] = []
        acc_len = 0
        para_count = 0
        if body_el is not None:
            top_paragraphs = [el for el in body_el if el.tag == w_p]
            para_count = len(top_paragraphs)
            for p_el in top_paragraphs:
                t = _para_text(p_el).strip()
                if t:
                    lines.append(t)
                    acc_len += len(t) + 1
                    if acc_len >= MAX_DOC_CHARS:
                        break
            if acc_len < MAX_DOC_CHARS:
                for tbl_el in body_el:
                    if tbl_el.tag != w_tbl:
                        continue
                    for tr_el in tbl_el.findall(w_tr):
                        cells: list[str] = []
                        for tc_el in tr_el.findall(w_tc):
                            cell_txt = "\n".join(_para_text(p) for p in tc_el.findall(w_p)).strip()
                            cells.append(cell_txt.replace("\n", " "))
                        if any(cells):
                            line = " | ".join(cells)
                            lines.append(line)
                            acc_len += len(line) + 1
                            if acc_len >= MAX_DOC_CHARS:
                                break
                    if acc_len >= MAX_DOC_CHARS:
                        break
        meta["paragraphs"] = para_count
        return "\n".join(lines).strip(), meta, None

    # Reject binary blobs (e.g. .zip, .xlsx, .exe) instead of decoding as latin-1 mojibake
    if _looks_binary(raw_bytes):
        return "", meta, "document_unsupported_binary"

    # Plain text / Markdown / code / CSV / JSON
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return "", meta, "document_unsupported_binary"
    return text.strip(), meta, None


def _read_doc_if_exists_sync(full_path: Path) -> bytes | None:
    return full_path.read_bytes() if full_path.exists() else None


def _persist_doc_sync(media_root: Path, rel_path: str, raw_bytes: bytes) -> None:
    out_file = media_root / rel_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_name(out_file.name + ".tmp")
    tmp.write_bytes(raw_bytes)
    os.replace(tmp, out_file)


def _persist_doc_if_missing_sync(media_root: Path, rel_path: str, raw_bytes: bytes) -> None:
    if not (media_root / rel_path).exists():
        _persist_doc_sync(media_root, rel_path, raw_bytes)


class DocumentParser(BaseParser):
    """Parses uploaded or WeChat-forwarded PDF, DOCX, Markdown, TXT, and code documents."""

    source_type = SourceType.DOCUMENT

    def can_handle(self, url: str | None, explicit_source_type: str | None = None) -> bool:
        return explicit_source_type == SourceType.DOCUMENT

    async def parse(self, data: ParseInput, ctx: ParserContext) -> ParsedContent:
        raw_bytes = data.media_bytes
        existing_rel = data.media_path
        extra = data.extra_meta or {}
        filename = str(extra.get("filename") or "").strip()

        if raw_bytes is None and existing_rel:
            full_path = ctx.media_root / existing_rel
            loaded = await asyncio.to_thread(_read_doc_if_exists_sync, full_path)
            if loaded is not None:
                raw_bytes = loaded
                if not filename:
                    filename = full_path.name

        if raw_bytes is None and extra.get("wecom_kf_media_id") and ctx.wecom_kf_connector:
            try:
                if hasattr(ctx.wecom_kf_connector, "download_media_with_filename"):
                    raw_bytes, cd_filename = await ctx.wecom_kf_connector.download_media_with_filename(
                        str(extra["wecom_kf_media_id"])
                    )
                    if cd_filename and not filename:
                        filename = cd_filename
                else:
                    raw_bytes = await ctx.wecom_kf_connector.download_media(str(extra["wecom_kf_media_id"]))
            except Exception as exc:
                logger.warning("WeCom KF document download failed: %s", exc)

        if not raw_bytes:
            return ParsedContent(
                source_type=self.source_type,
                title=filename or str(extra.get("card_title") or "文档解析失败"),
                content=data.user_note or "未能读取文档内容，请重新上传或转发。",
                meta={"filename": filename or "document"},
                degraded_reason="document_missing",
            )

        # If a WeChat-forwarded "file" turns out to be an original image (.png/.jpg/.webp),
        # hand it off directly to ImageParser so Vision LLM reads it instead of decoding binary!
        if Path(filename).suffix.lower() in IMAGE_EXTENSIONS or _is_image_bytes(raw_bytes):
            img_parser = ImageParser()
            img_input = ParseInput(
                item_id=data.item_id,
                source_type=SourceType.IMAGE,
                raw_text=data.raw_text,
                user_note=data.user_note or (f"原图文件：{filename}" if filename else None),
                media_bytes=raw_bytes,
                media_path=existing_rel,
                extra_meta=extra,
            )
            return await img_parser.parse(img_input, ctx)

        inferred_ext = _infer_extension_from_bytes(raw_bytes)
        if not filename:
            base_title = str(extra.get("card_title") or "微信转发文档").strip()
            filename = (
                base_title
                if Path(base_title).suffix.lower() in SUPPORTED_DOC_EXTENSIONS
                else f"{base_title}{inferred_ext}"
            )
        elif Path(filename).suffix.lower() not in SUPPORTED_DOC_EXTENSIONS and inferred_ext in (".pdf", ".docx"):
            filename = f"{filename}{inferred_ext}"

        # Persist document locally for reparse / download / cleanup
        reuse_existing = bool(existing_rel and "_raw." not in existing_rel)
        if reuse_existing and existing_rel:
            rel_path = existing_rel.replace("\\", "/")
            await asyncio.to_thread(_persist_doc_if_missing_sync, ctx.media_root, rel_path, raw_bytes)
        else:
            now = datetime.now(timezone.utc)
            safe_name = _safe_doc_filename(filename, fallback_ext=inferred_ext)
            rel_path = f"{now.year:04d}/{now.month:02d}/{data.item_id}_{safe_name}"
            await asyncio.to_thread(_persist_doc_sync, ctx.media_root, rel_path, raw_bytes)

        extracted = ""
        doc_meta: dict = {"filename": filename}
        degraded_reason: str | None = None
        try:
            extracted, extra_doc_meta, extract_degraded = await asyncio.to_thread(
                extract_text_from_document_bytes,
                raw_bytes,
                filename,
            )
            doc_meta.update(extra_doc_meta)
            degraded_reason = extract_degraded
        except Exception as exc:
            logger.warning("Document text extraction failed for %s: %s", filename, exc)
            degraded_reason = "document_parse_failed"

        if not extracted and not degraded_reason:
            degraded_reason = "document_no_text"

        sections = [f"文档文件名：{filename}"]
        if doc_meta.get("pages"):
            sections.append(f"总页数：{doc_meta['pages']} 页")
        if data.user_note:
            sections.append(f"用户批注：{data.user_note}")
        if extracted:
            sections.append(f"文档正文内容：\n{extracted[:MAX_DOC_CHARS]}")
        elif degraded_reason == "document_unsupported_binary":
            sections.append("【说明】该文件属于二进制格式（如压缩包或旧版表格），暂不支持直接提取纯文本，建议导出 PDF 或截图重点页投递。")
        else:
            sections.append("【说明】未能从该文档提取出可读文字（可能是纯图片扫描版 PDF），建议截图重点页投递。")

        return ParsedContent(
            source_type=self.source_type,
            title=Path(filename).stem[:36] or "文档情报",
            content="\n\n".join(sections),
            media_path=rel_path,
            meta=doc_meta,
            degraded_reason=degraded_reason,
        )
