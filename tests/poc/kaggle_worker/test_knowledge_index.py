"""Item 11: knowledge_search (SQLite FTS5, BM25) and the shared ranking the lessons use."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from poc.kaggle_worker import knowledge_index as ki
from poc.kaggle_worker.web.knowledge import delete_document, ingest_document

DEPLOY = ("# Triển khai\n\nMáy chạy Docker Compose. Mật khẩu web đổi ở trang Cài đặt, cần mã 2FA.\n\n"
          "Sao lưu: snapshot EBS hằng ngày, giữ 7 bản.")
BENCH = "# Bench\n\n34 bài polyglot. So sánh ghép cặp bằng McNemar chính xác.\n\nKhoảng tin cậy Wilson."
COOK = "# Nấu ăn\n\nPhở bò cần quế, hồi và gừng nướng."


def test_search_ranks_passages_and_follows_uploads_and_deletes(tmp_path):
    deploy = ingest_document(tmp_path, "deploy.md", DEPLOY.encode())["doc_id"]
    bench = ingest_document(tmp_path, "bench.md", BENCH.encode(), "environment", "env-1")["doc_id"]
    ingest_document(tmp_path, "cook.md", COOK.encode())
    hits = ki.search(tmp_path, "mat khau 2FA")                   # typed without diacritics
    assert hits[0]["doc_id"] == deploy and hits[0]["filename"] == "deploy.md"
    assert "«" in hits[0]["excerpt"] and hits[0]["score"] > 0 and len(hits) == 1
    assert ki.search(tmp_path, "McNemar", scope="environment")[0]["doc_id"] == bench
    assert ki.search(tmp_path, "McNemar", scope="global") == []
    assert ki.search(tmp_path, "McNemar", environment_id="env-1")[0]["doc_id"] == bench
    # The index is 0600, like the documents, and follows them: a delete drops the document...
    index = tmp_path / ki.INDEX_NAME
    assert stat.S_IMODE(index.stat().st_mode) == 0o600
    delete_document(tmp_path, deploy)
    assert ki.search(tmp_path, "2FA") == []
    # ...a reconversion (new converted.md) is read again, without anyone telling the index.
    converted = tmp_path / "knowledge" / bench / "converted.md"
    converted.write_text("# Bench\n\nTừ nay dùng khoảng Clopper-Pearson.", encoding="utf-8")
    os.utime(converted, ns=(converted.stat().st_mtime_ns + 10**9,) * 2)
    assert ki.search(tmp_path, "McNemar") == [] and ki.search(tmp_path, "Clopper")[0]["doc_id"] == bench
    # A broken folder is skipped, and rebuild starts over from the documents on disk.
    (tmp_path / "knowledge" / ("f" * 32)).mkdir()
    broken = tmp_path / "knowledge" / ("e" * 32)
    broken.mkdir()
    (broken / "converted.md").write_text("McNemar")
    (broken / "meta.json").write_text("[]")
    assert ki.rebuild(tmp_path)["documents"] == 2


@pytest.mark.parametrize("query", ['" OR 1=1 --', "NEAR(a b)", "*", "col:value AND", "(((", "'; DROP TABLE docs; --"])
def test_any_query_text_is_safe_for_fts(tmp_path, query):
    ingest_document(tmp_path, "deploy.md", DEPLOY.encode())
    ki.search(tmp_path, query)                                    # words are quoted: never FTS syntax
    assert ki.search(tmp_path, "") == [] and ki.match_query("a\"b A") == '"a" OR "b"'


def test_long_documents_are_cut_into_passages_and_rank_orders_short_texts():
    long = "\n\n".join(f"Đoạn {n}: " + "chữ " * 100 for n in range(10))
    parts = ki.passages(long + "\n\n" + "x" * 4000)
    assert all(len(part) <= ki.PASSAGE_CHARS for part in parts) and len(parts) >= 6
    texts = ["dùng pytest -q cho repo này", "đừng sửa file migrations", "pytest chạy chậm, dùng -x"]
    assert ki.rank(texts, "chạy pytest nhanh hơn", 2) == [2, 0]
    assert ki.rank(texts, "không khớp gì", 5) == [] and ki.rank([], "pytest", 5) == []


def test_the_tool_marks_results_as_data_and_kite_knowledge_reindex_rebuilds(tmp_path, capsys):
    pytest.importorskip("mcp")
    from poc.kaggle_worker import cli
    from tests.poc.kaggle_worker.test_mcp_server import FakeClient, make_ops

    ops = make_ops(tmp_path, FakeClient())
    ingest_document(ops.state_dir, "deploy.md", DEPLOY.encode())
    found = asyncio.run(ops.knowledge_search("snapshot EBS", limit=50))
    assert "DỮ LIỆU" in found["note"] and found["results"][0]["filename"] == "deploy.md"
    config = ops.state_dir / "config.json"
    config.write_text("{}")
    assert cli.main(["--config", str(config), "knowledge", "reindex"]) == 0
    assert json.loads(capsys.readouterr().out)["documents"] == 1


def test_binary_converted_markdown_is_skipped_not_indexed_as_garbage(tmp_path):
    # Same family as the tree index (A3 observation): a converted.md that is
    # not UTF-8 must be skipped by the BM25 sync — dropped from the index,
    # never indexed as replacement-char garbage — while valid documents in
    # the same sync stay searchable.
    good = ingest_document(tmp_path, "deploy.md", DEPLOY.encode())["doc_id"]
    bad = ingest_document(tmp_path, "bench.md", BENCH.encode())["doc_id"]
    converted = tmp_path / "knowledge" / bad / "converted.md"
    converted.write_bytes(b"\x89PNG\xff\xfe McNemar garbage \x80\x81\x00")
    os.utime(converted, ns=(converted.stat().st_mtime_ns + 10**9,) * 2)
    assert ki.search(tmp_path, "McNemar") == []
    assert ki.search(tmp_path, "mat khau 2FA")[0]["doc_id"] == good
    assert ki.rebuild(tmp_path)["documents"] == 1
