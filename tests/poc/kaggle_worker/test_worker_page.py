"""Trang Worker: tạo/sửa/xóa worker, thử kết nối, preset hãng — qua API thật và qua hàm web.

Phạm vi: chỉ trang Worker. Mọi test chạy trên config tạm trong tmp_path (không chạm config
thật, không key thật — mọi "key" ở đây là chuỗi giả như "sk-fake"). Chạy lại được từ đầu:
mỗi test tự dựng site/config của mình, không phụ thuộc state của test khác.

Đã có ở nơi khác nên KHÔNG lặp lại ở đây: danh sách worker gộp config/gateway/spend,
thử kết nối probe 1 token thành công (test_web.py), hình thức từng preset và endpoint
/api/provider-presets (test_provider_presets.py).

LƯU Ý VỀ BASE: file này viết theo base b488932 nhưng worktree đã bị một lane khác sửa
trong lúc test đang chạy (workers.py thêm loại "muse" + sidecar CLIProxyAPI, Workers.tsx /
WorkerForm.tsx viết lại, thêm workers_api.py / muse_sidecar.py — xem git status). Các test
dưới đây theo code HIỆN CÓ trong worktree lúc chạy, không theo base cũ: TYPES có 5 loại,
giao diện đã có nút Xóa trong menu ⋯.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.config import ConfigError  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web import workers as wk  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.presets import PROVIDER_PRESETS  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
EXPECTED_BRANDS = ["openai", "deepseek", "xai", "groq", "openrouter", "together", "mistral", "gemini",
                   "anthropic", "meta"]


@pytest.fixture
def site(tmp_path):
    """Trang web thật trên config tạm: 1 worker Kaggle (kaggle-han) + 1 tài khoản han."""
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=FakeGateway(),
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "clock": clock,
            "path": tmp_path, "config": config_path}


def signed_in(site):
    response = site["client"].post("/api/auth/login", json={
        "username": "han", "password": PASSWORD,
        "code": sec.totp_code(SECRET, int(site["clock"]["now"] // 30))})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def read_raw(site):
    return json.loads(site["config"].read_text())


def providers(site):
    return read_raw(site)["providers"]


def backups(site):
    return sorted(site["path"].glob("config.json.bak-*"))


def snapshot(site):
    return site["config"].read_bytes(), {p.name for p in (site["path"] / "secrets").iterdir()}, backups(site)


def assert_unchanged(site, before):
    assert site["config"].read_bytes() == before[0]
    assert {p.name for p in (site["path"] / "secrets").iterdir()} == before[1]
    assert backups(site) == before[2]


# ---------------------------------------------------------------- ID: slugify + bất biến
@pytest.mark.parametrize("bad_id", ["Bad Id", "UPPER", "1abc", "a", "a" * 64, "a_b", "a b", "", "-abc"])
def test_worker_id_must_be_a_lowercase_slug(site, bad_id):
    headers, before = signed_in(site), snapshot(site)
    response = site["client"].post("/api/workers", headers=headers, json={
        "type": "openai", "id": bad_id, "base_url": "https://api.example/v1", "models": ["gpt"], "api_key": "sk-never-written"})
    assert response.status_code == 400, (bad_id, response.text)
    assert_unchanged(site, before)      # ghi lỗi không được chạm config, key hay backup


def test_a_good_slug_is_accepted(site):
    headers = signed_in(site)
    response = site["client"].post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq-2", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"})
    assert response.status_code == 200 and response.json()["added"] == "groq-2"


def test_duplicate_worker_id_is_rejected(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"}).status_code == 200
    before = snapshot(site)
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["other"], "api_key": "sk-other"}).status_code == 400
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "kaggle-han", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-other"}).status_code == 400
    assert_unchanged(site, before)


def test_worker_id_is_immutable(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"}).status_code == 200
    before = snapshot(site)
    for field in ("id", "worker_id", "type", "adapter", "owner"):
        assert client.patch("/api/workers/groq", headers=headers, json={field: "doi-ten"}).status_code == 400, field
    assert_unchanged(site, before)
    assert [p["id"] for p in providers(site)] == ["kaggle-han", "groq"]


def test_backend_id_pattern_matches_the_form_slug_pattern():
    """Form (WorkerForm.tsx) tự slugify tên hiển thị thành ID; back end (workers.py) chỉ nhận đúng
    mẫu đó. Hai mẫu lệch nhau là form tạo được ID mà API từ chối (hoặc ngược lại)."""
    form = (ROOT / "web" / "src" / "pages" / "WorkerForm.tsx").read_text(encoding="utf-8")
    match = re.search(r"const SLUG_RE = (/[^/]+/)", form)
    assert match, "không tìm thấy SLUG_RE trong WorkerForm.tsx"
    assert match.group(1) == r"/^[a-z][a-z0-9-]{1,62}$/"
    assert wk._ID.pattern == r"^[a-z][a-z0-9-]{1,62}$"


# ---------------------------------------------------------------- label: sửa được, xóa được
def test_add_stores_the_display_label_and_the_list_shows_it(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "label": "Groq nhanh", "models": ["llama"], "api_key": "sk-fake"})
    assert added.status_code == 200
    assert providers(site)[-1]["label"] == "Groq nhanh"
    row = next(r for r in client.get("/api/workers").json()["workers"] if r["id"] == "groq")
    assert row["label"] == "Groq nhanh"


def test_add_without_a_label_stores_no_label_and_the_row_falls_back_to_the_id(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"}).status_code == 200
    assert "label" not in providers(site)[-1]
    row = next(r for r in client.get("/api/workers").json()["workers"] if r["id"] == "groq")
    assert row["label"] is None                     # giao diện tự hiện id thay cho label trống


def test_label_can_be_edited_and_cleared(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "label": "Tên cũ", "models": ["llama"],
        "api_key": "sk-fake"}).status_code == 200
    edited = client.patch("/api/workers/groq", headers=headers, json={"label": "  Tên mới  "})
    assert edited.status_code == 200 and edited.json()["restart_needed"] is True
    assert providers(site)[-1]["label"] == "Tên mới"                    # khoảng trắng hai đầu bị cắt
    cleared = client.patch("/api/workers/groq", headers=headers, json={"label": ""})
    assert cleared.status_code == 200 and "label" not in providers(site)[-1]
    assert client.patch("/api/workers/groq", headers=headers, json={"label": 5}).status_code == 400


# ---------------------------------------------------------------- hạn mức: 1 mức theo loại worker
def test_relay_caps_are_daily_and_monthly_only(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake",
        "daily_cap": 1, "monthly_cap": 10}).status_code == 200
    assert providers(site)[-1]["relay"]["caps"] == {"daily_usd": 1, "monthly_usd": 10}
    assert client.patch("/api/workers/groq", headers=headers, json={"daily_cap": None}).status_code == 200
    assert providers(site)[-1]["relay"]["caps"] == {"monthly_usd": 10}


def test_runpod_charges_per_hour_not_per_token(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={
        "type": "runpod", "id": "rp-1", "pod_id": "abc123", "models": ["llama"],
        "runpod_api_key": "rp-fake", "api_key": "sk-pod-fake", "price_hour": 1.5,
        "price_in": 9, "price_out": 9, "daily_cap": 2})
    assert added.status_code == 200, added.text
    relay = providers(site)[-1]["relay"]
    assert relay["pod"]["price_hour"] == 1.5 and relay["caps"] == {"daily_usd": 2}
    assert "price" not in relay                                  # giá theo token bị bỏ, không lưu
    assert client.patch("/api/workers/rp-1", headers=headers, json={"price_in": 1}).status_code == 400
    assert client.patch("/api/workers/rp-1", headers=headers, json={"price_out": 1}).status_code == 400
    assert client.patch("/api/workers/rp-1", headers=headers, json={"price_hour": 2.5}).status_code == 200
    assert providers(site)[-1]["relay"]["pod"]["price_hour"] == 2.5
    assert client.patch("/api/workers/rp-1", headers=headers, json={"price_hour": None}).status_code == 200
    assert "price_hour" not in providers(site)[-1]["relay"]["pod"]


def test_kaggle_has_no_spend_caps(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "kaggle-an", "owner": "an", "daily_cap": 5, "monthly_cap": 5})
    assert added.status_code == 200, added.text
    provider = providers(site)[-1]
    # Kiểm tra theo khóa dict, không theo chuỗi JSON: đường dẫn file secret chứa tmp_path mà tên
    # test có chữ "caps" nên "caps" in json.dumps(...) luôn đúng một cách giả tạo.
    assert "relay" not in provider and "caps" not in provider
    assert client.patch("/api/workers/kaggle-han", headers=headers, json={"daily_cap": 5}).status_code == 400
    assert client.patch("/api/workers/kaggle-han", headers=headers, json={"price_in": 1}).status_code == 400


def test_a_paid_worker_without_caps_gets_a_warning(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake",
        "price_in": 0.25, "price_out": 2})
    assert added.status_code == 200
    assert "hạn mức" in added.json().get("warning", "")


# ---------------------------------------------------------------- secret: file riêng 0600, thư mục 0700
def test_every_secret_file_is_0600_and_sealed(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake-1"}).status_code == 200
    assert client.post("/api/workers", headers=headers, json={
        "type": "runpod", "id": "rp-1", "pod_id": "abc123", "models": ["llama"],
        "runpod_api_key": "rp-fake", "api_key": "sk-pod-fake", "price_hour": 1.5}).status_code == 200
    assert client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "kaggle-an", "owner": "an", "kernel": "an/kite-worker",
        "kaggle_api_token": "KGAT_fake", "via": "browser"}).status_code == 200
    secrets = site["path"] / "secrets"
    assert secrets.stat().st_mode & 0o777 == 0o700
    for name in ("api_key_groq", "runpod_api_key_rp-1", "api_key_rp-1",
                 "kaggle_api_token_kaggle-an", "worker_token_kaggle-an"):
        path = secrets / name
        assert path.stat().st_mode & 0o777 == 0o600, name
        assert path.read_text().startswith(wk.SEALED_PREFIX), name     # niêm phong, không plaintext
    assert wk.read_secret(secrets / "api_key_groq", site["ctx"].sealer) == "sk-fake-1"
    assert wk.read_secret(secrets / "runpod_api_key_rp-1", site["ctx"].sealer) == "rp-fake"
    assert wk.read_secret(secrets / "kaggle_api_token_kaggle-an", site["ctx"].sealer) == "KGAT_fake"


# ---------------------------------------------------------------- backup + validate trước khi ghi
def test_each_write_keeps_a_backup_of_the_previous_config(site):
    headers, client = signed_in(site), site["client"]
    before_add = site["config"].read_bytes()
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"})
    assert added.status_code == 200
    assert len(backups(site)) == 1 and Path(added.json()["backup"]).read_bytes() == before_add
    assert re.fullmatch(r"config\.json\.bak-\d{8}-\d{6}-\d{6}", Path(added.json()["backup"]).name)
    before_patch = site["config"].read_bytes()
    patched = client.patch("/api/workers/groq", headers=headers, json={"daily_cap": 3})
    assert Path(patched.json()["backup"]).read_bytes() == before_patch
    before_delete = site["config"].read_bytes()
    removed = client.delete("/api/workers/groq", headers=headers)
    assert removed.status_code == 200
    assert Path(removed.json()["backup"]).read_bytes() == before_delete
    # Backup names carry microseconds now, so 3 writes in the same second keep 3 files.
    assert len(backups(site)) == 3


def test_two_saves_in_the_same_second_keep_two_backups(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    raw = json.loads(path.read_text())
    first = wk._save(path, raw)
    second = wk._save(path, json.loads(path.read_text()))
    assert first != second and first.is_file() and second.is_file()
    assert len(list(tmp_path.glob("config.json.bak-*"))) == 2


# ---------------------------------------------------------------- Kaggle token, minted before the worker exists
def _kaggle_body(worker_id, token=None):
    body = {"type": "kaggle", "id": worker_id, "kernel": "an/kite-worker",
            "kaggle_api_token": "KGAT_fake", "via": "browser"}
    if token is not None:
        body["worker_token"] = token
    return body


def test_kaggle_token_minted_before_create_is_used_and_redeemed_once(site):
    token = wk.mint_kaggle_token(site["path"])
    assert len(token) >= 32
    pending_path = site["path"] / "kaggle_pending_tokens.json"
    assert pending_path.stat().st_mode & 0o777 == 0o600
    assert token not in pending_path.read_text()  # digest-only, never the token itself
    report = wk.add_worker(site["config"], _kaggle_body("kaggle-an", token))
    assert report["worker_token"] == token
    assert wk.read_secret(site["path"] / "secrets" / "worker_token_kaggle-an") == token
    assert not wk.has_pending_kaggle_token(site["path"], token)  # redeemed: one use only
    with pytest.raises(ConfigError, match="chưa được cấp"):
        wk.add_worker(site["config"], _kaggle_body("kaggle-khac", token))


def test_kaggle_create_without_a_minted_token_still_mints_its_own(site):
    report = wk.add_worker(site["config"], _kaggle_body("kaggle-an"))
    assert len(report["worker_token"]) >= 32


def test_kaggle_create_with_an_unminted_token_is_refused_and_changes_nothing(site):
    before = snapshot(site)
    with pytest.raises(ConfigError, match="chưa được cấp"):
        wk.add_worker(site["config"], _kaggle_body("kaggle-an", "token-chua-tung-cap"))
    assert_unchanged(site, before)


@pytest.mark.parametrize("body", [
    {"type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": [], "api_key": "sk-fake"},          # không model
    {"type": "runpod", "id": "rp-1", "pod_id": "x", "models": ["llama"]},           # thiếu RunPod key
    {"type": "runpod", "id": "rp-1", "pod_id": "x", "models": ["llama"],
     "runpod_api_key": "rp-fake"},                                                 # thiếu key của pod server
    {"type": "kaggle", "id": "kaggle-an", "kernel": "an/kite-worker"},              # kernel mà không có token
])
def test_a_rejected_add_changes_nothing(site, body):
    headers, before = signed_in(site), snapshot(site)
    assert site["client"].post("/api/workers", headers=headers, json=body).status_code == 400
    assert_unchanged(site, before)


def test_a_rejected_patch_changes_nothing(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"}).status_code == 200
    before = snapshot(site)
    assert client.patch("/api/workers/groq", headers=headers, json={"owner": "x"}).status_code == 400
    assert client.patch("/api/workers/groq", headers=headers, json={"models": []}).status_code == 400
    assert client.patch("/api/workers/nobody", headers=headers, json={"daily_cap": 1}).status_code == 404  # lane E9: worker khong ton tai la 404, nhu start/stop/browser (worker_kind)
    assert_unchanged(site, before)


# ---------------------------------------------------------------- restart_needed + xóa
def test_add_patch_and_remove_all_need_a_gateway_restart(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"})
    assert added.json()["restart_needed"] is True
    patched = client.patch("/api/workers/groq", headers=headers, json={"daily_cap": 3})
    assert patched.json()["restart_needed"] is True
    removed = client.delete("/api/workers/groq", headers=headers)
    assert removed.json()["restart_needed"] is True


def test_delete_removes_the_worker_and_only_its_own_key_files(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "runpod", "id": "rp-1", "pod_id": "abc123", "models": ["llama"],
        "runpod_api_key": "rp-fake", "api_key": "sk-pod-fake", "price_hour": 1.5}).status_code == 200
    removed = client.delete("/api/workers/rp-1", headers=headers)
    assert removed.status_code == 200 and removed.json()["removed"] == "rp-1"
    assert removed.json()["secret_files_removed"] == ["runpod_api_key_rp-1", "api_key_rp-1"]
    assert [p["id"] for p in providers(site)] == ["kaggle-han"]
    assert not (site["path"] / "secrets" / "api_key_rp-1").exists()
    assert not (site["path"] / "secrets" / "runpod_api_key_rp-1").exists()
    assert client.get("/api/workers").json()["workers"][0]["id"] == "kaggle-han"
    assert client.delete("/api/workers/rp-1", headers=headers).status_code == 404   # lane E9: xoa lan nua: khong co -> 404


def test_delete_keeps_a_key_file_shared_with_another_worker(tmp_path):
    """Hai worker trỏ cùng một file key (sửa tay): xóa worker nào cũng không được xóa file chung."""
    from poc.kaggle_worker.config import validate_config

    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    wk.add_worker(config_path, {"type": "openai", "id": "groq", "base_url": "https://api.example/v1", "models": ["llama"], "api_key": "sk-fake"})
    wk.add_worker(config_path, {"type": "openai", "id": "custom", "base_url": "https://llm.example.com/v1",
                                "models": ["m"], "api_key": "sk-other"})
    raw = json.loads(config_path.read_text())
    shared_ref = next(p for p in raw["providers"] if p["id"] == "groq")["secrets"]["api_key"]
    for provider in raw["providers"]:
        if provider["id"] == "custom":
            provider["secrets"]["api_key"] = shared_ref
    config_path.write_text(json.dumps(raw))
    validate_config(raw)
    shared = Path(shared_ref[5:])
    assert wk.remove_worker(config_path, "groq")["secret_files_removed"] == []
    assert shared.exists()
    assert wk.remove_worker(config_path, "custom")["secret_files_removed"] == []
    assert shared.exists()          # tên file là của groq nên custom cũng không được xóa nó


def test_delete_is_reachable_from_the_card_menu():
    """DELETE /api/workers/{id} có ở back end VÀ tới được từ giao diện: mỗi khung worker có menu
    ⋯ (IconDotsVertical) với mục "Xóa" mở modal xác nhận rồi gọi deleteWorker — khác với bản
    gốc b488932 (chưa có nút xóa nào, chỉ back end có DELETE)."""
    workers_page = (ROOT / "web" / "src" / "pages" / "Workers.tsx").read_text(encoding="utf-8")
    workers_api = (ROOT / "web" / "src" / "pages" / "Workers.api.ts").read_text(encoding="utf-8")
    assert "deleteWorker" in workers_page and "Xóa" in workers_page and "IconDotsVertical" in workers_page
    assert "deleteWorker" in workers_api
    match = re.search(r"export const deleteWorker = \(id: string\) => del\(`([^`]+)`\)", workers_api)
    assert match and match.group(1) == "/api/workers/${encodeURIComponent(id)}"
    assert "setDeleteOpen(true)" in workers_page and "Xóa worker" in workers_page


# ---------------------------------------------------------------- Muse qua sidecar CLIProxyAPI
def test_muse_worker_uses_the_sidecar_with_zero_price(site):
    headers, client = signed_in(site), site["client"]
    added = client.post("/api/workers", headers=headers, json={"type": "muse", "id": "muse-1"})
    assert added.status_code == 200, added.text
    report = added.json()
    assert report["type"] == "muse" and report["restart_needed"] is True
    assert report["api_key"] and len(report["api_key"]) >= 32          # khóa sidecar, chỉ hiện 1 lần
    assert "subscription" in report["pricing"]
    provider = providers(site)[-1]
    assert provider["relay"] == {"kind": "openai", "base_url": "http://127.0.0.1:8317/v1",
                                 "price": {"input": 0, "output": 0}}    # 0/token: đi theo gói Muse
    assert provider["model"] == "muse-spark-1.3" and provider["models"] == ["muse-wonder-1.0"]
    key = site["path"] / "secrets" / "api_key_muse-1"
    assert key.stat().st_mode & 0o777 == 0o600 and key.read_text().startswith(wk.SEALED_PREFIX)
    assert wk.read_secret(key, site["ctx"].sealer) == report["api_key"]
    assert report["api_key"] not in json.dumps(site["store"].audit_rows())   # không rò vào audit log
    row = next(r for r in client.get("/api/workers").json()["workers"] if r["id"] == "muse-1")
    assert row["type"] == "openai" and row["brand"] == "Meta (Muse)"
    assert client.post("/api/workers", headers=headers, json={
        "type": "muse", "id": "muse-1"}).status_code == 400                 # trùng id vẫn bị chặn


def test_muse_worker_accepts_only_standard_models(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "muse", "id": "muse-1", "models": ["muse-spark-1.3"]}).status_code == 200
    assert providers(site)[-1]["model"] == "muse-spark-1.3" and providers(site)[-1]["models"] == []
    before = snapshot(site)
    for bad in (["gpt-5"], ["muse-spark-1.3-contributor"], ["muse-wonder-full-1.0"]):
        assert client.post("/api/workers", headers=headers, json={
            "type": "muse", "id": "muse-2", "models": bad}).status_code == 400, bad
    assert_unchanged(site, before)


def test_muse_worker_sidecar_fields_are_not_editable(site):
    headers, client = signed_in(site), site["client"]
    assert client.post("/api/workers", headers=headers, json={
        "type": "muse", "id": "muse-1", "daily_cap": 2}).status_code == 200
    assert providers(site)[-1]["relay"]["caps"] == {"daily_usd": 2}
    before = snapshot(site)
    for field, value in (("base_url", "https://api.meta.ai/v1"), ("price_in", 1), ("price_out", 1),
                         ("price_cached", 1), ("api_key", "sk-khac")):
        assert client.patch("/api/workers/muse-1", headers=headers, json={field: value}).status_code == 400, field
    assert_unchanged(site, before)
    assert client.patch("/api/workers/muse-1", headers=headers,
                        json={"models": ["muse-wonder-1.0"]}).status_code == 200
    assert providers(site)[-1]["model"] == "muse-wonder-1.0"
    assert client.patch("/api/workers/muse-1", headers=headers, json={"models": ["gpt-5"]}).status_code == 400
    assert client.patch("/api/workers/muse-1", headers=headers, json={"daily_cap": 5}).status_code == 200
    assert providers(site)[-1]["relay"]["caps"] == {"daily_usd": 5}
    assert client.patch("/api/workers/muse-1", headers=headers, json={"label": "Muse chính"}).status_code == 200
    assert providers(site)[-1]["label"] == "Muse chính"


# ---------------------------------------------------------------- thử kết nối
class _FakeResponse:
    def __init__(self, status, payload):
        self.status, self._payload = status, payload

    async def text(self):
        return json.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """aiohttp-shaped stand-in: GET/POST theo hậu tố URL, request() cho RunPodClient."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _respond(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        for (verb, suffix), response in self.routes.items():
            if verb == method and url.endswith(suffix):
                return response
        return _FakeResponse(404, {"error": "no route"})

    def get(self, url, **kwargs):
        return self._respond("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._respond("POST", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._respond(method, url, **kwargs)


def _probe(kind, routes, **body):
    session = _FakeSession(routes)
    body.setdefault("api_key", "sk-fake")
    return asyncio.run(wk.test_connection(body, session_factory=lambda: session)), session


_LISTED = _FakeResponse(200, {"data": [{"id": "m1"}, {"id": "m2"}]})


def test_a_failed_listing_is_not_ok():
    result, _ = _probe("openai", {("GET", "/models"): _FakeResponse(500, {"error": "boom"})},
                       type="openai", base_url="https://api.example/v1", models=["m1"])
    assert result == {"ok": False, "detail": "HTTP 500: {\"error\": \"boom\"}"}


def test_an_openai_listing_without_a_base_url_is_not_ok():
    result, session = _probe("openai", {}, type="openai", models=["m1"])
    assert result == {"ok": False, "detail": "cần base URL dạng https://..."}
    assert session.calls == []                              # chưa gọi mạng đã từ chối


def test_a_listing_with_no_models_and_no_typed_model_skips_the_probe():
    result, session = _probe("openai", {("GET", "/models"): _FakeResponse(200, {"data": []})},
                             type="openai", base_url="https://api.example/v1")
    assert result["ok"] and result["models"] == [] and "model_tested" not in result
    assert all(call[0] != "POST" for call in session.calls)


def test_anthropic_listing_uses_its_default_base_url():
    result, session = _probe("anthropic", {("GET", "/v1/models"): _LISTED,
                                           ("POST", "/v1/messages"): _FakeResponse(
                                               200, {"usage": {"input_tokens": 1, "output_tokens": 1}})},
                             type="anthropic", models=["claude-test"])
    assert result["ok"] and result["model_tested"] == "claude-test" and result["model_ok"]
    assert session.calls[0][1] == "https://api.anthropic.com/v1/models"


def test_muse_connection_is_probed_at_the_sidecar_not_at_meta():
    without_key = asyncio.run(wk.test_connection({"type": "muse", "models": ["muse-spark-1.3"]}))
    assert without_key == {"ok": False, "detail": "worker Muse cần khóa sidecar (khóa Kite đã tạo khi thêm worker)"}
    result, session = _probe("muse", {("GET", "/v1/models"): _LISTED,
                                      ("POST", "/chat/completions"): _FakeResponse(
                                          200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1}})},
                             type="muse", api_key="sk-sidecar-fake", models=["muse-spark-1.3"])
    assert result["ok"] and result["model_tested"] == "muse-spark-1.3" and result["model_ok"]
    assert session.calls[0][1] == "http://127.0.0.1:8317/v1/models"
    assert all("api.meta.ai" not in call[1] for call in session.calls)


def test_runpod_connection_reports_the_pod_status():
    result, session = _probe("runpod", {("GET", "/pods/pod-1"): _FakeResponse(
        200, {"id": "pod-1", "status": "RUNNING", "cost": 0.5})},
        type="runpod", pod_id="pod-1", runpod_api_key="rp-fake")
    assert result == {"ok": True, "detail": "pod pod-1 đang RUNNING", "status": "RUNNING", "price_hour": 0.5}
    method, url, kwargs = session.calls[0]
    assert method == "GET" and url.endswith("/pods/pod-1")
    assert kwargs["headers"]["Authorization"] == "Bearer rp-fake"


def test_runpod_connection_failure_is_not_ok():
    result, _ = _probe("runpod", {("GET", "/pods/pod-1"): _FakeResponse(404, {"error": "no pod"})},
                       type="runpod", pod_id="pod-1", runpod_api_key="rp-fake")
    assert result == {"ok": False, "detail": "RunPod HTTP 404: {\"error\": \"no pod\"}"}


def test_kaggle_connection_asks_kernels_status():
    seen: dict = {}

    def runner(command, env, timeout):
        seen["command"], seen["env"], seen["timeout"] = command, env, timeout
        assert Path(env["KAGGLE_API_TOKEN"]).read_text().strip() == "KGAT_fake"   # token thật đưa qua file
        assert "KAGGLE_LEAK" not in env
        return 0, 'han/kite-worker has status "KernelWorkerStatus.RUNNING"\n'

    import os
    os.environ["KAGGLE_LEAK"] = "must-not-leak"          # _kaggle_test phải lọc KAGGLE_* khỏi env
    try:
        result = asyncio.run(wk.test_connection(
            {"type": "kaggle", "kernel": "han/kite-worker", "kaggle_api_token": "KGAT_fake"}, runner=runner))
    finally:
        del os.environ["KAGGLE_LEAK"]
    assert result == {"ok": True, "detail": "notebook han/kite-worker: lần chạy gần nhất running",
                      "status": "running"}
    assert seen["command"][1:] == ["kernels", "status", "han/kite-worker"] and seen["timeout"] == 60
    assert seen["env"]["KAGGLE_CONFIG_DIR"]


@pytest.mark.parametrize("body,runner", [
    ({"type": "kaggle", "kaggle_api_token": "KGAT_fake"}, None),                    # thiếu kernel
    ({"type": "kaggle", "kernel": "han/kite-worker"}, None),                        # thiếu token
    ({"type": "kaggle", "kernel": "han/kite-worker", "kaggle_api_token": "KGAT_fake"},
     lambda command, env, timeout: (1, "Kernel not found\n")),                      # CLI lỗi
    ({"type": "kaggle", "kernel": "han/kite-worker", "kaggle_api_token": "KGAT_fake"},
     lambda command, env, timeout: (0, "đầu ra lạ, không có trạng thái\n")),        # không parse được
])
def test_kaggle_connection_failures_are_not_ok(body, runner):
    result = asyncio.run(wk.test_connection(body, runner=runner))
    assert result["ok"] is False and result["detail"]


def test_connection_for_an_unknown_type_is_not_ok():
    result = asyncio.run(wk.test_connection({"type": "chua-co"}))
    assert result == {"ok": False, "detail": "không thử được loại chua-co"}


# ---------------------------------------------------------------- preset hãng
def test_presets_cover_the_ten_relay_brands_and_no_other_kind():
    assert [p["brand"] for p in PROVIDER_PRESETS] == EXPECTED_BRANDS
    assert all(p["type"] in ("openai", "anthropic") for p in PROVIDER_PRESETS)
    assert not any(p["brand"] in ("kaggle", "runpod", "muse") for p in PROVIDER_PRESETS)
    # 5 loại worker: 10 preset relay + Kaggle + RunPod + Muse (sidecar CLIProxyAPI).
    assert wk.TYPES == ("kaggle", "openai", "anthropic", "runpod", "muse")
    # Form API-key chung cố tình không liệt kê Muse (luồng sidecar riêng).
    assert [t["type"] for t in wk.PROVIDER_TYPES] == ["kaggle", "openai", "anthropic", "runpod"]


def test_a_zero_price_means_not_filled_in():
    zero = [(p["brand"], m["id"]) for p in PROVIDER_PRESETS for m in p["models"]
            if m["price_in"] == 0 and m["price_out"] == 0]
    assert ("deepseek", "deepseek-chat") in zero and ("openrouter", "deepseek/deepseek-chat") in zero
    for preset in PROVIDER_PRESETS:
        for model in preset["models"]:
            assert model["price_in"] >= 0 and model["price_out"] >= 0
            if model["price_in"] == 0 and model["price_out"] == 0:
                # Giá 0 = chưa điền: ghi chú phải bảo chủ kiểm lại trên trang hãng.
                assert "kiểm tra lại trên trang hãng" in preset["note"], (preset["brand"], model["id"])
    for brand in ("deepseek", "openrouter"):
        note = next(p["note"] for p in PROVIDER_PRESETS if p["brand"] == brand)
        assert "không điền sẵn" in note, brand


def test_brand_for_derives_from_the_worker_not_the_config(tmp_path):
    from poc.kaggle_worker.config import validate_config

    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    wk.add_worker(config_path, {"type": "runpod", "id": "rp-1", "pod_id": "abc123", "models": ["llama"],
                                "runpod_api_key": "rp-fake", "api_key": "sk-pod-fake", "price_hour": 1.5})
    wk.add_worker(config_path, {"type": "openai", "id": "groq-1", "base_url": "https://api.groq.com/openai/v1",
                                "models": ["llama"], "api_key": "sk-fake"})
    wk.add_worker(config_path, {"type": "openai", "id": "custom-1", "base_url": "https://llm.example.com/v1",
                                "models": ["m"], "api_key": "sk-fake"})
    by_id = {p.effective_worker_id: p for p in validate_config(json.loads(config_path.read_text())).providers}
    assert wk.brand_for(by_id["kaggle-han"]) == "Kaggle"
    assert wk.brand_for(by_id["rp-1"]) == "RunPod"
    assert wk.brand_for(by_id["groq-1"]) == "Groq"
    assert wk.brand_for(by_id["custom-1"]) == "Tùy chỉnh (llm.example.com)"


# ---------------------------------------------------------------- end-to-end qua HTTP thật
def test_worker_lifecycle_end_to_end_via_http(site):
    headers, client = signed_in(site), site["client"]
    rows = client.get("/api/workers").json()["workers"]
    assert [r["id"] for r in rows] == ["kaggle-han"] and rows[0]["type"] == "kaggle"
    assert client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "groq", "label": "Groq nhanh", "base_url": "https://api.groq.com/openai/v1",
        "models": ["llama-3.3-70b-versatile"], "api_key": "sk-fake",
        "price_in": 0.59, "price_out": 0.79, "daily_cap": 1}).status_code == 200
    row = next(r for r in client.get("/api/workers").json()["workers"] if r["id"] == "groq")
    assert row["type"] == "openai" and row["brand"] == "Groq" and row["label"] == "Groq nhanh"
    assert row["api"]["caps"] == {"daily_usd": 1, "monthly_usd": None} or row["api"]["caps"] == {"daily_usd": 1}
    assert client.patch("/api/workers/groq", headers=headers,
                        json={"label": "Groq đổi tên", "monthly_cap": 5}).status_code == 200
    row = next(r for r in client.get("/api/workers").json()["workers"] if r["id"] == "groq")
    assert row["label"] == "Groq đổi tên" and row["api"]["caps"] == {"daily_usd": 1, "monthly_usd": 5}
    assert client.delete("/api/workers/groq", headers=headers).status_code == 200
    assert [r["id"] for r in client.get("/api/workers").json()["workers"]] == ["kaggle-han"]
    actions = [r["action"] for r in site["store"].audit_rows()]
    assert actions[:3] == ["worker_remove", "worker_update", "worker_add"]
