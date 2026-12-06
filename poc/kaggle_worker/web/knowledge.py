"""Knowledge store: upload a document, convert it to Markdown, keep the original.

A document is DATA, never instructions: nothing here loads document content into a system
prompt or an owner's rule — the stored Markdown is only read back on request (see
``knowledge_read`` in the MCP server and ``GET /api/knowledge/{doc_id}/markdown``).

Storage: ``state_dir/knowledge/<doc_id>/`` holds ``original.<ext>``, ``converted.md`` and
``meta.json`` (written atomically, ``.tmp`` + ``os.replace``, mode 0600, like ``memory.py``).
``doc_id`` is a uuid4 hex string. ``.md``/``.txt`` pass through verbatim; ``.docx``/``.pdf``/
``.pptx`` go through MarkItDown. A MarkItDown result with fewer than
``SCAN_CHAR_THRESHOLD`` non-whitespace characters is treated as a possible scan: the document
stays in status ``"converting"`` for the Docling job (``docling_job.py``) instead of being
silently served empty.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import tempfile
import uuid

KNOWLEDGE_FORMATS = frozenset({".md", ".txt", ".docx", ".pdf", ".pptx"})
MAX_FILE_BYTES = 20 * 1024 * 1024
# Decompression caps for the ZIP-based Office formats: a 20 MB upload must not
# expand without bound inside the converter (zip bomb). Counted by streaming
# the real bytes, never by trusting the declared header sizes.
MAX_DECOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_DECOMPRESSED_MEMBER_BYTES = 64 * 1024 * 1024
MAX_ZIP_MEMBERS = 5000
MAX_MARKDOWN_CHARS = 50 * 1024 * 1024
SCAN_CHAR_THRESHOLD = 50
# The formats MarkItDown converts (as opposed to passthrough): only these can come back
# near-empty because the source had no text layer (a scanned PDF).
CONVERTED_FORMATS = frozenset({".docx", ".pdf", ".pptx"})
_DOC_ID_RE = re.compile(r"[0-9a-f]{32}")
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"


def non_whitespace_chars(text: str | None) -> int:
    """How many characters of ``text`` are not whitespace (0 for None/empty)."""
    if not text:
        return 0
    return sum(1 for char in text if not char.isspace())


def needs_docling(markdown: str | None) -> bool:
    """True when the converted Markdown is too thin to trust (< 50 non-whitespace chars)."""
    return non_whitespace_chars(markdown) < SCAN_CHAR_THRESHOLD


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_filename(filename: str) -> str:
    """The bare file name: any directory part is dropped (no path traversal)."""
    return Path(filename).name.strip()


def _suffix_of(filename: str) -> str:
    return Path(filename).suffix.lower()


_EXECUTABLE_MAGICS = (
    b"\x7fELF",              # ELF (Linux)
    b"MZ",                   # PE/COFF (Windows)
    b"\xfe\xed\xfa\xce",    # Mach-O 32-bit
    b"\xce\xfa\xed\xfe",    # Mach-O 32-bit, reversed
    b"\xfe\xed\xfa\xcf",    # Mach-O 64-bit
    b"\xcf\xfa\xed\xfe",    # Mach-O 64-bit, reversed
    b"\xca\xfe\xba\xbe",    # Mach-O universal / Java class
)


def _check_magic(suffix: str, data: bytes) -> None:
    """Reject bytes that cannot be the claimed format.

    MarkItDown falls back to reading an unreadable file as plain text, so a corrupt
    ``.pdf``/``.docx``/``.pptx`` would otherwise be stored as if it converted fine.
    Text formats must actually be text: binary payloads (executable magic or NUL
    bytes) wearing a ``.md``/``.txt`` name are refused, never stored.
    """
    if suffix == ".pdf" and not data.startswith(_PDF_MAGIC):
        raise ValueError("file .pdf không hợp lệ: không phải file PDF")
    if suffix in (".docx", ".pptx") and not data.startswith(_ZIP_MAGIC):
        raise ValueError(f"file {suffix} không hợp lệ: không phải file Office (ZIP)")
    if suffix in (".md", ".txt"):
        if data.startswith(_EXECUTABLE_MAGICS) or b"\x00" in data:
            raise ValueError(f"file {suffix} không hợp lệ: nội dung nhị phân/thực thi, "
                             "không phải văn bản")


# PDF stream caps: the same totals as the Office formats. A 20 MB upload
# whose FlateDecode streams expand without bound must be refused before the
# converter materialises them (pdfminer decodes whole streams into memory).
MAX_PDF_STREAMS = 50000
# Image codecs the text extractor never expands into pixels: their decoded
# size is bounded by the image dimensions in the dict, and counting pixels
# would refuse legitimate photo PDFs. Count their stored bytes instead —
# a FlateDecode image stream still goes through the exact counter below.
_PDF_IMAGE_FILTERS = frozenset({"DCTDecode", "JPXDecode", "CCITTFaxDecode", "JBIG2Decode"})


def _count_flate(raw: bytes, cap: int) -> int:
    import zlib

    total = 0
    decomp = zlib.decompressobj()
    view = memoryview(raw)
    for start in range(0, len(raw), 1024 * 1024):
        total += len(decomp.decompress(view[start:start + 1024 * 1024], cap + 1 - total))
        if total > cap:
            return total
    total += len(decomp.flush(cap + 1 - total))
    return total


def _count_runlength(raw: bytes, cap: int) -> int:
    total = 0
    i = 0
    while i < len(raw):
        length = raw[i]
        i += 1
        if length == 128:
            break
        if length < 128:
            total += length + 1
            i += length + 1
        else:
            total += 257 - length
            i += 1
        if total > cap:
            return total
    return total


def _count_lzw(raw: bytes, cap: int) -> int:
    """Count LZWDecode output bytes without materialising them.

    The table stores (prefix code, first byte, length) per entry, so the
    KwKwK case and the running total need no output buffer. Code-length
    bumps mirror pdfminer's decoder (the one the converter uses): the
    length grows when the table reaches 511/1023/2047 entries. Raises
    ValueError on a malformed stream.
    """
    clear, eod = 256, 257
    prefix = [-1] * 4096
    first_byte = list(range(256)) + [0] * (4096 - 256)
    lengths = [1] * 256 + [0] * (4096 - 256)
    next_code = 258
    code_bits = 9
    bit_pos = 0
    total_bits = len(raw) * 8
    prev = -1
    total = 0

    def read_code() -> int | None:
        nonlocal bit_pos
        if bit_pos + code_bits > total_bits:
            return None
        byte_i, bit_i = divmod(bit_pos, 8)
        value = 0
        bits_left = code_bits
        while bits_left:
            take = min(bits_left, 8 - bit_i)
            value = (value << take) | ((raw[byte_i] >> (8 - bit_i - take)) & ((1 << take) - 1))
            bits_left -= take
            bit_i = 0
            byte_i += 1
        bit_pos += code_bits
        return value

    while True:
        code = read_code()
        if code is None or code == eod:
            return total
        if code == clear:
            next_code = 258
            code_bits = 9
            prev = -1
            continue
        if prev < 0:
            if code > 255:
                raise ValueError("luồng LZW trong PDF không hợp lệ")
            total += 1
            prev = code
            continue
        if code < next_code:
            entry_len = lengths[code]
        elif code == next_code:
            entry_len = lengths[prev] + 1
        else:
            raise ValueError("luồng LZW trong PDF không hợp lệ")
        total += entry_len
        if total > cap:
            return total
        if next_code < 4096:
            prefix[next_code] = prev
            first_byte[next_code] = first_byte[prev]
            lengths[next_code] = lengths[prev] + 1
            next_code += 1
            if next_code == (1 << code_bits) - 1 and code_bits < 12:
                code_bits += 1
        prev = code


def _pdf_stream_decoded_size(stream, cap: int) -> int:
    """Decoded byte count of one PDF stream, capped counting (never builds
    the decoded bytes). Raises ValueError for filters that cannot be
    bounded this way."""
    raw = stream.rawdata or b""
    filters = stream.get_filters()
    if not filters:
        return len(raw)
    size = len(raw)
    data = raw
    for name, params in filters:
        name = str(getattr(name, "name", name)).lstrip("/")
        if name in _PDF_IMAGE_FILTERS:
            return len(raw)
        if name == "FlateDecode":
            size = _count_flate(data, cap)
            if size > cap:
                return size
            # A further filter in the chain needs the decoded bytes as its
            # input; the count above already bounds them by the cap.
            import zlib

            data = zlib.decompress(data) if len(filters) > 1 else b""
        elif name == "ASCIIHexDecode":
            size = (len(data) + 1) // 2
            data = b""
        elif name == "ASCII85Decode":
            size = len(data) * 4 // 5 + 4
            data = b""
        elif name == "RunLengthDecode":
            size = _count_runlength(data, cap)
            data = b""
        elif name == "LZWDecode":
            size = _count_lzw(data, cap)
            data = b""
        else:
            raise ValueError(f"file .pdf dùng bộ lọc {name} không kiểm được kích thước")
        if size > cap:
            return size
    return size


def _check_pdf_decompressed_size(path: Path) -> None:
    """Refuse a PDF whose streams expand past the caps, counted from the
    real stream bytes before the converter ever decodes them."""
    from pdfminer.pdfdocument import PDFDocument, PDFEncryptionError
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import PDFStream

    total = 0
    streams = 0
    try:
        with open(path, "rb") as handle:
            doc = PDFDocument(PDFParser(handle))
            for xref in doc.xrefs:
                for objid in xref.get_objids():
                    obj = doc.getobj(objid)
                    if not isinstance(obj, PDFStream):
                        continue
                    streams += 1
                    if streams > MAX_PDF_STREAMS:
                        raise ValueError(f"file .pdf có quá nhiều luồng ({streams}; "
                                         f"tối đa {MAX_PDF_STREAMS})")
                    size = _pdf_stream_decoded_size(obj, MAX_DECOMPRESSED_MEMBER_BYTES)
                    if size > MAX_DECOMPRESSED_MEMBER_BYTES:
                        raise ValueError(
                            f"file .pdf giải nén quá lớn: một luồng vượt "
                            f"{MAX_DECOMPRESSED_MEMBER_BYTES} byte")
                    total += size
                    if total > MAX_DECOMPRESSED_BYTES:
                        raise ValueError(
                            f"file .pdf giải nén quá lớn: tổng vượt "
                            f"{MAX_DECOMPRESSED_BYTES} byte")
    except ValueError:
        raise
    except PDFEncryptionError as exc:
        raise ValueError("file .pdf có mật khẩu — không chuyển đổi được") from exc
    except Exception as exc:
        raise ValueError(f"file .pdf không hợp lệ: {exc}") from exc


def _check_decompressed_size(path: Path, suffix: str) -> None:
    """Stream-count the real decompressed size of a ZIP-based Office file.

    Refuses (ValueError) when the archive holds too many members or expands
    past the caps, so a zip bomb is rejected before the converter ever sees
    it. Declared header sizes are ignored; only bytes actually produced by
    the decompressor count.
    """
    import zipfile

    total = 0
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_ZIP_MEMBERS:
                raise ValueError(f"file {suffix} có quá nhiều mục ({len(members)}; "
                                 f"tối đa {MAX_ZIP_MEMBERS})")
            for member in members:
                if member.is_dir():
                    continue
                member_total = 0
                with archive.open(member) as stream:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        member_total += len(chunk)
                        total += len(chunk)
                        if member_total > MAX_DECOMPRESSED_MEMBER_BYTES:
                            raise ValueError(
                                f"file {suffix} giải nén quá lớn: mục "
                                f"{member.filename!r} vượt {MAX_DECOMPRESSED_MEMBER_BYTES} byte")
                        if total > MAX_DECOMPRESSED_BYTES:
                            raise ValueError(
                                f"file {suffix} giải nén quá lớn: tổng vượt "
                                f"{MAX_DECOMPRESSED_BYTES} byte")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"file {suffix} không hợp lệ: không phải file Office (ZIP)") from exc


def _markitdown_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("markitdown")
    except Exception:
        return None


def convert_to_markdown(path: str | Path, suffix: str) -> tuple[str, str, str | None]:
    """Convert the file at ``path`` to Markdown.

    Returns ``(markdown, converter, converter_version)`` where converter is
    ``"passthrough"`` for ``.md``/``.txt`` and ``"markitdown"`` otherwise. Raises
    ``ValueError`` with a clear message when the file cannot be converted.
    """
    suffix = suffix.lower()
    if suffix not in KNOWLEDGE_FORMATS:
        raise ValueError(f"định dạng {suffix or '(không có đuôi)'} không được nhận; "
                         f"chỉ nhận: {', '.join(sorted(KNOWLEDGE_FORMATS))}")
    path = Path(path)
    if suffix in (".md", ".txt"):
        try:
            return path.read_text(encoding="utf-8"), "passthrough", None
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"không đọc được file {suffix}: {exc}") from exc
    if suffix in (".docx", ".pptx"):
        _check_decompressed_size(path, suffix)
    if suffix == ".pdf":
        _check_pdf_decompressed_size(path)
    try:
        from markitdown import MarkItDown
    except ImportError as exc:
        raise ValueError("chưa cài MarkItDown: cài extra web (`pip install -e .[web]`)") from exc
    try:
        result = MarkItDown().convert(str(path))
    except Exception as exc:
        raise ValueError(f"không chuyển đổi được file {suffix} sang Markdown: {exc}") from exc
    text = result.text_content or ""
    if len(text) > MAX_MARKDOWN_CHARS:
        raise ValueError(f"file {suffix} chuyển đổi ra quá dài "
                         f"({len(text)} ký tự; tối đa {MAX_MARKDOWN_CHARS})")
    return text, "markitdown", _markitdown_version()


def _doc_dir(state_dir: str | Path, doc_id: str) -> Path:
    if not _DOC_ID_RE.fullmatch(doc_id or ""):
        raise FileNotFoundError(f"không có tài liệu '{doc_id}'")
    return Path(state_dir) / "knowledge" / doc_id


def write_meta(doc_dir: str | Path, meta: dict) -> Path:
    """Write ``meta.json`` atomically (``.tmp`` + ``os.replace``), mode 0600."""
    doc_dir = Path(doc_dir)
    doc_dir.mkdir(parents=True, exist_ok=True)
    path = doc_dir / "meta.json"
    # Unique temp (mkstemp: O_EXCL, 0600 from birth): a planted "<name>.tmp"
    # symlink is never written through and writers never share a temp.
    fd, temp_name = tempfile.mkstemp(dir=doc_dir, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(meta, stream, indent=1, ensure_ascii=False)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def load_meta(doc_dir: str | Path) -> dict:
    """Read ``meta.json`` from a document directory (raises FileNotFoundError/ValueError)."""
    path = Path(doc_dir) / "meta.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError(f"meta.json của tài liệu bị hỏng: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("meta.json của tài liệu bị hỏng: không phải object JSON")
    return data


def _write_file_0600(path: Path, data: bytes) -> None:
    # O_NOFOLLOW: a symlinked target is refused, never written through.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.fchmod(fd, 0o600)  # os.open's mode is ignored for a pre-existing file
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _normalise_tags(tags) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = tags.split(",")
    seen: list[str] = []
    for tag in tags:
        tag = str(tag).strip()
        if tag and tag not in seen:
            seen.append(tag)
    return seen


def ingest_document(state_dir: str | Path, filename: str, data: bytes, scope: str = "global",
                    environment_id: str | None = None, tags=None, *, doc_id: str | None = None) -> dict:
    """Store one uploaded document and convert it to Markdown; returns its metadata.

    On any failure (bad format, oversize, unconvertible file) nothing is left behind:
    the document directory is removed and a ``ValueError`` explains the problem. ``doc_id``
    lets the caller name the folder up front (the web removes it alone after a timeout).
    """
    if scope not in ("global", "environment"):
        raise ValueError("scope phải là 'global' hoặc 'environment'")
    if scope == "environment" and not (environment_id or "").strip():
        raise ValueError("scope 'environment' cần có environment_id")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"file quá lớn ({len(data)} byte); tối đa {MAX_FILE_BYTES} byte (20 MB)")
    clean = _clean_filename(filename)
    suffix = _suffix_of(clean)
    if not clean or suffix not in KNOWLEDGE_FORMATS:
        raise ValueError(f"định dạng {suffix or '(không có đuôi)'} không được nhận; "
                         f"chỉ nhận: {', '.join(sorted(KNOWLEDGE_FORMATS))}")
    _check_magic(suffix, data)
    if not data:
        raise ValueError("file rỗng (0 byte) — không có nội dung để lưu")
    doc_id = doc_id or uuid.uuid4().hex
    doc_dir = Path(state_dir) / "knowledge" / doc_id
    doc_dir.mkdir(parents=True, exist_ok=False)
    try:
        original = doc_dir / f"original{suffix}"
        _write_file_0600(original, data)
        markdown, converter, converter_version = convert_to_markdown(original, suffix)
        if converter == "passthrough" and not markdown.strip():
            # A .md/.txt with no text at all is an empty upload, not a scan:
            # storing it would list a document with nothing in it.
            raise ValueError("file không có nội dung chữ — không có gì để lưu")
        # Only a MarkItDown conversion can come back near-empty from a scan; a short
        # .md/.txt passthrough is the document itself, not a failed conversion.
        status = "converting" if converter == "markitdown" and needs_docling(markdown) else "ready"
        now = _utcnow()
        meta = {"doc_id": doc_id, "filename": clean, "scope": scope,
                "environment_id": (environment_id or None) if scope == "environment" else None,
                "tags": _normalise_tags(tags), "status": status, "converter": converter,
                "converter_version": converter_version, "converted_at": now, "error": None,
                "size_bytes": len(data), "history": []}
        _write_file_0600(doc_dir / "converted.md", markdown.encode("utf-8"))
        write_meta(doc_dir, meta)
    except BaseException:
        shutil.rmtree(doc_dir, ignore_errors=True)
        raise
    return meta


def list_documents(state_dir: str | Path, scope: str | None = None,
                   environment_id: str | None = None, tag: str | None = None) -> list[dict]:
    """Every stored document's metadata, newest first, optionally filtered."""
    root = Path(state_dir) / "knowledge"
    docs: list[dict] = []
    if not root.is_dir():
        return docs
    for doc_dir in root.iterdir():
        if not doc_dir.is_dir():
            continue
        try:
            meta = load_meta(doc_dir)
        except (FileNotFoundError, ValueError, OSError):
            continue                      # a half-written directory is not a document
        if scope is not None and meta.get("scope") != scope:
            continue
        if environment_id is not None and meta.get("environment_id") != environment_id:
            continue
        if tag is not None and tag not in (meta.get("tags") or []):
            continue
        docs.append(meta)
    docs.sort(key=lambda m: (m.get("converted_at") or "", m.get("doc_id") or ""), reverse=True)
    return docs


def get_document(state_dir: str | Path, doc_id: str) -> dict:
    """One document's metadata (raises FileNotFoundError when there is no such document)."""
    return load_meta(_doc_dir(state_dir, doc_id))


def read_markdown(state_dir: str | Path, doc_id: str) -> str:
    """The converted Markdown of one document (raises FileNotFoundError when missing)."""
    path = _doc_dir(state_dir, doc_id) / "converted.md"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except UnicodeDecodeError as exc:
        raise ValueError("bản Markdown của tài liệu không phải UTF-8 hợp lệ") from exc
    except OSError as exc:
        raise FileNotFoundError(f"không có tài liệu '{doc_id}'") from exc


def delete_document(state_dir: str | Path, doc_id: str) -> bool:
    """Delete a document's whole directory (raises FileNotFoundError when missing)."""
    doc_dir = _doc_dir(state_dir, doc_id)
    if not doc_dir.is_dir():
        raise FileNotFoundError(f"không có tài liệu '{doc_id}'")
    shutil.rmtree(doc_dir)
    return True
