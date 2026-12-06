"""compare_digest với giá trị non-ASCII/surrogate: từ chối sạch, không ném lỗi.

Cùng lớp B6 (A9 sửa ở auth/TOTP): ``hmac.compare_digest(str, str)`` ném
``TypeError`` khi một phía chứa ký tự non-ASCII, và ``str.encode("utf-8")``
ném ``UnicodeEncodeError`` với surrogate đơn lẻ (JSON ``"\\ud800"``). Giá trị
từ client/registry/file trạng thái mang các ký tự đó phải cho kết quả
"không khớp" (401/403/400/false), không bao giờ là 500.

Đường route thật của hai điểm chính nằm ở test_browser.py (query ``k`` của
WebSocket) và test_web_monitor_alerts.py (header CSRF của auth dự phòng);
file này phủ các điểm compare_digest còn lại trong poc/.
"""

from __future__ import annotations

import base64
import json
import time

import pytest

from poc.kaggle_worker import connect
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth
from poc.kaggle_worker.web import workers, workers_store
from poc.kaggle_worker.web.connect_store import ConnectStore

NONASCII = "é☃"
SURROGATE = "\ud800"


# ------------------------------------------------------------------ connect.py
def test_code_hash_stale_non_ascii_stored_hash():
    tool = {"kind": "local", "config": {"path": "/nonexistent-kite-test"},
            "last_scan": {"code_hash": NONASCII * 8}}
    assert connect.code_hash_stale(tool) is True
    tool["last_scan"] = {"code_hash": SURROGATE * 8}
    assert connect.code_hash_stale(tool) is True


def test_code_hash_stale_package_surrogate_lock_integrity():
    # compute_code_hash băm "lock:<integrity>" — integrity surrogate từ lock
    # JSON không được ném UnicodeEncodeError trên đường tính hash đem so
    # (scan_is_stale nhận current_code_hash từ tool_code_hash).
    tool = {"kind": "package",
            "config": {"package": "demo", "version": "1.0.0", "ecosystem": "pypi"},
            "lock": {"integrity_sha256": SURROGATE * 4},
            "last_scan": {"code_hash": "ab" * 32}}
    digest = connect.tool_code_hash(tool)
    assert len(digest) == 64 and digest != "ab" * 32
    # Package không qua code_hash_stale (guard chỉ nhận local/source/skill):
    # giữ nguyên ngữ nghĩa cũ.
    assert connect.code_hash_stale(tool) is False


def test_verify_lock_integrity_non_ascii_is_false_not_raised():
    assert connect.verify_lock_integrity({"integrity_sha512": NONASCII}, "ab" * 64) is False
    assert connect.verify_lock_integrity({"integrity_sha512": "ab" * 64}, SURROGATE) is False
    hexd = connect.sha512_hex(b"kite")
    b64 = base64.b64encode(bytes.fromhex(hexd)).decode()
    assert connect.verify_lock_integrity({"integrity_sha512": hexd}, f"sha512-{b64}") is True


def test_verify_tarball_bytes_non_ascii_expected():
    assert connect.verify_tarball_bytes(b"kite", NONASCII) is False
    assert connect.verify_tarball_bytes(b"kite", SURROGATE) is False
    assert connect.verify_tarball_bytes(b"kite", connect.sha512_hex(b"kite")) is True


def test_download_package_file_non_ascii_expected_hash():
    with pytest.raises(connect.PackageHashMismatchError):
        connect.download_package_file("https://example.test/pkg.tgz",
                                      expected_sha256=NONASCII * 4,
                                      http_get=lambda url: b"data")
    with pytest.raises(connect.PackageHashMismatchError):
        connect.download_package_file("https://example.test/pkg.tgz",
                                      expected_sha512=SURROGATE,
                                      http_get=lambda url: b"data")


def test_verify_tool_lock_pypi_non_ascii_stored_integrity():
    tool = {"kind": "package",
            "config": {"ecosystem": "pypi", "package": "demo", "version": "1.0.0"},
            "lock": {"integrity_sha256": NONASCII * 4}}

    def registry_get(url):
        return {"urls": [{"packagetype": "bdist_wheel",
                          "url": "https://files.pythonhosted.org/demo-1.0.0-py3-none-any.whl",
                          "digests": {"sha256": "ab" * 32}}]}

    ok, message = connect.verify_tool_lock(tool, registry_get=registry_get)
    assert ok is False and "KHÔNG khớp" in message


# ------------------------------------------------------------------ gateway.py
def test_gateway_authenticate_non_ascii_launch_digest():
    token = "token-a-" + "x" * 24
    gateway = ModelGateway([WorkerAuth("kaggle-han", token, ("qwen3.6",))])
    # Digest đọc từ file token bị sửa tay chứa non-ASCII: authenticate phải
    # trả None, không ném TypeError cho mọi request sau đó.
    gateway.set_launch_token("kaggle-han", NONASCII * 8, time.time() + 3600)
    assert gateway.authenticate("Bearer whatever") is None
    assert gateway.authenticate(f"Bearer {NONASCII}") is None
    assert gateway.authenticate(f"Bearer {token}") == "kaggle-han"


# ------------------------------------------------------- workers / workers_store
def test_pending_kaggle_token_surrogate_is_refused_not_raised(tmp_path):
    # worker_token đến từ JSON body: "\ud800" là str surrogate hợp lệ phía
    # Python — phải là "token chưa được cấp" (400), không phải 500.
    assert workers.has_pending_kaggle_token(tmp_path, SURROGATE) is False
    assert workers.consume_pending_kaggle_token(tmp_path, SURROGATE) is False
    token = workers.mint_kaggle_token(tmp_path)
    assert workers.has_pending_kaggle_token(tmp_path, token) is True
    assert workers.has_pending_kaggle_token(tmp_path, NONASCII) is False
    assert workers.consume_pending_kaggle_token(tmp_path, token) is True
    assert workers.has_pending_kaggle_token(tmp_path, token) is False


def test_pending_kaggle_token_non_ascii_stored_digest(tmp_path):
    token = workers.mint_kaggle_token(tmp_path)
    path = workers._pending_tokens_path(tmp_path)
    entries = json.loads(path.read_text(encoding="utf-8"))
    entries[0]["digest"] = NONASCII * 8
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    assert workers.has_pending_kaggle_token(tmp_path, token) is False
    assert workers.consume_pending_kaggle_token(tmp_path, token) is False


def test_verify_worker_token_surrogate_and_non_ascii_digest():
    digest = workers_store.token_digest("tok-abc")
    assert workers_store.verify_worker_token("tok-abc", digest) is True
    assert workers_store.verify_worker_token(SURROGATE, digest) is False
    assert workers_store.verify_worker_token("tok-abc", NONASCII * 8) is False
    assert workers_store.token_digest(SURROGATE)  # không ném UnicodeEncodeError


# ------------------------------------------------------------------ connect_store
def test_scan_is_stale_non_ascii_stored_hash(tmp_path, monkeypatch):
    store = ConnectStore(tmp_path)
    monkeypatch.setattr(store, "latest_scan",
                        lambda kind, item_id: {"code_hash": NONASCII * 8})
    assert store.scan_is_stale("tool", "x", "ab" * 32) is True
    monkeypatch.setattr(store, "latest_scan",
                        lambda kind, item_id: {"code_hash": "ab" * 32})
    assert store.scan_is_stale("tool", "x", "ab" * 32) is False
