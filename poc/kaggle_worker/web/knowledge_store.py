"""State/DB cho trang Kiến thức: cây thư mục trên đĩa + metadata trong SQLite.

Đây là file MỚI, không sửa ``db.py`` hay ``store.py``. Mọi bảng của nó sống trong cùng
file DB của web (SQLite mặc định, Postgres khi ``kite web serve --db`` chỉ Postgres),
nhưng dưới ``MetaData`` riêng và tiền tố ``knowledge_`` — ``Store.migrate()`` của
``db.py`` không biết tới chúng và cũng không bị chúng chạm vào.

Cây thư mục trên đĩa (``root`` là thư mục ``kite`` do caller chọn, mặc định
``<state_dir>/kite``)::

    kite/
      Kiến thức/<chủ đề>/...md          # tài liệu kiến thức (tier "knowledge")
      Bài học/<repo>/...md              # bài học theo repo (tier "lesson")

Quy tắc ghi trong file là nguồn sự thật, SQLite chỉ là chỉ mục của nó
(giống ``knowledge_index`` tự đồng bộ theo đĩa): file bị xóa ngoài store thì
``sync_tree`` gỡ hàng của nó; file đổi nội dung (hash khác) thì chunk lại.
Đồng bộ an toàn dưới đồng thời: trang Kiến thức gọi ``GET /`` và
``GET /lessons/pending`` song song ở lượt tải đầu, cả hai cùng ``sync_tree``
trên file chưa đăng ký — ``sync_tree``/``register_file`` chạy dưới một khóa
theo store instance, INSERT trong ``_sync_row`` nằm trong savepoint và bắt
``IntegrityError`` (đọc lại hàng giao dịch thắng đã chèn), và cả thao tác
được thử lại bằng giao dịch mới khi đụng UNIQUE/database-locked (khác
instance/tiến trình), nên không còn 500 vì hai giao dịch cùng chèn một
``rel_path``.

Bảng (xem ``KNOWLEDGE_SCHEMA_VERSION``)::

* ``knowledge_files`` — một hàng cho một file .md: đường dẫn tương đối
  (``rel_path``, duy nhất), tier, repo/topic, trạng thái duyệt, trạng thái
  embedding, số chunk, hash nội dung (SHA-256), ``updated_at``/``created_at``
  (epoch giây, như ``db.py``).
* ``knowledge_chunks`` — các chunk của file, theo thứ tự: heading mở chunk,
  cấp heading, nội dung, trạng thái embedding riêng.
* ``knowledge_schema_version`` — một hàng, phiên bản schema đã áp.

Luật (đã duyệt theo brief trang Kiến thức, ghi lại để code theo)::

* Chunk theo heading: mỗi heading cấp 1–2 mở một chunk mới; đoạn mở đầu trước
  heading đầu tiên là chunk 0 (heading rỗng); heading cấp 3+ nằm trong chunk.
  Chunk quá ``MAX_CHUNK_CHARS`` ký tự thì cắt thêm ở ranh giới đoạn văn.
* File không giải mã được UTF-8 (vd .md nhị phân đặt tay trong cây) bị bỏ
  qua khi index: giải mã nghiêm ngặt, lỗi thì 0 chunk — không nạp nội dung
  rác vào kho/RAG (không ``errors="replace"``). Hàng vẫn đăng ký với hash
  thật + ``embedding_status == "failed"`` để trạng thái bỏ qua nhìn thấy
  được, kết quả sync trả ``skipped``/``skip_reason`` và ``sync_tree`` liệt
  kê file trong ``report["skipped"]``; file hợp lệ khác trong cùng lượt
  index bình thường, vòng sync không sập. File sửa lại thành UTF-8 hợp lệ
  thì hash đổi và index lại như thường. Hàng cũ đã nạp chunk rác trước
  luật này được dọn ở lượt sync đầu tiên dù hash không đổi.
* Chỉ bài đã duyệt + tài liệu kiến thức mới được embed: ``embeddable`` là
  ``approval_status == "approved"`` và còn hiệu lực và chưa bị gộp; bài học
  ``pending`` không embed (``embedding_status == "not_embedded"``). Tài liệu
  kiến thức được duyệt ngay khi đăng ký (nó là tài liệu đã chọn đưa vào cây),
  bài học mặc định ``pending`` và chỉ hiệu lực sau khi chủ máy duyệt.
* Sửa file → chunk lại + embed lại ngay: mọi đường ghi qua
  ``update_file_text`` (ghi nguyên tử ``.tmp`` + ``os.replace``, mode 0600 như
  ``knowledge.py``) đều tính lại hash, xóa chunk cũ, chèn chunk mới và đặt
  ``embedding_status`` thành ``"stale"`` khi file còn được embed (embedder gọi
  ``mark_embedded`` sau khi ghi vector xong). File sửa tay ngoài store thì
  ``sync_file``/``sync_tree`` phát hiện qua hash và làm đúng việc đó.
* Bài học trùng thì gộp: hai bài học cùng repo có độ tương đồng Jaccard trên
  tập từ (gập dấu) >= ``DUPLICATE_SIMILARITY`` thì ``find_duplicates`` nêu
  lên; ``merge_lessons`` chèn nội dung bài nguồn vào cuối bài đích (dưới một
  heading ghi nguồn), chunk lại bài đích, xóa file nguồn trên đĩa và giữ hàng
  nguồn làm tombstone (``active = False``, ``merged_into`` = id bài đích) để
  còn truy vết — ``sync_tree`` không xóa tombstone. Cổng duyệt áp cho cả hai
  đường này: ``find_duplicates`` chỉ đối chiếu bài ``is_embeddable`` (nội
  dung pending/rejected/expired không lộ qua cặp trùng), và ``merge_lessons``
  bắt CẢ bài nguồn lẫn bài đích ``is_embeddable`` — gộp bài chưa duyệt/đã từ
  chối vào bài đã duyệt (đưa nội dung chưa duyệt vào cây + RAG) hay gộp bài
  đã duyệt vào bài chờ duyệt (bài đã duyệt biến mất) đều bị chặn bằng
  ``ValueError`` nêu rõ đầu nào và vì sao. Đầu nào không đọc được dạng văn
  bản (file nhị phân đã duyệt, file mất trên đĩa) cũng bị chặn bằng
  ``ValueError`` tiếng Việt rõ ràng trước khi chạm đĩa — lỗi codec thô
  (``UnicodeDecodeError``) không bao giờ lọt ra thông điệp trả về.
* Bài học cũ thì hết hạn: bài học đã duyệt mà mốc duyệt ``approved_at`` quá
  ``LESSON_TTL_DAYS`` (180 ngày) không được xác nhận lại thì
  ``expire_stale_lessons`` chuyển ``approval_status`` thành ``"expired"``
  (file vẫn còn trên đĩa, không bị xóa, chỉ không được embed nữa); duyệt lại
  (``approve``) thì sống lại với ``approved_at`` mới. Mốc TTL là thời điểm
  DUYỆT, không phải lần sửa cuối: sửa nội dung file đã duyệt (qua
  ``update_file_text`` hay sửa trên đĩa + sync) chỉ đổi ``updated_at``,
  không đặt lại ``approved_at`` — file quá TTL sửa xong vẫn ngoài cây/RAG
  cho tới khi chủ máy duyệt lại. Hàng cũ từ schema v1 chưa có
  ``approved_at``: migration v2 đặt mốc dự phòng MỘT LẦN bằng
  ``updated_at`` lúc nâng cấp (chỉ điền khi còn NULL, không bao giờ dời
  mốc đã có). Tài liệu kiến thức không hết hạn.

Áp dụng / rollback (không đụng bảng nào khác, không mất dữ liệu)::

* Áp dụng: ``KnowledgeStore(engine).migrate()`` — ``CREATE TABLE IF NOT
  EXISTS`` cho 3 bảng trên + ghi phiên bản; chạy lại nhiều lần an toàn
  (idempotent), trả về phiên bản schema. Trên DB đã có dữ liệu của web thì
  chỉ thêm bảng mới, hàng cũ giữ nguyên. Schema v2 thêm cột
  ``approved_at`` (mốc duyệt cho TTL): DB v1 được nâng tại chỗ bằng
  ``ALTER TABLE ... ADD COLUMN`` + điền mốc dự phòng một lần cho hàng
  ``approved`` còn thiếu (``approved_at = updated_at``), rồi ghi phiên
  bản 2; DB mới tạo thẳng v2.
* Rollback: ``KnowledgeStore(engine).rollback()`` — chỉ DROP 3 bảng
  ``knowledge_*`` (kèm dữ liệu metadata của trang Kiến thức); các bảng của
  ``db.py``/``store.py`` và file .md trên đĩa không bị chạm. Rollback xong
  chạy lại ``migrate()`` để áp lại từ đầu (sync_tree sẽ đăng ký lại file).
* Việc embed vector thật (ghi vector vào kho) KHÔNG ở đây: module này chỉ giữ
  trạng thái ``embedding_status``; embedder gọi ``embeddable_files()`` rồi
  ``mark_embedded``/``mark_embedding_failed`` sau khi ghi xong.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unicodedata
from typing import Callable

from sqlalchemy import (Boolean, Column, Float, ForeignKey, Integer, MetaData, String, Table, Text,
                        delete, insert, inspect, select, text, update)
from sqlalchemy.exc import IntegrityError, OperationalError

KNOWLEDGE_SCHEMA_VERSION = 2

TIER_KNOWLEDGE = "knowledge"
TIER_LESSON = "lesson"
TIERS = (TIER_KNOWLEDGE, TIER_LESSON)

DIR_KNOWLEDGE = "Kiến thức"
DIR_LESSON = "Bài học"
TIER_DIRS = {TIER_KNOWLEDGE: DIR_KNOWLEDGE, TIER_LESSON: DIR_LESSON}

APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"
APPROVAL_EXPIRED = "expired"
APPROVAL_STATUSES = (APPROVAL_PENDING, APPROVAL_APPROVED, APPROVAL_REJECTED, APPROVAL_EXPIRED)

EMBED_NOT_EMBEDDED = "not_embedded"
EMBED_EMBEDDED = "embedded"
EMBED_STALE = "stale"
EMBED_FAILED = "failed"
EMBEDDING_STATUSES = (EMBED_NOT_EMBEDDED, EMBED_EMBEDDED, EMBED_STALE, EMBED_FAILED)

LESSON_TTL_DAYS = 180
LESSON_TTL_SECONDS = LESSON_TTL_DAYS * 86400
DUPLICATE_SIMILARITY = 0.8
MAX_CHUNK_CHARS = 4000

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_WORD_RE = re.compile(r"\w+", re.UNICODE)

metadata = MetaData()

knowledge_files = Table(
    "knowledge_files", metadata,
    Column("id", Integer, primary_key=True),
    Column("rel_path", String(500), unique=True, nullable=False),  # "Kiến thức/<chủ đề>/x.md"
    Column("tier", String(20), nullable=False),                    # "knowledge" | "lesson"
    Column("repo", String(200), nullable=True),                    # Bài học: repo (slug thư mục)
    Column("topic", String(200), nullable=True),                   # Kiến thức: chủ đề (thư mục)
    Column("approval_status", String(20), nullable=False, default=APPROVAL_PENDING),
    Column("embedding_status", String(20), nullable=False, default=EMBED_NOT_EMBEDDED),
    Column("chunk_count", Integer, nullable=False, default=0),
    Column("content_hash", String(64), nullable=False, default=""),  # SHA-256 của file
    Column("source_doc_id", String(32), nullable=True),            # link tới knowledge.py doc_id (nếu có)
    Column("merged_into", Integer, nullable=True),                 # id file đích (tombstone sau khi gộp)
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    # Mốc duyệt (epoch giây) — mốc tính TTL bài học; NULL khi chưa từng duyệt.
    # Chỉ approve() (và đăng ký tài liệu kiến thức duyệt ngay) đặt cột này;
    # sửa nội dung không bao giờ dời nó.
    Column("approved_at", Float, nullable=True),
)
knowledge_chunks = Table(
    "knowledge_chunks", metadata,
    Column("id", Integer, primary_key=True),
    Column("file_id", Integer, ForeignKey("knowledge_files.id"), nullable=False, index=True),
    Column("idx", Integer, nullable=False),                        # thứ tự chunk trong file
    Column("heading", Text, nullable=False, default=""),           # heading mở chunk ("" = đoạn mở đầu)
    Column("heading_level", Integer, nullable=False, default=0),   # 0 = đoạn mở đầu, 1–2 = cấp heading
    Column("text", Text, nullable=False),
    Column("embedding_status", String(20), nullable=False, default=EMBED_NOT_EMBEDDED),
    Column("updated_at", Float, nullable=False),
)
knowledge_schema_version = Table(
    "knowledge_schema_version", metadata,
    Column("version", Integer, nullable=False),
)


# ------------------------------------------------------------------ chunking
@dataclass(frozen=True)
class Chunk:
    heading: str
    heading_level: int
    text: str


def _hard_cut(piece: str) -> list[str]:
    """Cắt một đoạn văn đơn lẻ dài hơn trần thành các mảnh <= trần.

    Cắt tại khoảng trắng cuối cùng trong giới hạn (không cắt giữa từ khi
    còn chỗ); đoạn không có khoảng trắng nào dùng được (blob base64, một
    dòng 5MB) thì cắt cứng tại trần. Không mảnh nào vượt trần và không
    chữ nào bị mất ngoài khoảng trắng tại điểm cắt."""
    out, rest = [], piece
    while len(rest) > MAX_CHUNK_CHARS:
        cut = rest.rfind(" ", 0, MAX_CHUNK_CHARS + 1)
        if cut < MAX_CHUNK_CHARS // 2:
            out.append(rest[:MAX_CHUNK_CHARS])
            rest = rest[MAX_CHUNK_CHARS:]
        else:
            out.append(rest[:cut])
            rest = rest[cut + 1:]
    if rest:
        out.append(rest)
    return out


def _split_long(text: str, heading: str, level: int) -> list[Chunk]:
    """Cắt một đoạn quá dài ở ranh giới đoạn văn (không cắt giữa câu khi còn chỗ).

    Đoạn văn đơn lẻ vẫn dài hơn trần thì cắt cứng bằng ``_hard_cut`` —
    trước đây một đoạn 5MB không có dòng trống thành một chunk 5MB, phá
    trần ``MAX_CHUNK_CHARS`` mà embedder dựa vào."""
    if len(text) <= MAX_CHUNK_CHARS:
        return [Chunk(heading, level, text)]
    parts, current = [], ""
    for paragraph in (p for p in text.split("\n\n") if p.strip()):
        for piece in _hard_cut(paragraph.strip()):
            if current and len(current) + 2 + len(piece) > MAX_CHUNK_CHARS:
                parts.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        parts.append(current)
    return [Chunk(heading, level, part) for part in parts]


_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def fence_after(line: str, fence: str | None) -> str | None:
    """Trạng thái code fence sau một dòng: marker đang mở, hoặc None.

    Fence mở bằng ``` hoặc ~~~ (3+ ký tự) và chỉ đóng bởi fence cùng ký
    tự, dài bằng hoặc hơn. Dòng ``# ...`` trong fence là comment của code,
    không phải heading — chunker phải bỏ qua nó."""
    match = _FENCE_RE.match(line)
    if not match:
        return fence
    marker = match.group(1)
    if fence is None:
        return marker
    if marker[0] == fence[0] and len(marker) >= len(fence):
        return None
    return fence


def chunk_markdown(markdown: str) -> list[Chunk]:
    """Chia Markdown thành chunk theo heading cấp 1–2 (xem luật ở docstring module).

    Heading trong code fence (```/~~~) không mở chunk: ``# comment`` trong
    khối bash là nội dung của chunk hiện tại, không phải một mục mới."""
    sections: list[tuple[str, int, list[str]]] = []
    heading, level, body = "", 0, []
    fence: str | None = None
    for line in (markdown or "").splitlines():
        was_fenced = fence is not None
        fence = fence_after(line, fence)
        match = None if (was_fenced or fence is not None) else _HEADING_RE.match(line)
        if match and len(match.group(1)) <= 2:
            sections.append((heading, level, body))
            heading, level, body = match.group(2), len(match.group(1)), [line]
        else:
            body.append(line)
    sections.append((heading, level, body))
    chunks: list[Chunk] = []
    for head, lvl, lines in sections:
        text = "\n".join(lines).strip()
        if not text:
            continue
        chunks.extend(_split_long(text, head, lvl))
    return chunks


def _fold(text: str) -> str:
    """Gập dấu + chữ thường để so trùng: 'mật khẩu' == 'mat khau'.

    ``đ``/``Đ`` không phân rã dưới NFKD nên phải đổi tay thành ``d`` — nếu
    không, hai bài chỉ khác nhau ở ``đ``/``d`` vẫn bị tính là khác từ và
    ``similarity`` dedup chấm thấp (vd ``"Đổi mật khẩu"`` vs ``"doi mat khau"``
    chỉ được 0.5 thay vì 1.0, cặp trùng sát ngưỡng 0.8 có thể lọt).
    Thứ tự bắt buộc: NFKD → bỏ dấu tổ hợp → lower (``Đ`` → ``đ``)
    → đổi ``đ`` thành ``d`` (đổi trước khi lower thì ``Đ`` hoa còn sót).
    """
    decomposed = unicodedata.normalize("NFKD", text or "")
    folded = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return folded.replace("đ", "d")


def similarity(a: str, b: str) -> float:
    """Jaccard trên tập từ đã gập dấu (0 khi một bên rỗng, 1 khi giống hệt tập từ)."""
    words_a, words_b = set(_WORD_RE.findall(_fold(a))), set(_WORD_RE.findall(_fold(b)))
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


# ------------------------------------------------------------------ paths
def _clean_segment(segment: str, name: str) -> str:
    clean = (segment or "").strip()
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean or "\x00" in clean:
        raise ValueError(f"{name} không hợp lệ: {segment!r}")
    return clean


def validate_rel_path(rel_path: str) -> tuple[str, str | None, str | None]:
    """Kiểm đường dẫn tương đối trong cây; trả (tier, repo, topic).

    Hợp lệ: ``Kiến thức/<chủ đề>/...md`` hoặc ``Bài học/<repo>/...md``
    (tên file .md, không ``..``, không đường dẫn tuyệt đối)."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("rel_path phải là chuỗi đường dẫn .md không rỗng")
    parts = Path(rel_path).parts
    if Path(rel_path).is_absolute() or ".." in parts or len(parts) < 3:
        raise ValueError(f"rel_path không hợp lệ (phải là 'Kiến thức/<chủ đề>/...md' "
                         f"hoặc 'Bài học/<repo>/...md'): {rel_path!r}")
    if not rel_path.lower().endswith(".md"):
        raise ValueError(f"chỉ nhận file .md trong cây kiến thức: {rel_path!r}")
    for part in parts:
        _clean_segment(part, "thành phần đường dẫn")
    if parts[0] == DIR_KNOWLEDGE:
        return TIER_KNOWLEDGE, None, parts[1]
    if parts[0] == DIR_LESSON:
        return TIER_LESSON, parts[1], None
    raise ValueError(f"thư mục gốc phải là '{DIR_KNOWLEDGE}' hoặc '{DIR_LESSON}': {rel_path!r}")


def default_root(state_dir: str | Path) -> Path:
    """Thư mục ``kite`` mặc định chứa cây (bên cạnh ``knowledge/`` của knowledge.py)."""
    return Path(state_dir) / "kite"


def file_location(root: str | Path, tier: str, group: str, filename: str) -> Path:
    """Đường dẫn tuyệt đối của một file mới trong cây (chưa ghi)."""
    if tier not in TIERS:
        raise ValueError(f"tier phải là một trong {TIERS}")
    name = _clean_segment(filename, "tên file")
    if not name.lower().endswith(".md"):
        raise ValueError(f"tên file phải có đuôi .md: {filename!r}")
    return Path(root) / TIER_DIRS[tier] / _clean_segment(group, "chủ đề/repo") / name


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _SyncConflict(Exception):
    """Một giao dịch đồng thời đã đăng ký cùng rel_path trước; thử lại bằng
    giao dịch mới (snapshot WAL của giao dịch hiện tại chưa thấy hàng đó)."""


# ------------------------------------------------------------------ store
class KnowledgeStore:
    """Metadata SQLite cho cây kiến thức (xem docstring module)."""

    def __init__(self, engine, *, clock: Callable[[], float] = time.time) -> None:
        self.engine, self.clock = engine, clock
        # Tuần tự hóa các thao tác đồng bộ đĩa <-> DB trong một tiến trình:
        # hai endpoint trang gọi sync_tree song song trên cùng store instance
        # không còn chen nhau giữa SELECT và INSERT. Đụng độ khác
        # instance/tiến trình được xử lý bằng savepoint + thử lại giao dịch
        # mới trong _run_sync (đúng cả SQLite lẫn Postgres).
        self._sync_lock = threading.RLock()

    def _run_sync(self, operation):
        """Chạy một thao tác đồng bộ (nhận ``conn``) cho idempotent dưới đồng thời.

        Mỗi lượt thử là một giao dịch mới dưới ``_sync_lock``. Đụng
        ``IntegrityError`` (UNIQUE rel_path do giao dịch khác chèn trước),
        ``_SyncConflict`` (hàng thắng chưa thấy trong snapshot hiện tại),
        hoặc SQLite locked/busy thì thử lại tối đa 5 lượt với chờ ngắn dần
        — lượt sau đọc thấy hàng đã đăng ký và đi đường cập nhật/no-op."""
        for attempt in range(5):
            try:
                with self._sync_lock, self.engine.begin() as conn:
                    return operation(conn)
            except _SyncConflict:
                if attempt == 4:
                    raise
            except IntegrityError:
                if attempt == 4:
                    raise
            except OperationalError as exc:
                message = str(exc).lower()
                if attempt == 4 or ("locked" not in message and "busy" not in message):
                    raise
            time.sleep(0.02 * (attempt + 1))

    # ---------------------------------------------------------- schema
    def migrate(self) -> int:
        """Áp schema v2: tạo 3 bảng knowledge_* nếu chưa có; idempotent.

        DB v1 (chưa có cột ``approved_at``) được nâng tại chỗ: thêm cột,
        điền mốc dự phòng một lần cho hàng ``approved`` còn thiếu
        (``approved_at = updated_at`` — chỉ khi còn NULL, mốc đã có không
        bao giờ bị dời), rồi ghi phiên bản 2."""
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            columns = {c["name"] for c in inspect(conn).get_columns("knowledge_files")}
            if "approved_at" not in columns:
                conn.execute(text("ALTER TABLE knowledge_files ADD COLUMN approved_at FLOAT"))
            conn.execute(text(
                "UPDATE knowledge_files SET approved_at = updated_at "
                "WHERE approved_at IS NULL AND approval_status = 'approved'"))
            row = conn.execute(select(knowledge_schema_version.c.version)).first()
            if row is None:
                conn.execute(insert(knowledge_schema_version).values(version=KNOWLEDGE_SCHEMA_VERSION))
            elif row[0] == 1:
                conn.execute(update(knowledge_schema_version).values(version=KNOWLEDGE_SCHEMA_VERSION))
            elif row[0] != KNOWLEDGE_SCHEMA_VERSION:
                # Chỉ biết đường nâng v1 -> v2; DB ở phiên bản khác là lỗi
                # cấu hình, không tự đoán.
                raise RuntimeError(f"knowledge schema version không hỗ trợ: {row[0]} "
                                   f"(module này chỉ biết v{KNOWLEDGE_SCHEMA_VERSION})")
        return KNOWLEDGE_SCHEMA_VERSION

    def rollback(self) -> None:
        """Gỡ schema: chỉ DROP 3 bảng knowledge_* (metadata trang Kiến thức).

        File .md trên đĩa và mọi bảng khác (db.py, store.py) giữ nguyên."""
        with self.engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS knowledge_chunks"))
            conn.execute(text("DROP TABLE IF EXISTS knowledge_files"))
            conn.execute(text("DROP TABLE IF EXISTS knowledge_schema_version"))

    def schema_version(self) -> int:
        try:
            with self.engine.connect() as conn:
                row = conn.execute(select(knowledge_schema_version.c.version)).first()
        except OperationalError:
            return 0  # chưa migrate / đã rollback: chưa có bảng phiên bản
        return row[0] if row else 0

    # ---------------------------------------------------------- rows
    @staticmethod
    def _file(row) -> dict | None:
        if row is None:
            return None
        return {"id": row.id, "rel_path": row.rel_path, "tier": row.tier, "repo": row.repo,
                "topic": row.topic, "approval_status": row.approval_status,
                "embedding_status": row.embedding_status, "chunk_count": row.chunk_count,
                "content_hash": row.content_hash, "source_doc_id": row.source_doc_id,
                "merged_into": row.merged_into, "active": bool(row.active),
                "created_at": row.created_at, "updated_at": row.updated_at,
                "approved_at": getattr(row, "approved_at", None)}

    def get_file(self, file_id: int | None = None, *, rel_path: str | None = None) -> dict | None:
        with self.engine.connect() as conn:
            if file_id is not None:
                row = conn.execute(select(knowledge_files).where(knowledge_files.c.id == file_id)).first()
            elif rel_path is not None:
                row = conn.execute(select(knowledge_files).where(knowledge_files.c.rel_path == rel_path)).first()
            else:
                raise ValueError("get_file cần file_id hoặc rel_path")
        return self._file(row)

    def list_files(self, *, tier: str | None = None, repo: str | None = None, topic: str | None = None,
                   approval: str | None = None, embeddable_only: bool = False,
                   include_inactive: bool = False) -> list[dict]:
        query = select(knowledge_files).order_by(knowledge_files.c.rel_path)
        if tier is not None:
            query = query.where(knowledge_files.c.tier == tier)
        if repo is not None:
            query = query.where(knowledge_files.c.repo == repo)
        if topic is not None:
            query = query.where(knowledge_files.c.topic == topic)
        if approval is not None:
            query = query.where(knowledge_files.c.approval_status == approval)
        if not include_inactive:
            query = query.where(knowledge_files.c.active.is_(True))
        with self.engine.connect() as conn:
            rows = [self._file(r) for r in conn.execute(query).all()]
        if embeddable_only:
            rows = [r for r in rows if self.is_embeddable(r, self.clock())]
        return rows

    @staticmethod
    def _chunk(row) -> dict:
        return {"id": row.id, "file_id": row.file_id, "idx": row.idx, "heading": row.heading,
                "heading_level": row.heading_level, "text": row.text,
                "embedding_status": row.embedding_status, "updated_at": row.updated_at}

    def list_chunks(self, file_id: int) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id)
                                .order_by(knowledge_chunks.c.idx)).all()
        return [self._chunk(r) for r in rows]

    def list_chunks_for_files(self, file_ids: list[int]) -> dict[int, list[dict]]:
        """Chunk của nhiều file trong MỘT câu SQL (chống N+1 ở search).

        ``list_chunks`` gọi riêng từng file: một lần search trên N file chạy
        N+1 câu SQL. Hàm này lấy hết chunk của các file cho trước bằng một
        ``WHERE file_id IN (...)``, giữ đúng thứ tự (file_id, idx) để caller
        nhóm lại theo thứ tự file đã có mà không đổi kết quả.
        """
        if not file_ids:
            return {}
        with self.engine.connect() as conn:
            rows = conn.execute(select(knowledge_chunks)
                                .where(knowledge_chunks.c.file_id.in_(file_ids))
                                .order_by(knowledge_chunks.c.file_id,
                                          knowledge_chunks.c.idx)).all()
        grouped: dict[int, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row.file_id, []).append(self._chunk(row))
        return grouped

    @staticmethod
    def approval_anchor(file_row: dict) -> float:
        """Mốc tính TTL: thời điểm duyệt ``approved_at``.

        Hàng cũ chưa có ``approved_at`` (dict dựng tay trong test, hoặc hàng
        v1 chưa qua migration) dùng ``updated_at`` làm mốc dự phòng —
        migration v2 và ``_sync_row`` đều vật chất hóa mốc dự phòng này
        MỘT LẦN vào ``approved_at`` nên sửa nội dung về sau không dời được
        mốc nữa."""
        approved_at = file_row.get("approved_at")
        return approved_at if approved_at is not None else file_row["updated_at"]

    @classmethod
    def is_expired(cls, file_row: dict, now: float | None = None) -> bool:
        """Bài học hết hạn khi mốc duyệt quá TTL mà không được xác nhận lại.

        Mốc là ``approved_at`` (xem ``approval_anchor``), không phải lần
        sửa cuối: sửa file quá TTL không tự gia hạn. Tài liệu kiến thức
        không hết hạn."""
        now = time.time() if now is None else now
        return (file_row["tier"] == TIER_LESSON
                and file_row["approval_status"] == APPROVAL_APPROVED
                and now - cls.approval_anchor(file_row) > LESSON_TTL_SECONDS)

    @classmethod
    def is_embeddable(cls, file_row: dict, now: float | None = None) -> bool:
        """Chỉ bài đã duyệt + tài liệu kiến thức được embed (pending/rejected/expired không)."""
        return (file_row["active"] and file_row["approval_status"] == APPROVAL_APPROVED
                and not cls.is_expired(file_row, now))

    # ---------------------------------------------------------- sync
    def _write_chunks(self, conn, file_id: int, chunks: list[Chunk], now: float,
                      embedding_status: str) -> None:
        conn.execute(delete(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id))
        if not chunks:
            # File rỗng / bị bỏ qua vì không giải mã được: chỉ xóa chunk cũ.
            # executemany với danh sách rỗng bị SQLAlchemy coi là một INSERT
            # không tham số (file_id NULL → IntegrityError), nên phải bỏ qua.
            return
        conn.execute(insert(knowledge_chunks), [
            {"file_id": file_id, "idx": i, "heading": c.heading, "heading_level": c.heading_level,
             "text": c.text, "embedding_status": embedding_status, "updated_at": now}
            for i, c in enumerate(chunks)])

    def _sync_row(self, conn, root: Path, rel_path: str, now: float, *,
                  source_doc_id: str | None = None) -> dict:
        """Đăng ký mới hoặc đồng bộ một file trên đĩa (hash đổi → chunk lại + stale)."""
        tier, repo, topic = validate_rel_path(rel_path)
        path = root / rel_path
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(f"không có file kiến thức '{rel_path}' trong cây") from exc
        digest = _sha256(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            # File đặt tay không phải văn bản UTF-8 (vd .md nhị phân): bỏ
            # qua khi index — 0 chunk, không nạp nội dung rác vào kho/RAG
            # (trước đây errors="replace" biến byte hỏng thành ký tự thay
            # thế rồi chunk như văn bản thật). Hàng vẫn đăng ký với hash
            # thật để lượt sync sau là no-op; trạng thái bỏ qua ghi rõ qua
            # skipped/skip_reason ở kết quả trả về, report["skipped"] của
            # sync_tree và embedding_status="failed" trên hàng. File hợp lệ
            # khác trong cùng lượt không bị ảnh hưởng.
            text = None
        skipped = text is None
        chunks = chunk_markdown(text) if text is not None else []

        def _select():
            return conn.execute(select(knowledge_files)
                                .where(knowledge_files.c.rel_path == rel_path)).first()

        def _plan(row):
            # Tài liệu kiến thức duyệt ngay khi vào cây; bài học chờ chủ máy duyệt.
            approval = row.approval_status if row is not None else (
                APPROVAL_APPROVED if tier == TIER_KNOWLEDGE else APPROVAL_PENDING)
            # Mốc duyệt cho TTL: file mới duyệt ngay (tài liệu) lấy `now`;
            # file cũ GIỮ nguyên approved_at — sửa nội dung không đặt lại
            # mốc, nên file quá TTL sửa xong vẫn hết hạn. Hàng approved cũ
            # còn thiếu mốc (v1) được vật chất hóa mốc dự phòng một lần từ
            # updated_at CŨ (trước lần sửa này), không phải `now`.
            if row is None:
                approved_at = now if approval == APPROVAL_APPROVED else None
            else:
                approved_at = getattr(row, "approved_at", None)
                if approved_at is None and approval == APPROVAL_APPROVED:
                    approved_at = row.updated_at
            # File đã duyệt còn hiệu lực mà đổi nội dung thì chunk cũ hết
            # hiệu lực → stale (embed lại); file chưa duyệt/đã hết hạn thì
            # không embed; file mới thì chưa embed lần nào.
            embeddable = self.is_embeddable(
                {"tier": tier, "approval_status": approval,
                 "active": True if row is None else bool(row.active),
                 "approved_at": approved_at,
                 "updated_at": now if row is None else row.updated_at}, now)
            embedding = (EMBED_STALE if (row is not None and embeddable) else EMBED_NOT_EMBEDDED)
            if skipped:
                # Không giải mã được: không có gì để embed; "failed" giữ file
                # ngoài embeddable_files và cho thấy trạng thái bỏ qua.
                embedding = EMBED_FAILED
            return approval, approved_at, embedding

        def _update(row, approved_at, embedding):
            self._write_chunks(conn, row.id, chunks, now, embedding)
            conn.execute(update(knowledge_files).where(knowledge_files.c.id == row.id).values(
                chunk_count=len(chunks), content_hash=digest, embedding_status=embedding,
                updated_at=now, approved_at=approved_at))
            return row.id

        def _result(saved_row, changed):
            return {**self._file(saved_row), "changed": changed, "skipped": skipped,
                    "skip_reason": ("file không giải mã được UTF-8; bỏ qua khi index"
                                    if skipped else None)}

        def _hash_match(row):
            # Hash không đổi: no-op — trừ hàng cũ (trước luật bỏ qua) còn
            # chunk rác của file không giải mã được: dọn chunk + đánh dấu
            # failed một lần, hash giữ nguyên nên lượt sau lại là no-op.
            if skipped and row.chunk_count:
                self._write_chunks(conn, row.id, [], now, EMBED_FAILED)
                conn.execute(update(knowledge_files).where(knowledge_files.c.id == row.id).values(
                    chunk_count=0, embedding_status=EMBED_FAILED, updated_at=now))
                saved = conn.execute(select(knowledge_files)
                                     .where(knowledge_files.c.id == row.id)).first()
                return _result(saved, True)
            return _result(row, False)

        row = _select()
        if row is not None and not bool(row.active):
            # Tombstone của một lần gộp, nhưng file lại có mặt trên đĩa:
            # chủ máy đã tạo lại file ở đường dẫn cũ. Đăng ký lại như file
            # mới (bài học về pending chờ duyệt lại, không tự vào RAG) thay
            # vì để file tồn tại mà vô hình dưới tombstone. Kiểm trước cả
            # nhánh hash-không-đổi: khôi phục đúng nội dung cũ cũng là tạo
            # lại file, không phải trạng thái đã gộp.
            approval = APPROVAL_APPROVED if tier == TIER_KNOWLEDGE else APPROVAL_PENDING
            approved_at = now if approval == APPROVAL_APPROVED else None
            embedding = EMBED_FAILED if skipped else EMBED_NOT_EMBEDDED
            self._write_chunks(conn, row.id, chunks, now, embedding)
            conn.execute(update(knowledge_files).where(knowledge_files.c.id == row.id).values(
                tier=tier, repo=repo, topic=topic, approval_status=approval,
                embedding_status=embedding, chunk_count=len(chunks),
                content_hash=digest, source_doc_id=source_doc_id, merged_into=None,
                active=True, created_at=now, updated_at=now, approved_at=approved_at))
            saved = conn.execute(select(knowledge_files)
                                 .where(knowledge_files.c.id == row.id)).first()
            return _result(saved, True)
        if row is not None and row.content_hash == digest:
            return _hash_match(row)
        approval, approved_at, embedding = _plan(row)
        if row is None:
            try:
                # Savepoint: giao dịch đồng thời chèn cùng rel_path trước
                # thì UNIQUE nổ ở đây, rollback về savepoint (giao dịch
                # ngoài còn sống, kể cả trên Postgres) rồi đọc lại hàng
                # thắng — không để IntegrityError giết cả lượt sync.
                with conn.begin_nested():
                    file_id = conn.execute(insert(knowledge_files).values(
                        rel_path=rel_path, tier=tier, repo=repo, topic=topic,
                        approval_status=approval, embedding_status=embedding,
                        chunk_count=len(chunks), content_hash=digest,
                        source_doc_id=source_doc_id, merged_into=None, active=True,
                        created_at=now, updated_at=now,
                        approved_at=approved_at)).inserted_primary_key[0]
                    self._write_chunks(conn, file_id, chunks, now, embedding)
            except IntegrityError:
                row = _select()
                if row is None:
                    # Snapshot của giao dịch này chưa thấy hàng thắng
                    # (WAL): báo cho _run_sync thử lại bằng giao dịch mới.
                    raise _SyncConflict(rel_path)
                if row.content_hash == digest:
                    return _hash_match(row)
                _approval, approved_at, embedding = _plan(row)
                file_id = _update(row, approved_at, embedding)
        else:
            file_id = _update(row, approved_at, embedding)
        saved = conn.execute(select(knowledge_files).where(knowledge_files.c.id == file_id)).first()
        return _result(saved, True)

    def register_file(self, root: str | Path, rel_path: str, *,
                      source_doc_id: str | None = None) -> dict:
        """Đăng ký (hoặc đồng bộ) một file đã có trên đĩa vào SQLite.

        Idempotent dưới đồng thời (xem ``_run_sync``): hai lượt đăng ký
        cùng một file chưa có hàng cho ra một hàng duy nhất, không lỗi.
        File không giải mã được UTF-8 không ném lỗi: kết quả có
        ``skipped=True`` + ``skip_reason`` và file có 0 chunk."""
        now = self.clock()
        return self._run_sync(
            lambda conn: self._sync_row(conn, Path(root), rel_path, now,
                                        source_doc_id=source_doc_id))

    def sync_file(self, root: str | Path, rel_path: str) -> dict:
        """Đọc lại một file: không đổi hash thì no-op, đổi thì chunk lại + stale."""
        return self.register_file(root, rel_path)

    def sync_tree(self, root: str | Path, *, now: float | None = None) -> dict:
        """Đồng bộ cả cây: file mới → đăng ký, file đổi → chunk lại, file mất → gỡ hàng.

        Tombstone đã gộp (``merged_into``) giữ lại để truy vết. Trả về
        ``{"added": [...], "updated": [...], "removed": [...],
        "skipped": [...], "unchanged": n}``. File không giải mã được UTF-8
        nằm trong ``skipped`` (không tính vào added/updated/unchanged, 0
        chunk) và không làm sập lượt sync — file hợp lệ khác vẫn index.

        Idempotent dưới đồng thời (xem ``_run_sync``): hai lượt sync cùng
        lúc trên cây có file chưa đăng ký đều thành công, mỗi file một
        hàng; báo cáo của lượt thua tính file đó là ``unchanged`` (giao
        dịch thắng đã đăng ký với cùng hash)."""
        root, now = Path(root), self.clock() if now is None else now
        on_disk: set[str] = set()
        for base in (root / DIR_KNOWLEDGE, root / DIR_LESSON):
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.md")):
                rel = path.relative_to(root).as_posix()
                try:
                    validate_rel_path(rel)
                except ValueError:
                    continue
                on_disk.add(rel)

        def _sync(conn):
            report: dict[str, list | int] = {"added": [], "updated": [], "removed": [],
                                             "skipped": [], "unchanged": 0}
            known = {r.rel_path: r for r in conn.execute(select(knowledge_files)).all()}
            for rel in sorted(on_disk):
                before = known.get(rel)
                saved = self._sync_row(conn, root, rel, now)
                if saved["skipped"]:
                    report["skipped"].append(rel)
                elif before is None and saved["changed"]:
                    report["added"].append(rel)
                elif saved["changed"]:
                    report["updated"].append(rel)
                else:
                    report["unchanged"] += 1
            for rel, row in known.items():
                if rel not in on_disk and row.merged_into is None:
                    conn.execute(delete(knowledge_chunks).where(knowledge_chunks.c.file_id == row.id))
                    conn.execute(delete(knowledge_files).where(knowledge_files.c.id == row.id))
                    report["removed"].append(rel)
            return report

        return self._run_sync(_sync)

    def update_file_text(self, root: str | Path, rel_path: str, new_text: str) -> dict:
        """Sửa nội dung một file trong cây (ghi nguyên tử, 0600) rồi chunk + stale ngay."""
        validate_rel_path(rel_path)
        path = Path(root) / rel_path
        if not path.is_file():
            raise FileNotFoundError(f"không có file kiến thức '{rel_path}' trong cây")
        # Unique temp (mkstemp: O_EXCL, 0600 from birth): a planted
        # "<name>.tmp" symlink is never written through.
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(new_text)
            os.replace(temp, path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return self.sync_file(root, rel_path)

    def delete_file(self, root: str | Path, file_id: int) -> bool:
        """Xóa file trên đĩa + hàng metadata + chunk của nó; False khi id lạ.

        Dưới ``_sync_lock`` như sync: một lượt sync đồng thời không đăng ký
        lại file đang bị xóa giữa chừng."""
        with self._sync_lock:
            row = self.get_file(file_id)
            if row is None:
                return False
            try:
                (Path(root) / row["rel_path"]).unlink()
            except FileNotFoundError:
                pass
            with self.engine.begin() as conn:
                conn.execute(delete(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id))
                conn.execute(delete(knowledge_files).where(knowledge_files.c.id == file_id))
            return True

    # ---------------------------------------------------------- approval / embedding
    def approve(self, file_id: int) -> dict:
        """Chủ máy duyệt: pending/rejected/expired → approved (sống lại sau hết hạn).

        Đây là đường DUY NHẤT đặt lại mốc TTL: ``approved_at = now`` tại thời
        điểm duyệt, nên duyệt lại file hết hạn thì file sống lại; sửa nội
        dung không bao giờ làm được điều này."""
        now = self.clock()
        with self.engine.begin() as conn:
            row = conn.execute(select(knowledge_files).where(knowledge_files.c.id == file_id)).first()
            if row is None:
                raise ValueError(f"không có file kiến thức id={file_id}")
            embedding = EMBED_STALE if row.chunk_count else EMBED_NOT_EMBEDDED
            conn.execute(update(knowledge_files).where(knowledge_files.c.id == file_id).values(
                approval_status=APPROVAL_APPROVED, embedding_status=embedding, updated_at=now,
                approved_at=now))
            conn.execute(update(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id).values(
                embedding_status=embedding, updated_at=now))
        return self.get_file(file_id)

    def reject(self, file_id: int) -> dict:
        """Chủ máy từ chối: không được embed nữa (file vẫn còn trên đĩa)."""
        now = self.clock()
        with self.engine.begin() as conn:
            if conn.execute(update(knowledge_files).where(knowledge_files.c.id == file_id).values(
                    approval_status=APPROVAL_REJECTED, embedding_status=EMBED_NOT_EMBEDDED,
                    updated_at=now, approved_at=None)).rowcount == 0:
                raise ValueError(f"không có file kiến thức id={file_id}")
            conn.execute(update(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id).values(
                embedding_status=EMBED_NOT_EMBEDDED, updated_at=now))
        return self.get_file(file_id)

    def expire_stale_lessons(self, *, now: float | None = None) -> list[dict]:
        """Hết hạn các bài học đã duyệt quá TTL: approved → expired, không embed nữa."""
        now = self.clock() if now is None else now
        expired = []
        with self.engine.begin() as conn:
            rows = conn.execute(select(knowledge_files).where(
                (knowledge_files.c.tier == TIER_LESSON)
                & (knowledge_files.c.approval_status == APPROVAL_APPROVED)
                & (knowledge_files.c.active.is_(True)))).all()
            for row in rows:
                file_row = self._file(row)
                if self.is_expired(file_row, now):
                    conn.execute(update(knowledge_files).where(knowledge_files.c.id == row.id).values(
                        approval_status=APPROVAL_EXPIRED, embedding_status=EMBED_NOT_EMBEDDED,
                        updated_at=now))
                    conn.execute(update(knowledge_chunks).where(knowledge_chunks.c.file_id == row.id).values(
                        embedding_status=EMBED_NOT_EMBEDDED, updated_at=now))
                    expired.append({**file_row, "approval_status": APPROVAL_EXPIRED,
                                    "embedding_status": EMBED_NOT_EMBEDDED})
        return expired

    def embeddable_files(self, *, now: float | None = None) -> list[dict]:
        """Các file embedder cần (re-)embed: đã duyệt, còn hiệu lực, chưa embedded/stale."""
        now = self.clock() if now is None else now
        return [r for r in self.list_files()
                if self.is_embeddable(r, now) and r["embedding_status"] in (EMBED_NOT_EMBEDDED, EMBED_STALE)]

    def mark_embedded(self, file_id: int) -> dict:
        """Embedder báo đã ghi vector xong: file + mọi chunk → embedded."""
        now = self.clock()
        with self.engine.begin() as conn:
            row = conn.execute(select(knowledge_files).where(knowledge_files.c.id == file_id)).first()
            if row is None:
                raise ValueError(f"không có file kiến thức id={file_id}")
            if not self.is_embeddable(self._file(row), now):
                raise ValueError(f"file id={file_id} chưa được duyệt/còn hiệu lực nên không được embed")
            conn.execute(update(knowledge_files).where(knowledge_files.c.id == file_id).values(
                embedding_status=EMBED_EMBEDDED, updated_at=now))
            conn.execute(update(knowledge_chunks).where(knowledge_chunks.c.file_id == file_id).values(
                embedding_status=EMBED_EMBEDDED, updated_at=now))
        return self.get_file(file_id)

    def mark_embedding_failed(self, file_id: int) -> dict:
        now = self.clock()
        with self.engine.begin() as conn:
            if conn.execute(update(knowledge_files).where(knowledge_files.c.id == file_id).values(
                    embedding_status=EMBED_FAILED, updated_at=now)).rowcount == 0:
                raise ValueError(f"không có file kiến thức id={file_id}")
        return self.get_file(file_id)

    # ---------------------------------------------------------- dedup / merge
    def find_duplicates(self, *, repo: str | None = None,
                        threshold: float = DUPLICATE_SIMILARITY) -> list[dict]:
        """Các cặp bài học trùng (Jaccard >= threshold) — ứng viên gộp, chưa gộp.

        Chỉ xét bài ``is_embeddable`` (đã duyệt + còn hiệu lực): nội dung
        pending/rejected/expired không được đối chiếu, nên bản sao chưa
        duyệt của một bài đã duyệt không thành cặp và không lộ đường dẫn/độ
        giống qua API duplicates. Chỉ đối chiếu bài CÙNG repo (luật gộp:
        hai bài học cùng repo mới là ứng viên gộp) — ``repo=None`` nghĩa là
        mọi repo, mỗi repo đối chiếu trong nội bộ của nó, không chéo repo."""
        files = [r for r in self.list_files(tier=TIER_LESSON, repo=repo)
                 if self.is_embeddable(r, self.clock())]
        by_repo: dict[str, list[dict]] = {}
        for file_row in files:
            by_repo.setdefault(file_row["repo"] or "", []).append(file_row)
        pairs = []
        for repo_files in by_repo.values():
            texts = {r["id"]: "\n\n".join(c["text"] for c in self.list_chunks(r["id"]))
                     for r in repo_files}
            for i, left in enumerate(repo_files):
                for right in repo_files[i + 1:]:
                    score = similarity(texts[left["id"]], texts[right["id"]])
                    if score >= threshold:
                        pairs.append({"source_id": left["id"], "target_id": right["id"],
                                      "source_path": left["rel_path"],
                                      "target_path": right["rel_path"],
                                      "similarity": round(score, 3)})
        return pairs

    def _merge_block_reason(self, file_row: dict, role: str, now: float) -> str | None:
        """Lý do một đầu gộp bị chặn (None khi đầu đó gộp được).

        Cổng là ``is_embeddable`` — đã duyệt VÀ còn hiệu lực theo mốc
        ``approved_at``. Lý do nêu rõ đầu nào (nguồn/đích) và trạng thái gì,
        để API trả 400 đọc được thay vì một câu chung chung."""
        if self.is_embeddable(file_row, now):
            return None
        status = file_row["approval_status"]
        if status == APPROVAL_PENDING:
            detail = "đang chờ duyệt"
        elif status == APPROVAL_REJECTED:
            detail = "đã bị từ chối"
        elif status == APPROVAL_EXPIRED or self.is_expired(file_row, now):
            detail = "đã hết hạn, cần duyệt lại trước khi gộp"
        else:
            detail = f"trạng thái '{status}'"
        return (f"không gộp được: bài {role} '{file_row['rel_path']}' {detail} — "
                f"chỉ gộp hai bài đã duyệt còn hiệu lực")

    @staticmethod
    def _read_merge_text(root: Path, file_row: dict, role: str) -> str:
        """Đọc nội dung một đầu gộp; file không đọc được → ValueError sạch.

        Bài nhị phân đã duyệt (index bỏ qua, 0 chunk, vẫn duyệt được) đọc
        bằng ``read_text`` sẽ ném ``UnicodeDecodeError`` — một ``ValueError``
        mang nguyên văn lỗi codec ("'utf-8' codec can't decode byte ..."),
        và route merge trả ``str(exc)`` thành 400 nên lỗi thô lọt ra UI.
        Dịch tại đây thành câu tiếng Việt rõ nguyên nhân + đầu nào hỏng;
        file mất/không đọc được trên đĩa (``OSError``) cũng vậy thay vì 500.
        Cả hai đầu được đọc trước khi chạm đĩa nên lỗi ở đây không để lại
        trạng thái gộp dở."""
        try:
            return (root / file_row["rel_path"]).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ValueError(
                f"không gộp được: bài {role} '{file_row['rel_path']}' không đọc "
                f"được dạng văn bản (file không phải văn bản UTF-8) — thay nội "
                f"dung bằng văn bản rồi gộp lại") from None
        except OSError:
            raise ValueError(
                f"không gộp được: bài {role} '{file_row['rel_path']}' không đọc "
                f"được trên đĩa — kiểm tra lại file rồi gộp lại") from None

    def merge_lessons(self, root: str | Path, source_id: int, target_id: int) -> dict:
        """Gộp bài nguồn vào bài đích: chèn nội dung nguồn vào cuối file đích,
        chunk lại đích, xóa file nguồn, giữ hàng nguồn làm tombstone.

        Cả hai đầu phải ``is_embeddable`` (đã duyệt + còn hiệu lực): gộp bài
        pending/rejected vào bài đã duyệt sẽ đưa nội dung chưa duyệt vào cây
        + RAG, gộp bài đã duyệt vào bài pending sẽ làm bài đã duyệt biến
        mất — cả hai chiều đều bị chặn trước khi chạm đĩa. Đầu nào không
        đọc được dạng văn bản cũng bị chặn như vậy (``_read_merge_text``).
        Toàn bộ thao tác
        chạy dưới ``_sync_lock``: một lượt sync đồng thời không gỡ hàng
        nguồn trong khoảng file nguồn đã xóa mà tombstone chưa ghi."""
        with self._sync_lock:
            return self._merge_lessons_locked(root, source_id, target_id)

    def _merge_lessons_locked(self, root: str | Path, source_id: int, target_id: int) -> dict:
        if source_id == target_id:
            raise ValueError("không gộp một bài học vào chính nó")
        source, target = self.get_file(source_id), self.get_file(target_id)
        if source is None or target is None:
            raise ValueError("không có bài học nguồn hoặc đích")
        if source["tier"] != TIER_LESSON or target["tier"] != TIER_LESSON:
            raise ValueError("chỉ gộp bài học (tier 'lesson') với nhau")
        if (source["repo"] or "") != (target["repo"] or ""):
            # Gộp chéo repo sẽ dời bài học của repo này vào cây của repo
            # kia và làm sai nguồn gốc bài học; dedup chỉ nêu cặp cùng repo.
            raise ValueError(f"chỉ gộp bài học cùng repo (bài nguồn thuộc repo "
                             f"'{source['repo']}', bài đích thuộc repo '{target['repo']}')")
        if not source["active"] or not target["active"]:
            raise ValueError("không gộp bài học đã bị gộp/xóa")
        now = self.clock()
        for file_row, role in ((source, "nguồn"), (target, "đích")):
            reason = self._merge_block_reason(file_row, role, now)
            if reason is not None:
                raise ValueError(reason)
        root = Path(root)
        source_text = self._read_merge_text(root, source, "nguồn")
        target_text = self._read_merge_text(root, target, "đích")
        merged = (target_text.rstrip("\n") + "\n\n## Gộp từ " + source["rel_path"]
                  + "\n\n" + source_text.strip() + "\n")
        self.update_file_text(root, target["rel_path"], merged)
        (root / source["rel_path"]).unlink()
        now = self.clock()
        with self.engine.begin() as conn:
            conn.execute(update(knowledge_files).where(knowledge_files.c.id == source_id).values(
                active=False, merged_into=target_id, embedding_status=EMBED_NOT_EMBEDDED,
                updated_at=now))
            conn.execute(delete(knowledge_chunks).where(knowledge_chunks.c.file_id == source_id))
        return self.get_file(target_id)


def migrate_knowledge(engine) -> int:
    """Áp schema trang Kiến thức lên engine của web (xem ``KnowledgeStore.migrate``)."""
    return KnowledgeStore(engine).migrate()


def rollback_knowledge(engine) -> None:
    """Gỡ schema trang Kiến thức (chỉ 3 bảng knowledge_*, xem ``KnowledgeStore.rollback``)."""
    KnowledgeStore(engine).rollback()
