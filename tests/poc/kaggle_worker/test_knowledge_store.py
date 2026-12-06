"""Lane DB/state — trang Kiến thức: cây thư mục + metadata SQLite (knowledge_store).

Kiểm chứng bằng SQLite thật (file trong tmp_path) + file .md thật trong thư
mục tạm; không đụng DB demo nào, không sửa db.py/store.py hay test chung.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from poc.kaggle_worker.web import knowledge_store as ks
from poc.kaggle_worker.web.db import SCHEMA_VERSION, Store, connect, sqlite_url


def _store(tmp_path: Path, now: float = 1_700_000_000.0) -> tuple[ks.KnowledgeStore, Path, Path]:
    """DB SQLite thật + cây ``kite/`` thật; clock cố định để kiểm hết hạn."""
    clock = [now]

    def tick() -> float:
        return clock[0]

    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    store = ks.KnowledgeStore(engine, clock=tick)
    assert store.migrate() == ks.KNOWLEDGE_SCHEMA_VERSION
    root = tmp_path / "kite"
    store._advance = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    return store, root, tmp_path


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


KNOW_DOC = "# Cài đặt\n\nChạy `pip install`.\n\n## Mạng\n\nCần Internet.\n"
LESSON_A = "# Không sửa main\n\nKhông commit trực tiếp vào main.\n\n## Lý do\n\nMain phải luôn xanh.\n"
LESSON_B = "# Không sửa main\n\nKhông commit trực tiếp vào main.\n\n## Lý do\n\nMain phải luôn xanh.\n"


# ------------------------------------------------------------------ chunking
def test_chunk_theo_heading_cap_1_2_doan_mo_dau_thanh_chunk_0():
    chunks = ks.chunk_markdown("# A\n\nNội dung A.\n\n### Chi tiết\n\nVẫn trong A.\n\n## B\n\nNội dung B.\n")
    assert [(c.heading, c.heading_level) for c in chunks] == [("A", 1), ("B", 2)]
    assert "Chi tiết" in chunks[0].text and "Nội dung A" in chunks[0].text
    assert chunks[1].text.endswith("Nội dung B.")
    assert ks.chunk_markdown("Chỉ một đoạn, không heading.") == [
        ks.Chunk(heading="", heading_level=0, text="Chỉ một đoạn, không heading.")]
    assert ks.chunk_markdown("") == [] and ks.chunk_markdown("   \n\n  ") == []


def test_chunk_qua_dai_cat_o_ranh_gioi_doan_van():
    long_text = "# Dài\n\n" + "\n\n".join(f"Đoạn {i} " + "x" * 100 for i in range(60))
    chunks = ks.chunk_markdown(long_text)
    assert len(chunks) > 1 and all(len(c.text) <= ks.MAX_CHUNK_CHARS for c in chunks)
    assert all(c.heading == "Dài" for c in chunks)


def test_giong_nhau_gan_giong_khi_gan_giong_nhau():
    assert ks.similarity("mật khẩu không hard-code", "mat khau khong hard-code") == 1.0
    assert ks.similarity("a b c", "a b d") == 0.5
    assert ks.similarity("", "a") == 0.0


def test_fold_doi_chu_d_thanh_d():
    # đ/Đ không phân rã dưới NFKD nên _fold phải đổi tay thành d (sau lower,
    # để Đ hoa cũng đổi được): không thì similarity("Đổi mật khẩu",
    # "doi mat khau") chỉ được 0.5 thay vì 1.0.
    assert ks._fold("Đ") == "d" and ks._fold("đ") == "d"
    assert ks._fold("Đổi mật khẩu") == "doi mat khau"
    assert ks.similarity("Đổi mật khẩu", "doi mat khau") == 1.0
    assert ks.similarity("đổi mật khẩu", "doi mat khau") == 1.0
    assert ks.similarity("ĐỔI MẬT KHẨU", "doi mat khau") == 1.0


# ------------------------------------------------------------------ migrate / rollback
def test_migrate_idempotent_rollback_chi_go_bang_knowledge_khong_dung_db_web(tmp_path):
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    web = Store(engine)
    assert web.migrate() == SCHEMA_VERSION
    uid = web.create_user("han", "hash", "sealed")
    assert web.user(uid).username == "han"
    store = ks.KnowledgeStore(engine)
    assert store.migrate() == 2 and store.migrate() == 2 and store.schema_version() == 2
    # Rollback chỉ gỡ 3 bảng knowledge_*: bảng users của web vẫn nguyên.
    store.rollback()
    assert store.schema_version() == 0
    assert web.user(uid).username == "han" and web.migrate() == SCHEMA_VERSION
    assert store.migrate() == 2  # áp lại được từ đầu


def test_migrate_khong_mat_du_lieu_da_co(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/deploy/cai-dat.md", KNOW_DOC)
    saved = store.register_file(root, "Kiến thức/deploy/cai-dat.md")
    assert store.migrate() == 2  # chạy lại: hàng cũ còn nguyên
    assert store.get_file(saved["id"])["rel_path"] == "Kiến thức/deploy/cai-dat.md"


# ------------------------------------------------------------------ tree + metadata
def test_cay_thu_muc_kien_thuc_bai_hoc_voi_metadata_day_du(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/trien-khai/cai-dat.md", KNOW_DOC)
    _write(root, "Bài học/praxon/khong-sua-main.md", LESSON_A)
    doc = store.register_file(root, "Kiến thức/trien-khai/cai-dat.md")
    lesson = store.register_file(root, "Bài học/praxon/khong-sua-main.md")
    assert (doc["tier"], doc["topic"], doc["repo"]) == ("knowledge", "trien-khai", None)
    assert (lesson["tier"], lesson["repo"], lesson["topic"]) == ("lesson", "praxon", None)
    assert doc["chunk_count"] == 2 and lesson["chunk_count"] == 2
    assert len(doc["content_hash"]) == 64 and doc["created_at"] == doc["updated_at"]
    # Tài liệu kiến thức duyệt ngay khi vào cây; bài học chờ duyệt.
    assert doc["approval_status"] == "approved" and lesson["approval_status"] == "pending"
    chunks = store.list_chunks(doc["id"])
    assert [c["heading"] for c in chunks] == ["Cài đặt", "Mạng"]
    assert store.list_files(tier="lesson", repo="praxon")[0]["id"] == lesson["id"]
    assert store.list_files(topic="trien-khai")[0]["id"] == doc["id"]


def test_duong_dan_ngoai_cay_bi_chan(tmp_path):
    store, root, _ = _store(tmp_path)
    for bad in ("../ngoai.md", "/tmp/x.md", "Khac/a/b.md", "Kiến thức/a.md",
                "Kiến thức/a/b.txt", "Bài học//b.md", "Kiến thức/a/../../b.md"):
        with pytest.raises((ValueError, FileNotFoundError)):
            store.register_file(root, bad)
    with pytest.raises(FileNotFoundError):
        store.register_file(root, "Kiến thức/chua-co/file.md")


def test_file_location_dat_file_dung_cho(tmp_path):
    store, root, _ = _store(tmp_path)
    path = ks.file_location(root, "lesson", "praxon", "ghi-nho.md")
    assert path == root / "Bài học" / "praxon" / "ghi-nho.md"
    with pytest.raises(ValueError):
        ks.file_location(root, "lesson", "praxon", "x.txt")
    assert ks.default_root(tmp_path) == tmp_path / "kite"


# ------------------------------------------------------------------ approval / embedding gate
def test_chi_bai_da_duyet_moi_duoc_embed_pending_khong(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/trien-khai/cai-dat.md", KNOW_DOC)
    _write(root, "Bài học/praxon/khong-sua-main.md", LESSON_A)
    doc = store.register_file(root, "Kiến thức/trien-khai/cai-dat.md")
    lesson = store.register_file(root, "Bài học/praxon/khong-sua-main.md")
    assert store.is_embeddable(doc) and not store.is_embeddable(lesson)
    assert [f["id"] for f in store.embeddable_files()] == [doc["id"]]
    # Chưa embed thì mark_embedded báo lỗi cho bài pending.
    with pytest.raises(ValueError):
        store.mark_embedded(lesson["id"])
    approved = store.approve(lesson["id"])
    assert approved["approval_status"] == "approved" and approved["embedding_status"] == "stale"
    assert {f["id"] for f in store.embeddable_files()} == {doc["id"], lesson["id"]}
    assert store.mark_embedded(lesson["id"])["embedding_status"] == "embedded"
    assert all(c["embedding_status"] == "embedded" for c in store.list_chunks(lesson["id"]))
    assert [f["id"] for f in store.embeddable_files()] == [doc["id"]]
    rejected = store.reject(doc["id"])
    assert rejected["approval_status"] == "rejected" and rejected["embedding_status"] == "not_embedded"
    assert store.embeddable_files() == []


def test_sua_file_chunk_lai_va_stale_ngay(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/trien-khai/cai-dat.md", KNOW_DOC)
    doc = store.register_file(root, "Kiến thức/trien-khai/cai-dat.md")
    store.mark_embedded(doc["id"])
    assert store.get_file(doc["id"])["embedding_status"] == "embedded"
    # Sửa tay ngoài store: sync_file phát hiện qua hash, chunk lại + stale.
    _write(root, "Kiến thức/trien-khai/cai-dat.md", KNOW_DOC + "\n## Mới\n\nThêm mục.\n")
    synced = store.sync_file(root, "Kiến thức/trien-khai/cai-dat.md")
    assert synced["changed"] is True and synced["chunk_count"] == 3
    assert synced["embedding_status"] == "stale"
    assert store.list_chunks(doc["id"])[-1]["heading"] == "Mới"
    # Không đổi thì no-op.
    assert store.sync_file(root, "Kiến thức/trien-khai/cai-dat.md")["changed"] is False
    # Sửa qua store: ghi nguyên tử + chunk + stale trong một lần.
    edited = store.update_file_text(root, "Kiến thức/trien-khai/cai-dat.md", "# Đổi tên\n\nNội dung mới.\n")
    assert edited["chunk_count"] == 1 and edited["embedding_status"] == "stale"
    assert (root / "Kiến thức/trien-khai/cai-dat.md").read_text(encoding="utf-8").startswith("# Đổi tên")


def test_sync_tree_phat_hien_them_sua_xoa(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/mot.md", "# Một\n\nNội dung.\n")
    _write(root, "Bài học/praxon/hai.md", "# Hai\n\nNội dung.\n")
    report = store.sync_tree(root)
    assert report["added"] == ["Bài học/praxon/hai.md", "Kiến thức/a/mot.md"] and report["unchanged"] == 0
    assert store.sync_tree(root)["unchanged"] == 2
    _write(root, "Kiến thức/a/mot.md", "# Một\n\nNội dung đã sửa.\n")
    (root / "Bài học/praxon/hai.md").unlink()
    report = store.sync_tree(root)
    assert report["updated"] == ["Kiến thức/a/mot.md"] and report["removed"] == ["Bài học/praxon/hai.md"]
    assert store.list_files() and len(store.list_files()) == 1


# ------------------------------------------------------------------ expiry
def test_bai_hoc_cu_het_han_tai_lieu_khong_het_han_duyet_lai_song(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/cu.md", KNOW_DOC)
    _write(root, "Bài học/praxon/cu.md", LESSON_A)
    doc = store.register_file(root, "Kiến thức/a/cu.md")
    lesson = store.register_file(root, "Bài học/praxon/cu.md")
    store.approve(lesson["id"])
    # Quá TTL 180 ngày: bài học hết hạn, tài liệu không.
    store._advance(ks.LESSON_TTL_SECONDS + 1)
    expired = store.expire_stale_lessons()
    assert [e["id"] for e in expired] == [lesson["id"]]
    assert store.get_file(lesson["id"])["approval_status"] == "expired"
    assert not store.is_embeddable(store.get_file(lesson["id"]))
    assert store.get_file(doc["id"])["approval_status"] == "approved"
    # Duyệt lại thì sống lại (approved_at mới = mốc TTL mới).
    revived = store.approve(lesson["id"])
    assert revived["approval_status"] == "approved"
    assert revived["approved_at"] == store.clock()
    assert store.is_embeddable(revived, now=store.clock())
    assert store.expire_stale_lessons() == []


def test_pending_nhom_theo_repo_duyet_roi_vao_cay(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/a.md", LESSON_A)
    _write(root, "Bài học/praxon/b.md", LESSON_B)
    _write(root, "Bài học/kite/c.md", "# Chuyện khác\n\nNội dung hoàn toàn khác.\n")
    for rel in ("Bài học/praxon/a.md", "Bài học/praxon/b.md", "Bài học/kite/c.md"):
        store.register_file(root, rel)
    # Pending nhóm theo repo (store lọc tier + approval, caller nhóm theo repo).
    pending = store.list_files(tier="lesson", approval="pending")
    grouped: dict[str, list[str]] = {}
    for row in pending:
        grouped.setdefault(row["repo"], []).append(row["rel_path"])
    assert grouped == {
        "praxon": ["Bài học/praxon/a.md", "Bài học/praxon/b.md"],
        "kite": ["Bài học/kite/c.md"],
    }
    assert store.list_files(tier="lesson", approval="approved") == []
    # Duyệt một bài pending → vào cây đã duyệt + được embed.
    lesson = store.get_file(rel_path="Bài học/praxon/a.md")
    approved = store.approve(lesson["id"])
    assert approved["approval_status"] == "approved"
    # is_embeddable/is_expired mặc định lấy time.time() thật; test dùng clock
    # cố định (1.7e9, 11/2023) nên phải truyền now = clock của store — nếu
    # không, bài học bị tính là quá TTL 180 ngày so với giờ thật.
    assert store.is_embeddable(approved, now=store.clock())
    assert [
        f["rel_path"] for f in store.list_files(tier="lesson", approval="approved")
    ] == ["Bài học/praxon/a.md"]
    assert lesson["id"] in [f["id"] for f in store.embeddable_files()]
    assert store.sync_tree(root)["unchanged"] == 3  # vẫn trong cây trên đĩa


# ------------------------------------------------------------------ dedup / merge
def test_bai_trung_duoc_phat_hien_va_gop_giu_tombstone(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/a.md", LESSON_A)
    _write(root, "Bài học/praxon/b.md", LESSON_B)
    _write(root, "Bài học/praxon/khac.md", "# Chuyện khác\n\nNội dung hoàn toàn khác.\n")
    for rel in ("Bài học/praxon/a.md", "Bài học/praxon/b.md", "Bài học/praxon/khac.md"):
        store.register_file(root, rel)
    # Cổng dedup/merge chỉ xét bài đã duyệt còn hiệu lực: duyệt cả cặp trùng.
    for rel in ("Bài học/praxon/a.md", "Bài học/praxon/b.md"):
        store.approve(store.get_file(rel_path=rel)["id"])
    pairs = store.find_duplicates(repo="praxon")
    assert len(pairs) == 1 and pairs[0]["similarity"] == 1.0
    assert {pairs[0]["source_id"], pairs[0]["target_id"]} == {
        store.get_file(rel_path="Bài học/praxon/a.md")["id"],
        store.get_file(rel_path="Bài học/praxon/b.md")["id"]}
    target = store.merge_lessons(root, pairs[0]["source_id"], pairs[0]["target_id"])
    assert "Gộp từ" in (root / target["rel_path"]).read_text(encoding="utf-8")
    assert target["chunk_count"] >= 3
    assert not (root / pairs[0]["source_path"]).exists()  # file nguồn đã xóa
    tombstone = store.get_file(pairs[0]["source_id"])
    assert tombstone["active"] is False and tombstone["merged_into"] == target["id"]
    assert store.find_duplicates(repo="praxon") == []  # đã gộp thì hết cặp trùng
    assert store.list_files() and all(f["id"] != pairs[0]["source_id"] for f in store.list_files())
    # sync_tree không xóa tombstone dù file nguồn đã mất.
    assert store.sync_tree(root)["removed"] == []
    assert store.get_file(pairs[0]["source_id"])["merged_into"] == target["id"]
    with pytest.raises(ValueError):
        store.merge_lessons(root, target["id"], target["id"])


def test_trung_sat_nguong_chi_khac_d_duoc_phat_hien(tmp_path):
    # Hồi quy bug _fold thiếu đ→d: hai bài chỉ khác nhau ở đ/d + một từ
    # (9/11 từ chung = 0.818 ≥ 0.8) phải được nêu là trùng. Trước khi sửa,
    # đ/Đ tính là từ khác hẳn nên chỉ còn 7/13 ≈ 0.538 < 0.8 và lọt.
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/a.md", "Đổi mật khẩu theo định kỳ mỗi tháng một lần\n")
    _write(root, "Bài học/praxon/b.md", "doi mat khau theo dinh ky moi thang hai lan\n")
    for rel in ("Bài học/praxon/a.md", "Bài học/praxon/b.md"):
        store.approve(store.register_file(root, rel)["id"])
    assert ks.similarity(
        "Đổi mật khẩu theo định kỳ mỗi tháng một lần",
        "doi mat khau theo dinh ky moi thang hai lan",
    ) == pytest.approx(9 / 11)
    pairs = store.find_duplicates(repo="praxon")
    assert len(pairs) == 1 and pairs[0]["similarity"] == 0.818


def test_is_embeddable_bien_ttl_va_ma_tran_trang_thai(tmp_path):
    ttl = ks.LESSON_TTL_SECONDS
    lesson = {"tier": "lesson", "approval_status": "approved", "active": True,
              "updated_at": 1000.0}
    # Biên TTL: đúng TTL chưa hết hạn (so sánh >), quá 1 giây thì hết.
    assert ks.KnowledgeStore.is_expired(lesson, now=1000.0 + ttl) is False
    assert ks.KnowledgeStore.is_expired(lesson, now=1000.0 + ttl + 1) is True
    assert ks.KnowledgeStore.is_embeddable(lesson, now=1000.0 + ttl) is True
    assert ks.KnowledgeStore.is_embeddable(lesson, now=1000.0 + ttl + 1) is False
    # Mốc TTL là approved_at khi có: sửa gần đây (updated_at mới) không cứu
    # được bài duyệt đã lâu; và ngược lại, updated_at cũ không giết bài mới
    # duyệt lại.
    edited_recently = {**lesson, "approved_at": 1000.0, "updated_at": 1000.0 + ttl + 5000}
    assert ks.KnowledgeStore.is_expired(edited_recently, now=1000.0 + ttl + 5000) is True
    reapproved = {**lesson, "approved_at": 1000.0 + ttl, "updated_at": 1000.0}
    assert ks.KnowledgeStore.is_expired(reapproved, now=1000.0 + ttl + 1) is False
    # Tài liệu kiến thức không bao giờ hết hạn theo TTL bài học.
    doc = {**lesson, "tier": "knowledge"}
    assert ks.KnowledgeStore.is_embeddable(doc, now=1000.0 + 100 * ttl) is True
    # Ma trận trạng thái: chỉ approved + active mới embeddable.
    for status in ("pending", "rejected", "expired"):
        assert ks.KnowledgeStore.is_embeddable(
            {**lesson, "approval_status": status}, now=1000.0) is False
    assert ks.KnowledgeStore.is_embeddable({**lesson, "active": False}, now=1000.0) is False
    # Trên store thật: bài approved quá TTL đã rời embeddable NGAY, trước khi
    # expire_stale_lessons đổi trạng thái sang expired.
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/cu.md", LESSON_A)
    row = store.register_file(root, "Bài học/praxon/cu.md")
    store.approve(row["id"])
    store._advance(ttl + 1)
    fresh = store.get_file(row["id"])
    assert fresh["approval_status"] == "approved"  # chưa chạy expire
    assert store.is_embeddable(fresh, now=store.clock()) is False
    assert store.embeddable_files() == []
    assert store.list_files(embeddable_only=True) == []


# ------------------------------------------------- k1-fix: cổng duyệt của merge/TTL/duplicates
def _lesson_row(store, root, name, text, status):
    rel = f"Bài học/praxon/{name}.md"
    _write(root, rel, text)
    row = store.register_file(root, rel)
    if status == "approved":
        row = store.approve(row["id"])
    elif status == "rejected":
        row = store.reject(row["id"])
    return row


def test_merge_chan_ca_ba_chieu_lot_cong_duyet(tmp_path):
    # L1 (k1-review, CAO): merge không kiểm trạng thái thì nội dung chưa
    # duyệt/đã từ chối vào thẳng cây + RAG, và bài đã duyệt gộp vào pending
    # thì biến mất. Cả ba chiều phải bị chặn, cây/chunk không đổi.
    store, root, _ = _store(tmp_path)
    approved = _lesson_row(store, root, "duyet", "# Duyệt\n\nNội dung đã duyệt.\n", "approved")
    pending = _lesson_row(store, root, "cho", "# Chờ\n\nNội dung chờ CHUA-DUYET.\n", "pending")
    rejected = _lesson_row(store, root, "tu-choi", "# Từ chối\n\nNội dung TU-CHOI.\n", "rejected")
    target_text_before = (root / approved["rel_path"]).read_text(encoding="utf-8")
    chunks_before = [c["text"] for c in store.list_chunks(approved["id"])]

    with pytest.raises(ValueError, match="bài nguồn .* đang chờ duyệt"):
        store.merge_lessons(root, pending["id"], approved["id"])
    with pytest.raises(ValueError, match="bài nguồn .* đã bị từ chối"):
        store.merge_lessons(root, rejected["id"], approved["id"])
    with pytest.raises(ValueError, match="bài đích .* đang chờ duyệt"):
        store.merge_lessons(root, approved["id"], pending["id"])

    # Không đầu nào bị chạm: đích nguyên văn + chunk nguyên, nguồn còn active.
    assert (root / approved["rel_path"]).read_text(encoding="utf-8") == target_text_before
    assert [c["text"] for c in store.list_chunks(approved["id"])] == chunks_before
    assert store.get_file(approved["id"])["active"] is True
    assert store.get_file(pending["id"])["active"] is True
    assert store.get_file(rejected["id"])["active"] is True
    embeddable_text = "\n".join(
        c["text"] for f in store.list_files(embeddable_only=True)
        for c in store.list_chunks(f["id"]))
    assert "CHUA-DUYET" not in embeddable_text and "TU-CHOI" not in embeddable_text
    # Bài đã duyệt quá TTL cũng không gộp được (đích hết hạn).
    store._advance(ks.LESSON_TTL_SECONDS + 1)
    fresh = _lesson_row(store, root, "moi", "# Mới\n\nNội dung mới.\n", "approved")
    with pytest.raises(ValueError, match="bài đích .* đã hết hạn"):
        store.merge_lessons(root, fresh["id"], approved["id"])
    with pytest.raises(ValueError, match="bài nguồn .* đã hết hạn"):
        store.merge_lessons(root, approved["id"], fresh["id"])


def test_sua_file_qua_ttl_khong_tu_gia_han_duyet_lai_moi_song(tmp_path):
    # L2 (k1-review): TTL tính theo approved_at; sửa file quá TTL (qua
    # update_file_text lẫn sửa trên đĩa + sync) không đặt lại mốc.
    store, root, _ = _store(tmp_path)
    row = _lesson_row(store, root, "ttl", "# TTL\n\nNội dung ban đầu.\n", "approved")
    approved_at = row["approved_at"]
    assert approved_at == store.clock()
    store._advance(ks.LESSON_TTL_SECONDS + 86400)
    assert store.is_embeddable(store.get_file(row["id"]), now=store.clock()) is False

    edited = store.update_file_text(root, row["rel_path"], "# TTL\n\nNội dung đã sửa.\n")
    assert edited["approved_at"] == approved_at  # mốc duyệt không dời
    assert edited["updated_at"] == store.clock()  # chỉ mốc sửa dời
    assert store.is_embeddable(edited, now=store.clock()) is False
    assert store.list_files(embeddable_only=True) == []
    assert store.expire_stale_lessons() and store.get_file(row["id"])["approval_status"] == "expired"

    # Sửa trên đĩa + sync cũng không sống lại.
    _write(root, row["rel_path"], "# TTL\n\nSửa tay trên đĩa.\n")
    synced = store.sync_file(root, row["rel_path"])
    assert synced["approved_at"] == approved_at
    assert store.is_embeddable(synced, now=store.clock()) is False

    # Duyệt lại: approved_at mới, vào lại embeddable.
    revived = store.approve(row["id"])
    assert revived["approved_at"] == store.clock()
    assert store.is_embeddable(revived, now=store.clock()) is True


def test_duplicates_khong_lo_noi_dung_chua_duyet(tmp_path):
    # L3 (k1-review): bản sao pending/rejected nguyên văn của bài approved
    # không thành cặp trùng; cặp approved+approved vẫn được nêu.
    store, root, _ = _store(tmp_path)
    text = "# Trùng\n\nNội dung trùng lặp hoàn toàn giống nhau từng chữ một.\n"
    _lesson_row(store, root, "goc", text, "approved")
    _lesson_row(store, root, "ban-sao-cho", text, "pending")
    _lesson_row(store, root, "ban-sao-tu-choi", text, "rejected")
    assert store.find_duplicates(repo="praxon") == []
    copy_ok = _lesson_row(store, root, "ban-sao-duyet", text, "approved")
    pairs = store.find_duplicates(repo="praxon")
    assert len(pairs) == 1
    assert {pairs[0]["source_id"], pairs[0]["target_id"]} == {
        store.get_file(rel_path="Bài học/praxon/goc.md")["id"], copy_ok["id"]}


def test_migrate_v1_len_v2_dien_moc_du_phong_mot_lan(tmp_path):
    # DB v1 thật (DDL cũ không có approved_at, version=1): migrate thêm cột,
    # điền approved_at = updated_at cho hàng approved, ghi version 2; sửa
    # file sau đó không dời mốc dự phòng.
    import hashlib

    from sqlalchemy import text as sql_text

    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    root = tmp_path / "kite"
    rel = "Bài học/praxon/cu.md"
    _write(root, rel, LESSON_A)
    digest = hashlib.sha256((root / rel).read_bytes()).hexdigest()
    with engine.begin() as conn:
        conn.execute(sql_text(
            "CREATE TABLE knowledge_files (id INTEGER PRIMARY KEY, rel_path VARCHAR(500) UNIQUE NOT NULL,"
            " tier VARCHAR(20) NOT NULL, repo VARCHAR(200), topic VARCHAR(200),"
            " approval_status VARCHAR(20) NOT NULL, embedding_status VARCHAR(20) NOT NULL,"
            " chunk_count INTEGER NOT NULL, content_hash VARCHAR(64) NOT NULL,"
            " source_doc_id VARCHAR(32), merged_into INTEGER, active BOOLEAN NOT NULL,"
            " created_at FLOAT NOT NULL, updated_at FLOAT NOT NULL)"))
        conn.execute(sql_text(
            "CREATE TABLE knowledge_chunks (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL,"
            " idx INTEGER NOT NULL, heading TEXT NOT NULL, heading_level INTEGER NOT NULL,"
            " text TEXT NOT NULL, embedding_status VARCHAR(20) NOT NULL, updated_at FLOAT NOT NULL)"))
        conn.execute(sql_text("CREATE TABLE knowledge_schema_version (version INTEGER NOT NULL)"))
        conn.execute(sql_text("INSERT INTO knowledge_schema_version VALUES (1)"))
        conn.execute(sql_text(
            "INSERT INTO knowledge_files (rel_path, tier, repo, approval_status, embedding_status,"
            " chunk_count, content_hash, active, created_at, updated_at)"
            " VALUES (:r, 'lesson', 'praxon', 'approved', 'embedded', 2, :h, 1, 1000.0, 1000.0)"),
            {"r": rel, "h": digest})
    store = ks.KnowledgeStore(engine, clock=lambda: 1000.0 + ks.LESSON_TTL_SECONDS + 10)
    assert store.migrate() == 2 and store.schema_version() == 2
    row = store.get_file(rel_path=rel)
    assert row["approved_at"] == 1000.0  # mốc dự phòng = updated_at lúc nâng cấp
    assert store.is_expired(row, now=store.clock()) is True
    # Sửa nội dung sau nâng cấp: mốc dự phòng đã vật chất hóa, không dời.
    edited = store.update_file_text(root, rel, "# Cũ\n\nNội dung sửa sau nâng cấp.\n")
    assert edited["approved_at"] == 1000.0
    assert store.is_embeddable(edited, now=store.clock()) is False
    assert store.migrate() == 2  # chạy lại không dời mốc
    assert store.get_file(rel_path=rel)["approved_at"] == 1000.0


def test_sync_dong_thoi_khong_loi_unique_khong_trung_hang(tmp_path):
    # Hồi quy race k1-test-e2e: FE gọi GET / + GET /lessons/pending song
    # song, cả hai sync_tree trên file chưa đăng ký → trước đây 7/8 luồng
    # ăn UNIQUE constraint failed: knowledge_files.rel_path → 500. Nay:
    # 8 luồng (2 store instance cùng engine — khóa instance không cứu
    # được, phải nhờ savepoint + thử lại giao dịch mới) → 0 lỗi, mỗi file
    # đúng một hàng, chunk không trùng idx.
    import threading

    store, root, _ = _store(tmp_path)
    other = ks.KnowledgeStore(store.engine, clock=store.clock)
    rels = [
        ("Kiến thức/huong-dan/huong-dan.md", "# Hướng dẫn\n\nNội dung một.\n\n## Phần hai\n\nNội dung hai.\n"),
        ("Kiến thức/trien-khai/trien-khai.md", "# Triển khai\n\nNội dung.\n"),
        ("Bài học/repo-x/bai-dat-tay.md", "# Bài đặt tay\n\nNội dung đặt tay.\n"),
    ]
    for rel, text in rels:
        _write(root, rel, text)
    errors: list[str] = []
    barrier = threading.Barrier(8)

    def call(i: int) -> None:
        barrier.wait()
        current = store if i % 2 == 0 else other
        try:
            if i % 3 == 0:
                current.register_file(root, rels[0][0])
            else:
                current.sync_tree(root)
        except Exception as exc:  # noqa: BLE001 - test đếm mọi lỗi
            errors.append(f"thread-{i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=call, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    files = store.list_files()
    assert sorted(f["rel_path"] for f in files) == sorted(rel for rel, _ in rels)
    for file_row in files:
        chunks = store.list_chunks(file_row["id"])
        assert len(chunks) == file_row["chunk_count"]
        assert len({c["idx"] for c in chunks}) == len(chunks)
    # Vòng hai (đã đăng ký hết) cũng sạch và báo unchanged đủ 3.
    report = store.sync_tree(root)
    assert report["added"] == [] and report["updated"] == [] and report["unchanged"] == 3


def test_list_files_loc_pending_cho_tab_cho_duyet(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/a.md", LESSON_A)
    _write(root, "Bài học/kite/b.md", LESSON_B)
    _write(root, "Kiến thức/x/c.md", KNOW_DOC)
    for rel in ("Bài học/praxon/a.md", "Bài học/kite/b.md", "Kiến thức/x/c.md"):
        store.register_file(root, rel)
    # Tab Chờ duyệt (phía file) = list_files(approval="pending"), thứ tự rel_path;
    # tài liệu kiến thức duyệt ngay nên không bao giờ nằm trong danh sách này.
    pending = store.list_files(approval="pending")
    assert [f["rel_path"] for f in pending] == ["Bài học/kite/b.md", "Bài học/praxon/a.md"]
    a = store.get_file(rel_path="Bài học/praxon/a.md")
    store.reject(a["id"])
    assert [f["rel_path"] for f in store.list_files(approval="pending")] == ["Bài học/kite/b.md"]
    b = store.get_file(rel_path="Bài học/kite/b.md")
    store.approve(b["id"])
    assert store.list_files(approval="pending") == []


def test_delete_file_xoa_ca_dia_lan_db(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/mot.md", KNOW_DOC)
    doc = store.register_file(root, "Kiến thức/a/mot.md")
    assert store.delete_file(root, doc["id"]) is True
    assert not (root / "Kiến thức/a/mot.md").exists()
    assert store.get_file(doc["id"]) is None and store.list_chunks(doc["id"]) == []
    assert store.delete_file(root, 9999) is False


# ------------------------------------------------------------------ file không giải mã được (quan sát A3)
BINARY_MD = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x80\x81binary-garbage-token\x00\x01\x02"


def _write_bytes(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_file_md_nhi_phan_bi_bo_qua_khi_index_file_hop_le_ke_ben_van_index(tmp_path):
    # Quan sát A3: file .md nhị phân đặt tay trong tầng Kiến thức trước đây
    # vẫn được index thành chunk rác (decode errors="replace"). Index phải
    # bỏ qua nó (ghi rõ skipped), không sập vòng sync, file tốt kề bên index
    # bình thường và không chunk rác nào vào kho/RAG.
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/tot.md", KNOW_DOC)
    _write_bytes(root, "Kiến thức/a/nhi-phan.md", BINARY_MD)
    report = store.sync_tree(root)
    assert report["skipped"] == ["Kiến thức/a/nhi-phan.md"]
    assert report["added"] == ["Kiến thức/a/tot.md"] and report["unchanged"] == 0
    binary = store.get_file(rel_path="Kiến thức/a/nhi-phan.md")
    assert binary["chunk_count"] == 0 and store.list_chunks(binary["id"]) == []
    assert binary["embedding_status"] == "failed"
    good = store.get_file(rel_path="Kiến thức/a/tot.md")
    assert good["chunk_count"] == 2 and len(store.list_chunks(good["id"])) == 2
    # RAG: file bị bỏ qua không được đưa cho embedder; kho không có chunk rác.
    assert [f["id"] for f in store.embeddable_files()] == [good["id"]]
    all_text = "\n".join(c["text"] for f in store.list_files() for c in store.list_chunks(f["id"]))
    assert "binary-garbage-token" not in all_text and "\ufffd" not in all_text
    # Lượt sync sau vẫn ghi rõ bỏ qua, file tốt là unchanged, không lỗi.
    report = store.sync_tree(root)
    assert report["skipped"] == ["Kiến thức/a/nhi-phan.md"] and report["unchanged"] == 1
    saved = store.sync_file(root, "Kiến thức/a/nhi-phan.md")
    assert saved["skipped"] is True and saved["chunk_count"] == 0
    assert "UTF-8" in saved["skip_reason"]


def test_file_utf8_hong_mot_phan_bi_bo_qua_toan_bo_khong_index_phan_dau(tmp_path):
    # Cùng họ với file nhị phân: UTF-8 hỏng một phần (dãy đa byte bị cắt cụt
    # ở cuối) — bỏ qua toàn bộ file, không index phần đầu hợp lệ.
    store, root, _ = _store(tmp_path)
    _write_bytes(root, "Kiến thức/a/hong.md",
                 "# Tiêu đề tốt\n\nĐoạn đầu hợp lệ zebra-dau.\n".encode("utf-8") + b"\xe1\xbb")
    report = store.sync_tree(root)
    assert report["skipped"] == ["Kiến thức/a/hong.md"]
    row = store.get_file(rel_path="Kiến thức/a/hong.md")
    assert row["chunk_count"] == 0 and store.list_chunks(row["id"]) == []
    assert row["embedding_status"] == "failed"


def test_file_tot_thanh_nhi_phan_thi_chunk_cu_bi_don_va_sua_lai_thi_index_lai(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/doi.md", KNOW_DOC)
    doc = store.register_file(root, "Kiến thức/a/doi.md")
    assert doc["skipped"] is False and doc["chunk_count"] == 2
    store.mark_embedded(doc["id"])
    # File đã index tốt bị ghi đè bằng nội dung nhị phân: chunk cũ phải bị
    # dọn (không để nội dung cũ/rác ở lại trong RAG).
    _write_bytes(root, "Kiến thức/a/doi.md", BINARY_MD)
    saved = store.sync_file(root, "Kiến thức/a/doi.md")
    assert saved["skipped"] is True and saved["chunk_count"] == 0
    assert saved["embedding_status"] == "failed" and store.list_chunks(doc["id"]) == []
    assert store.embeddable_files() == []
    # Sửa lại thành UTF-8 hợp lệ: index lại bình thường (đã duyệt → stale).
    _write(root, "Kiến thức/a/doi.md", KNOW_DOC)
    saved = store.sync_file(root, "Kiến thức/a/doi.md")
    assert saved["skipped"] is False and saved["chunk_count"] == 2
    assert saved["embedding_status"] == "stale"
    assert len(store.list_chunks(doc["id"])) == 2


def test_bai_hoc_nhi_phan_dang_ky_bi_bo_qua_khong_loi(tmp_path):
    store, root, _ = _store(tmp_path)
    _write_bytes(root, "Bài học/praxon/nhi-phan.md", BINARY_MD)
    saved = store.register_file(root, "Bài học/praxon/nhi-phan.md")
    assert saved["skipped"] is True and saved["chunk_count"] == 0
    assert saved["approval_status"] == "pending" and saved["embedding_status"] == "failed"
    assert store.list_chunks(saved["id"]) == []


def test_chunk_rac_tu_ban_cu_bi_don_khi_sync_lai(tmp_path):
    # Hàng đã index trước bản sửa (errors="replace"): hash khớp file nhị phân
    # nhưng còn chunk rác — sync phải dọn rác, không giữ lại vì hash không đổi.
    from sqlalchemy import insert as sa_insert, update as sa_update

    store, root, _ = _store(tmp_path)
    _write_bytes(root, "Kiến thức/a/cu.md", BINARY_MD)
    saved = store.register_file(root, "Kiến thức/a/cu.md")
    with store.engine.begin() as conn:
        conn.execute(sa_insert(ks.knowledge_chunks).values(
            file_id=saved["id"], idx=0, heading="", heading_level=0,
            text="rác \ufffd", embedding_status="embedded",
            updated_at=saved["updated_at"]))
        conn.execute(sa_update(ks.knowledge_files)
                     .where(ks.knowledge_files.c.id == saved["id"])
                     .values(chunk_count=1, embedding_status="embedded"))
    report = store.sync_tree(root)
    assert report["skipped"] == ["Kiến thức/a/cu.md"]
    row = store.get_file(saved["id"])
    assert row["chunk_count"] == 0 and store.list_chunks(saved["id"]) == []
    assert row["embedding_status"] == "failed"


def test_file_rong_va_toan_trang_sync_khong_loi_khong_bi_tinh_skipped(tmp_path):
    # File 0 chunk hợp lệ (rỗng/toàn khoảng trắng): sync không được sập
    # (executemany rỗng từng nổ IntegrityError) và không tính là skipped —
    # skipped chỉ dành cho file không giải mã được.
    store, root, _ = _store(tmp_path)
    _write_bytes(root, "Kiến thức/a/rong.md", b"")
    _write(root, "Kiến thức/a/trang.md", "   \n\n  \n")
    report = store.sync_tree(root)
    assert report["skipped"] == []
    assert report["added"] == ["Kiến thức/a/rong.md", "Kiến thức/a/trang.md"]
    for rel in ("Kiến thức/a/rong.md", "Kiến thức/a/trang.md"):
        row = store.get_file(rel_path=rel)
        assert row["chunk_count"] == 0 and store.list_chunks(row["id"]) == []
        assert row["embedding_status"] == "not_embedded"
