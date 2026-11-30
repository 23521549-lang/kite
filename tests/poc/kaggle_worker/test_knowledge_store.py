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


# ------------------------------------------------------------------ migrate / rollback
def test_migrate_idempotent_rollback_chi_go_bang_knowledge_khong_dung_db_web(tmp_path):
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    web = Store(engine)
    assert web.migrate() == SCHEMA_VERSION
    uid = web.create_user("han", "hash", "sealed")
    assert web.user(uid).username == "han"
    store = ks.KnowledgeStore(engine)
    assert store.migrate() == 1 and store.migrate() == 1 and store.schema_version() == 1
    # Rollback chỉ gỡ 3 bảng knowledge_*: bảng users của web vẫn nguyên.
    store.rollback()
    assert store.schema_version() == 0
    assert web.user(uid).username == "han" and web.migrate() == SCHEMA_VERSION
    assert store.migrate() == 1  # áp lại được từ đầu


def test_migrate_khong_mat_du_lieu_da_co(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/deploy/cai-dat.md", KNOW_DOC)
    saved = store.register_file(root, "Kiến thức/deploy/cai-dat.md")
    assert store.migrate() == 1  # chạy lại: hàng cũ còn nguyên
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
    # Duyệt lại thì sống lại (updated_at mới).
    assert store.approve(lesson["id"])["approval_status"] == "approved"
    assert store.expire_stale_lessons() == []


# ------------------------------------------------------------------ dedup / merge
def test_bai_trung_duoc_phat_hien_va_gop_giu_tombstone(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Bài học/praxon/a.md", LESSON_A)
    _write(root, "Bài học/praxon/b.md", LESSON_B)
    _write(root, "Bài học/praxon/khac.md", "# Chuyện khác\n\nNội dung hoàn toàn khác.\n")
    for rel in ("Bài học/praxon/a.md", "Bài học/praxon/b.md", "Bài học/praxon/khac.md"):
        store.register_file(root, rel)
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


def test_delete_file_xoa_ca_dia_lan_db(tmp_path):
    store, root, _ = _store(tmp_path)
    _write(root, "Kiến thức/a/mot.md", KNOW_DOC)
    doc = store.register_file(root, "Kiến thức/a/mot.md")
    assert store.delete_file(root, doc["id"]) is True
    assert not (root / "Kiến thức/a/mot.md").exists()
    assert store.get_file(doc["id"]) is None and store.list_chunks(doc["id"]) == []
    assert store.delete_file(root, 9999) is False
