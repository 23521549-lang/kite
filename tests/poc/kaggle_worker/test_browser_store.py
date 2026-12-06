"""State của trang Trình duyệt (web/browser_store.py): phiên, đăng nhập Kaggle đã lưu,
lịch sử tab, notebook đang mở, công tắc "Kite tự bấm". Chỉ dùng thư mục tạm làm state
thật — không đụng state demo hay state của máy chạy test."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from poc.kaggle_worker.browser import Vault
from poc.kaggle_worker.web.browser_store import BrowserStore, MAX_HISTORY, MAX_TABS

KERNELS = {"kaggle-han": "hanle/kite-worker", "kaggle-an": "anle/kite-helper"}
EDITOR = "https://www.kaggle.com/code/hanle/kite-worker/edit"
SECRET_COOKIE = "KAGGLEID-bi-mat-9f3k-7QwZ"
SAVED_SESSION = {
    "cookies": [
        {
            "name": "KAGGLEID",
            "value": SECRET_COOKIE,
            "domain": ".kaggle.com",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
    ],
    "origins": [{"origin": "https://www.kaggle.com", "localStorage": []}],
}


def store(tmp_path, **kw):
    return BrowserStore(tmp_path, kernels=KERNELS, **kw)


def test_fresh_store_is_stopped_signed_out_with_no_tabs_or_notebook(tmp_path):
    snap = store(tmp_path).snapshot()
    assert snap["status"] == "stopped" and snap["login"] == {
        "logged_in": False, "worker_id": "", "saved_at": 0.0}
    assert snap["tabs"] == [] and snap["active_tab_id"] is None and snap["notebook"] is None
    assert snap["vault_present"] is False and snap["auto_click"] == {
        "kaggle-an": False, "kaggle-han": False}


def test_status_transitions_and_invalid_status(tmp_path):
    s = store(tmp_path)
    assert s.set_status("running")["status"] == "running"
    assert s.set_status("hidden")["status"] == "hidden"
    assert s.set_status("stopped")["status"] == "stopped"
    with pytest.raises(ValueError):
        s.set_status("flying")
    assert BrowserStore(tmp_path, kernels=KERNELS).load()["status"] == "stopped"


def test_setting_the_same_status_twice_does_not_rewrite_the_file(tmp_path):
    s = store(tmp_path)
    s.set_status("running")
    before = s.file.read_bytes()
    s.set_status("running")
    assert s.file.read_bytes() == before


def test_tabs_have_separate_url_and_history_but_share_one_login(tmp_path):
    s = store(tmp_path)
    first = s.open_tab("https://www.kaggle.com/", "home")
    second = s.open_tab("https://www.kaggle.com/account/login", "login")
    assert first["id"] != second["id"] and s.load()["active_tab_id"] == second["id"]
    s.navigate_tab(first["id"], EDITOR)
    s.navigate_tab(first["id"], "https://www.kaggle.com/code/hanle/kite-worker")
    state = s.load()
    tab1 = next(t for t in state["tabs"] if t["id"] == first["id"])
    tab2 = next(t for t in state["tabs"] if t["id"] == second["id"])
    assert tab1["history"] == ["https://www.kaggle.com/", EDITOR,
                               "https://www.kaggle.com/code/hanle/kite-worker"]
    assert tab2["history"] == ["https://www.kaggle.com/account/login"]
    assert tab1["view"] == "notebook" and tab2["view"] == "login"
    s.mark_logged_in("kaggle-han")
    assert s.load()["login"]["worker_id"] == "kaggle-han"     # một phiên đăng nhập cho mọi tab


def test_navigating_to_the_same_url_twice_adds_no_history_entry(tmp_path):
    s = store(tmp_path)
    tab = s.open_tab()
    s.navigate_tab(tab["id"], EDITOR)
    s.navigate_tab(tab["id"], EDITOR)
    again = s.load()["tabs"][0]
    assert again["history"] == ["https://www.kaggle.com/", EDITOR]


def test_back_and_forward_walk_history_and_stop_at_the_ends(tmp_path):
    s = store(tmp_path)
    tab = s.open_tab()
    for url in (EDITOR, "https://www.kaggle.com/code/hanle/kite-worker",
                "https://www.kaggle.com/datasets"):
        s.navigate_tab(tab["id"], url)
    assert s.go_back(tab["id"])["tabs"][0]["url"] == "https://www.kaggle.com/code/hanle/kite-worker"
    assert s.go_back(tab["id"])["tabs"][0]["url"] == EDITOR
    assert s.go_back(tab["id"])["tabs"][0]["url"] == "https://www.kaggle.com/"
    assert s.go_back(tab["id"])["tabs"][0]["url"] == "https://www.kaggle.com/"  # ở biên: đứng yên
    assert s.go_forward(tab["id"])["tabs"][0]["url"] == EDITOR
    s.navigate_tab(tab["id"], "https://www.kaggle.com/competitions")  # rẽ nhánh: mất forward
    assert s.go_forward(tab["id"])["tabs"][0]["url"] == "https://www.kaggle.com/competitions"


def test_history_is_capped_and_tabs_are_capped(tmp_path):
    s = store(tmp_path)
    tab = s.open_tab()
    for i in range(MAX_HISTORY + 10):
        s.navigate_tab(tab["id"], f"https://www.kaggle.com/page{i}")
    assert len(s.load()["tabs"][0]["history"]) == MAX_HISTORY
    for _ in range(MAX_TABS - 1):
        s.open_tab()
    assert len(s.load()["tabs"]) == MAX_TABS
    with pytest.raises(ValueError):
        s.open_tab()


def test_close_tab_picks_a_neighbour_and_unknown_tabs_are_no_ops(tmp_path):
    s = store(tmp_path)
    tabs = [s.open_tab() for _ in range(3)]
    s.switch_tab(tabs[1]["id"])
    s.close_tab(tabs[1]["id"])
    state = s.load()
    assert state["active_tab_id"] == tabs[0]["id"] and len(state["tabs"]) == 2
    s.close_tab("tab-khong-co")
    assert len(s.load()["tabs"]) == 2
    with pytest.raises(ValueError):
        s.switch_tab("tab-khong-co")
    with pytest.raises(ValueError):
        s.navigate_tab("tab-khong-co", EDITOR)


def test_only_kaggle_pages_open_and_bad_kernels_are_refused(tmp_path):
    s = store(tmp_path)
    tab = s.open_tab()
    with pytest.raises(ValueError):
        s.navigate_tab(tab["id"], "https://example.com/")
    with pytest.raises(ValueError):
        s.open_tab("https://example.com/")
    with pytest.raises(ValueError):
        s.open_notebook("khong-phai-kernel", "kaggle-han")
    with pytest.raises(ValueError):
        s.open_notebook("hanle/kite-worker", "kaggle-an")  # kernel của worker khác
    with pytest.raises(ValueError):
        s.open_notebook("hanle/kite-worker", "")


def test_open_notebook_records_the_kernel_and_is_idempotent(tmp_path):
    s = store(tmp_path)
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    state = s.load()
    assert state["notebook"] == {"kernel": "hanle/kite-worker", "worker_id": "kaggle-han"}
    assert state["tabs"][0]["url"] == EDITOR and state["tabs"][0]["view"] == "notebook"
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    again = s.load()
    assert again["notebook"] == state["notebook"] and again["tabs"][0]["history"] == [EDITOR]
    assert s.close_notebook()["notebook"] is None
    assert s.close_notebook()["notebook"] is None


def test_login_records_only_status_and_worker_never_a_password(tmp_path):
    s = store(tmp_path)
    first = s.mark_logged_in("kaggle-han")
    assert first["login"]["logged_in"] is True and first["login"]["worker_id"] == "kaggle-han"
    saved_at = first["login"]["saved_at"]
    assert s.mark_logged_in("kaggle-han")["login"]["saved_at"] == saved_at  # gọi lại: không đổi
    raw = s.file.read_text(encoding="utf-8")
    for forbidden in ("password", "passwd", "secret", "token", "cookie", "KAGGLEID"):
        assert forbidden not in raw.lower()
    assert (s.file.stat().st_mode & 0o777) == 0o600
    assert (s.file.parent.stat().st_mode & 0o777) == 0o700


def test_forget_login_clears_the_flag_and_the_saved_vault_file(tmp_path):
    s = store(tmp_path)
    (tmp_path / "browser").mkdir()
    (tmp_path / "browser" / "kaggle.bin").write_bytes(b"phien-ma-hoa-gia")
    s.mark_logged_in("kaggle-han")
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    assert s.forget_login()["login"]["logged_in"] is False
    assert not (tmp_path / "browser" / "kaggle.bin").exists()
    assert s.load()["notebook"] is None and s.load()["tabs"]  # lịch sử tab (địa chỉ) còn lại
    assert s.forget_login()["login"]["logged_in"] is False    # gọi lại: không làm gì thêm


def test_auto_click_is_stored_by_browser_py_not_by_this_store(tmp_path):
    s = store(tmp_path)
    assert s.auto_click("kaggle-han") is False
    assert s.set_auto_click("kaggle-han", True)["auto_click"]["kaggle-han"] is True
    assert s.auto_click("kaggle-han") is True
    assert s.set_auto_click("kaggle-han", False)["auto_click"]["kaggle-han"] is False
    auto_file = tmp_path / "browser" / "auto_click.json"
    assert json.loads(auto_file.read_text()) == {"kaggle-han": False}
    with pytest.raises(ValueError):
        s.set_auto_click("worker-la", True)


def test_sync_from_browser_derives_running_hidden_stopped(tmp_path):
    s = store(tmp_path)
    assert s.sync_from_browser(SimpleNamespace(page=None, viewers=set()))["status"] == "stopped"
    assert s.sync_from_browser(
        SimpleNamespace(page=object(), viewers=set(), url=""))["status"] == "hidden"
    assert s.sync_from_browser(
        SimpleNamespace(page=object(), viewers={object()}, url=""))["status"] == "running"


def test_sync_from_browser_follows_the_open_notebook(tmp_path):
    s = store(tmp_path)
    s.open_tab()
    browser = SimpleNamespace(page=object(), viewers={object()}, url=EDITOR)
    state = s.sync_from_browser(browser)
    assert state["notebook"] == {"kernel": "hanle/kite-worker", "worker_id": "kaggle-han"}
    assert state["tabs"][0]["url"] == EDITOR
    browser.url = "https://www.kaggle.com/"
    assert s.sync_from_browser(browser)["notebook"] is None


def test_state_survives_a_new_store_instance(tmp_path):
    s = store(tmp_path)
    s.set_status("running")
    s.mark_logged_in("kaggle-han")
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    again = BrowserStore(tmp_path, kernels=KERNELS).snapshot()
    assert again["status"] == "running" and again["login"]["worker_id"] == "kaggle-han"
    assert again["notebook"]["kernel"] == "hanle/kite-worker"


def test_corrupt_main_state_falls_back_to_the_backup(tmp_path):
    s = store(tmp_path)
    s.set_status("running")                       # ghi lần 1: chưa có .bak
    s.mark_logged_in("kaggle-han")                # ghi lần 2: .bak = trạng thái running
    s.file.write_text("{json vo", encoding="utf-8")
    recovered = BrowserStore(tmp_path, kernels=KERNELS).load()
    assert recovered["status"] == "running" and recovered["login"]["logged_in"] is False


def test_corrupt_main_and_backup_fall_back_to_defaults(tmp_path):
    s = store(tmp_path)
    s.set_status("running")
    s.mark_logged_in("kaggle-han")
    s.file.write_text("{json vo", encoding="utf-8")
    s.backup_file.write_text("{json vo", encoding="utf-8")
    fresh = BrowserStore(tmp_path, kernels=KERNELS)
    assert fresh.load()["status"] == "stopped" and fresh.error


def test_restore_backup_rolls_back_to_the_previous_good_state(tmp_path):
    s = store(tmp_path)
    s.set_status("running")
    s.mark_logged_in("kaggle-han")                # .bak lúc này: running, chưa đăng nhập
    assert s.restore_backup() is True
    assert s.load()["status"] == "running" and s.load()["login"]["logged_in"] is False
    assert BrowserStore(tmp_path, kernels=KERNELS).restore_backup() is True
    empty = BrowserStore(tmp_path, kernels={})
    empty.file.unlink()
    empty.backup_file.unlink()
    assert empty.restore_backup() is False


def test_a_state_file_containing_a_secret_key_is_rejected(tmp_path):
    s = store(tmp_path)
    s.set_status("running")
    s.file.write_text(json.dumps({"version": 1, "status": "running",
                                  "login": {"logged_in": True, "worker_id": "kaggle-han",
                                            "saved_at": 0.0, "password": "khong-bao-gio-luu"},
                                  "tabs": [], "active_tab_id": None, "notebook": None}))
    assert BrowserStore(tmp_path, kernels=KERNELS).load()["status"] == "stopped"


def test_encrypted_session_never_writes_the_cookie_secret_to_disk(tmp_path):
    """Phiên mã hóa: cookie thật chỉ nằm trong kaggle.bin đã mã hóa — quét mọi file
    dưới state_dir không thấy giá trị secret, nhưng Vault.load() vẫn đọc lại được."""
    s = store(tmp_path)
    assert s.vault.save(SAVED_SESSION) is True
    assert (tmp_path / "browser" / "kaggle.bin").exists()
    leaked = [
        str(p)
        for p in tmp_path.rglob("*")
        if p.is_file() and SECRET_COOKIE.encode() in p.read_bytes()
    ]
    assert leaked == []
    fresh = Vault(
        tmp_path / "secrets" / "browser_key", tmp_path / "browser" / "kaggle.bin"
    )
    assert fresh.load() == SAVED_SESSION
    s.mark_logged_in("kaggle-han")
    assert SECRET_COOKIE not in json.dumps(s.snapshot(), ensure_ascii=False)
    assert SECRET_COOKIE not in s.file.read_text(encoding="utf-8")
    assert s.snapshot()["vault_present"] is True


def test_forget_login_deletes_a_real_encrypted_session(tmp_path):
    """forget sau khi lưu phiên thật bằng Vault (không phải byte giả): kaggle.bin mất,
    Vault.load() về None — phiên thật sự đã xóa, không chỉ cờ login. Ghi chú cho người
    dùng ("đã xóa phiên đăng nhập...") nằm ở tầng gọi: WS logout gửi note qua
    browser.py, HTTP forget hiện chuỗi i18n browser.forget-login-done ở FE."""
    s = store(tmp_path)
    assert s.vault.save(SAVED_SESSION) is True
    s.mark_logged_in("kaggle-han")
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    assert s.forget_login()["login"]["logged_in"] is False
    assert not (tmp_path / "browser" / "kaggle.bin").exists()
    fresh = Vault(
        tmp_path / "secrets" / "browser_key", tmp_path / "browser" / "kaggle.bin"
    )
    assert fresh.load() is None
    assert (
        s.load()["notebook"] is None and s.load()["tabs"]
    )  # lịch sử tab (địa chỉ) còn lại
    assert s.forget_login()["login"]["logged_in"] is False


def test_hide_keeps_the_session_and_stop_keeps_the_saved_login(tmp_path):
    """hide chỉ dừng screencast (store: status hidden, login + notebook + kaggle.bin còn
    nguyên); stop dừng thật nhưng close() đã lưu session trước nên login + kaggle.bin
    vẫn còn — mở lại trang khôi phục đúng chỗ cũ. Sync từ browser giả cũng giữ lại."""
    s = store(tmp_path)
    assert s.vault.save(SAVED_SESSION) is True
    s.mark_logged_in("kaggle-han")
    s.open_notebook("hanle/kite-worker", "kaggle-han")
    hidden = s.set_status("hidden")
    assert hidden["status"] == "hidden" and hidden["login"]["logged_in"] is True
    assert (
        hidden["notebook"] is not None
        and (tmp_path / "browser" / "kaggle.bin").exists()
    )
    stopped = s.set_status("stopped")
    assert stopped["status"] == "stopped" and stopped["login"]["logged_in"] is True
    assert (
        stopped["notebook"] is not None
        and (tmp_path / "browser" / "kaggle.bin").exists()
    )
    running = s.sync_from_browser(
        SimpleNamespace(page=object(), viewers={object()}, url="")
    )["status"]
    hidden_now = s.sync_from_browser(
        SimpleNamespace(page=object(), viewers=set(), url="")
    )["status"]
    stopped_now = s.sync_from_browser(
        SimpleNamespace(page=None, viewers=set(), url="")
    )["status"]
    assert (running, hidden_now, stopped_now) == ("running", "hidden", "stopped")
    assert s.load()["login"]["logged_in"] is True and s.load()["notebook"] is not None


def test_allowed_url_at_the_store_layer_is_kaggle_plus_google_sign_in_only(tmp_path):
    """allowed_url ở tầng store (dùng chung luật browser.py): kaggle.com mọi subdomain +
    đúng host accounts.google.com được mở; google.com, mail.google.com, hậu tố
    .evil.com và mẹo userinfo đều bị chặn; load() cũng từ chối state đã lưu chứa URL ngoài."""
    s = store(tmp_path)
    tab = s.open_tab()
    for url in (
        "https://accounts.google.com/signin/v2/identifier",
        "https://accounts.google.com/o/oauth2/auth",
        "https://sub.kaggle.com/code/x/y",
    ):
        s.navigate_tab(tab["id"], url)
    current = next(t for t in s.load()["tabs"] if t["id"] == tab["id"])
    assert current["url"] == "https://sub.kaggle.com/code/x/y"
    for url in (
        "http://www.kaggle.com/",
        "https://google.com/",
        "https://www.google.com/",
        "https://mail.google.com/",
        "https://www.kaggle.com.evil.com/",
        "https://accounts.google.com.evil.com/",
        "https://kaggle.com@evil.io/",
        "https://accounts.google.com@evil.io/",
        "ftp://www.kaggle.com/",
    ):
        with pytest.raises(ValueError):
            s.navigate_tab(tab["id"], url)
    s.file.write_text(
        json.dumps(
            {
                "version": 1,
                "status": "running",
                "login": {"logged_in": False, "worker_id": "", "saved_at": 0.0},
                "tabs": [
                    {
                        "id": "tab-1",
                        "view": "home",
                        "url": "https://example.com/",
                        "history": ["https://example.com/"],
                        "history_index": 0,
                    }
                ],
                "active_tab_id": "tab-1",
                "notebook": None,
            }
        )
    )
    recovered = BrowserStore(tmp_path, kernels=KERNELS).load()
    assert recovered["status"] == "stopped"
    assert all("example.com" not in t["url"] for t in recovered["tabs"])
