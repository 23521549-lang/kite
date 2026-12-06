"""Lane P8 — PERFORMANCE: tìm kiếm kho kiến thức không được N+1 query.

Hồi quy cho lần đo P8 ngày 30/11/2026: với 258 file / 272 chunk, một lần
``search_chunks`` chạy 1 ``list_files`` + 258 ``list_chunks`` (mỗi file một
SELECT + một connection mới) — DB load ~179 ms, chiếm ~nửa thời gian search
(~360 ms trực tiếp, p95 710 ms qua API, vượt ngưỡng 500 ms).

Test này đếm câu SQL thật chạy trong một lần ``search_chunks`` và bắt số câu
không tăng theo số file: tối đa 5 câu cho 12 file (1 câu lấy file + 1 câu lấy
hết chunk, cộng dự phòng). Trước khi sửa: 13 câu → ĐỎ. Sau khi sửa: 2 câu.
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import event

from poc.kaggle_worker.web import knowledge_api as kapi
from poc.kaggle_worker.web import knowledge_store as ks
from poc.kaggle_worker.web.db import connect, sqlite_url

N_FILES = 12


def _seed(store: ks.KnowledgeStore, root: Path) -> None:
    for i in range(N_FILES):
        rel = f"Kiến thức/chu-de-{i:02d}/ghi-chu.md"
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# Ghi chú {i}\n\nĐoạn mở đầu {i} về vận hành máy chủ.\n\n"
            f"## Mật khẩu\n\nĐổi mật khẩu định kỳ, không hard-code mật khẩu {i}.\n",
            encoding="utf-8")
        store.register_file(root, rel)


def test_search_khong_n_plus_1_query(tmp_path):
    """Một lần search chỉ chạy số câu SQL cố định, không tăng theo số file."""
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    store = ks.KnowledgeStore(engine)
    assert store.migrate() == ks.KNOWLEDGE_SCHEMA_VERSION
    state_dir = tmp_path / "state"
    root = state_dir / "kite"
    _seed(store, root)
    assert len(store.list_files(embeddable_only=True)) == N_FILES

    count = {"n": 0}

    def _count(conn, cursor, statement, parameters, context, executemany):
        count["n"] += 1

    event.listen(engine, "before_cursor_execute", _count)
    try:
        results = kapi.search_chunks(state_dir, store, "mat khau", 10)
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    assert results, "tìm không dấu 'mat khau' phải ra kết quả 'mật khẩu'"
    assert all("mật khẩu" in (c.get("heading") or "") or "mật khẩu" in c.get("text", "")
               for c in results)
    assert count["n"] <= 5, (
        f"search chạy {count['n']} câu SQL cho {N_FILES} file "
        f"(kỳ vọng ≤ 5: 1 lấy file + 1 lấy hết chunk); N+1 chưa sửa")


def test_search_tra_ve_cung_ket_qua_sau_khi_gom_chunk(tmp_path):
    """Gom chunk một query không đổi kết quả: có dấu/không dấu ra như nhau."""
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    store = ks.KnowledgeStore(engine)
    store.migrate()
    state_dir = tmp_path / "state"
    root = state_dir / "kite"
    _seed(store, root)
    accented = kapi.search_chunks(state_dir, store, "mật khẩu", 20)
    plain = kapi.search_chunks(state_dir, store, "mat khau", 20)
    assert [c["file"] for c in accented] == [c["file"] for c in plain]
    assert len(accented) == N_FILES  # mỗi file có đúng 1 chunk chứa "mật khẩu"
