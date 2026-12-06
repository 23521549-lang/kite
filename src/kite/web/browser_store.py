"""State của trang Trình duyệt (Kite web UI) — chỉ lớp state, không chạy Chromium.

``browser.py`` (cùng gói cha) giữ cái thật: Chromium qua Playwright, phiên Kaggle mã hóa
(``Vault`` -> ``browser/kaggle.bin``), công tắc "Kite tự bấm" (``browser/auto_click.json``).
File này chỉ ghi *trạng thái hiển thị/khôi phục của trang Trình duyệt* để mở lại trang là
thấy đúng chỗ cũ, không phải đăng nhập hay mở lại notebook bằng tay:

* phiên trình duyệt: ``stopped`` (Chromium tắt) / ``running`` (đang mở, có người xem) /
  ``hidden`` (đang mở, không ai xem) — suy ra từ ``KiteBrowser`` qua ``sync_from_browser``,
  không tự bật Chromium;
* phiên đăng nhập Kaggle đã lưu trên máy Kite: chỉ ``logged_in`` + ``worker_id`` + thời
  điểm lưu. KHÔNG lưu mật khẩu, cookie hay token ở đây — mật khẩu chỉ tồn tại trong
  phiên Chromium đang chạy, cookie mã hóa nằm trong ``Vault`` (``kaggle.bin``).
  "Quên đăng nhập" (``forget_login``) xóa cờ này VÀ xóa file ``kaggle.bin``;
* lịch sử tab: mỗi tab có ``view``/``url``/``history`` riêng, tất cả các tab chung MỘT
  phiên đăng nhập (đúng như ``KiteBrowser`` chỉ có một context); ``KiteBrowser`` hiện
  chỉ có một page thật nên các tab ở đây là ý định mở của trang — tab đang hoạt động
  là tab mà ``sync_from_browser`` đồng bộ url về;
* notebook đang mở: kernel slug ``<user>/<slug>`` + worker id;
* "Kite tự bấm": đọc/ghi thẳng file ``auto_click.json`` của ``browser.py`` (không copy).

Cách lưu/khôi phục/rollback
----------------------------
* Một file JSON duy nhất: ``<state_dir>/browser/browser_state.json`` (0600, thư mục 0700),
  ghi nguyên tử (file tạm cùng thư mục + ``os.replace``) theo đúng mẫu của ``browser.py``.
* Khôi phục: ``load()`` đọc file chính; file chính hỏng (JSON vỡ, sai phiên bản, sai hình
  dạng, hoặc chứa khóa giống secret — xem dưới) thì đọc ``browser_state.json.bak``; cả
  hai đều hỏng thì trả về trạng thái mặc định và ghi ``store.error`` (không raise, trang
  vẫn mở được với trạng thái trống).
* Rollback: mỗi lần ghi thành công, bản tốt trước đó được xoay thành ``.bak`` trước khi
  ghi đè; ``restore_backup()`` chép ``.bak`` đè lên file chính (nguyên tử) và trả True,
  False khi không có bản sao lưu. Xóa hẳn file chính cũng là rollback hợp lệ: lần đọc
  sau trả về mặc định.
* Idempotent: gọi lại cùng một thao tác cho cùng một kết quả — ``set_status`` trùng thì
  không ghi file; ``navigate_tab``/``open_notebook`` tới url/kernel đang mở thì không
  thêm mục history; ``mark_logged_in`` trùng worker thì không đổi ``saved_at``;
  ``forget_login``/``close_notebook``/``close_tab`` (tab lạ) khi đã xong thì không làm
  gì thêm; ``go_back``/``go_forward`` ở biên thì đứng yên. Ghi lại cùng một state hai
  lần cho cùng một file (byte giống nhau, trừ ``saved_at`` khi có thay đổi thật).

Không bao giờ lưu secret: ``load()`` từ chối mọi JSON chứa khóa có tên ``password``,
``passwd``, ``secret``, ``token`` hay ``cookie`` (không phân biệt hoa/thường, đệ quy) —
file như vậy được coi là hỏng và rơi về bản sao lưu/mặc định. Các hàm public cũng không
nhận mật khẩu dưới bất kỳ dạng nào.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from ..browser import Vault, allowed_url, auto_click_on, editor_url, set_auto_click

SCHEMA_VERSION = 1
STATUSES = ("stopped", "running", "hidden")
VIEWS = ("home", "login", "notebook")
MAX_TABS = 20
MAX_HISTORY = 50
KERNEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
EDITOR = re.compile(r"^https://www\.kaggle\.com/code/([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*)/edit")
SECRET_KEY = re.compile(r"password|passwd|secret|token|cookie", re.IGNORECASE)


def _write_private(path: Path, data: bytes) -> None:
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink; refusing to write private files through it")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    # Unique temp (mkstemp: O_EXCL, 0600 from birth): a planted "<name>.tmp"
    # symlink is never written through and writers never share a temp.
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _has_secret_key(value: Any) -> bool:
    if isinstance(value, dict):
        return any(SECRET_KEY.search(str(key)) or _has_secret_key(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_has_secret_key(item) for item in value)
    return False


def _valid(state: Any) -> bool:
    if not isinstance(state, dict) or state.get("version") != SCHEMA_VERSION:
        return False
    if state.get("status") not in STATUSES:
        return False
    login = state.get("login")
    if not isinstance(login, dict) or not isinstance(login.get("logged_in"), bool):
        return False
    if not isinstance(login.get("worker_id"), str) or not isinstance(login.get("saved_at"), (int, float)):
        return False
    tabs = state.get("tabs")
    if not isinstance(tabs, list) or len(tabs) > MAX_TABS:
        return False
    seen: set[str] = set()
    for tab in tabs:
        if not isinstance(tab, dict) or tab.get("view") not in VIEWS:
            return False
        if not isinstance(tab.get("id"), str) or not tab["id"] or tab["id"] in seen:
            return False
        seen.add(tab["id"])
        history = tab.get("history")
        if (not isinstance(history, list) or not history
                or any(not isinstance(url, str) or not allowed_url(url) for url in history)):
            return False
        index = tab.get("history_index")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(history):
            return False
        if tab.get("url") != history[index]:
            return False
    if state.get("active_tab_id") not in (None, *seen):
        return False
    notebook = state.get("notebook")
    if notebook is not None and (not isinstance(notebook, dict)
                                 or not KERNEL.fullmatch(str(notebook.get("kernel") or ""))
                                 or not isinstance(notebook.get("worker_id"), str)
                                 or not notebook["worker_id"]):
        return False
    return not _has_secret_key(state)


class BrowserStore:
    """Trạng thái trang Trình duyệt, lưu trong ``<state_dir>/browser/browser_state.json``."""

    def __init__(self, state_dir: Path, *, kernels: dict[str, str] | None = None,
                 clock: Any = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.kernels = dict(kernels or {})          # worker id -> "<user>/<slug>" của notebook
        self.clock = clock
        self.file = self.state_dir / "browser" / "browser_state.json"
        self.backup_file = self.file.with_suffix(".json.bak")
        self.vault = Vault(self.state_dir / "secrets" / "browser_key",
                           self.state_dir / "browser" / "kaggle.bin")
        self.error: str | None = None

    # ------------------------------------------------------------------ lưu / đọc
    def _default(self) -> dict:
        return {"version": SCHEMA_VERSION, "status": "stopped",
                "login": {"logged_in": False, "worker_id": "", "saved_at": 0.0},
                "tabs": [], "active_tab_id": None, "notebook": None}

    def load(self) -> dict:
        """Trạng thái hiện tại: file chính, rơi về ``.bak``, rồi về mặc định (không raise)."""
        for path in (self.file, self.backup_file):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if _valid(state):
                self.error = None
                return state
        self.error = "không đọc được trạng thái trình duyệt đã lưu; bắt đầu với trạng thái trống"
        return self._default()

    def _save(self, state: dict) -> dict:
        data = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
        if self.file.exists():
            try:
                current = json.loads(self.file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                current = None
            if _valid(current):                    # chỉ xoay bản tốt thành bản sao lưu
                _write_private(self.backup_file, self.file.read_bytes())
        _write_private(self.file, data)
        return state

    def snapshot(self) -> dict:
        """Trạng thái để trang hiển thị (bản sao; ``auto_click`` đọc từ file của ``browser.py``)."""
        state = self.load()
        state["vault_present"] = self.vault.data_file.exists()
        state["auto_click"] = {wid: auto_click_on(self.state_dir, wid) for wid in sorted(self.kernels)}
        return state

    def restore_backup(self) -> bool:
        """Rollback: chép ``.bak`` đè lên file chính; False khi không có bản sao lưu tốt."""
        try:
            saved = json.loads(self.backup_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not _valid(saved):
            return False
        _write_private(self.file, self.backup_file.read_bytes())
        return True

    # ------------------------------------------------------------------ phiên trình duyệt
    def set_status(self, status: str) -> dict:
        if status not in STATUSES:
            raise ValueError(f"status phải là một trong: {', '.join(STATUSES)}")
        state = self.load()
        if state["status"] == status:
            return state                           # idempotent: trùng thì không ghi file
        state["status"] = status
        return self._save(state)

    def sync_from_browser(self, browser: Any) -> dict:
        """Đồng bộ trạng thái từ một ``KiteBrowser`` đang chạy (không bật Chromium).

        ``stopped`` khi chưa mở page; ``running`` khi có người xem; ``hidden`` khi mở mà
        không ai xem. Url hiện tại của trình duyệt cũng được đồng bộ vào tab đang hoạt
        động (không thêm mục history khi trùng), và kernel được suy ra từ url editor.
        """
        state = self.load()
        status = "stopped" if getattr(browser, "page", None) is None else (
            "running" if getattr(browser, "viewers", set()) else "hidden")
        changed = state["status"] != status
        state["status"] = status
        url = str(getattr(browser, "url", "") or "")
        if url and allowed_url(url):
            tab = next((t for t in state["tabs"] if t["id"] == state["active_tab_id"]), None)
            if tab is not None and tab["url"] != url:
                self._navigate(tab, url)
                changed = True
            match = EDITOR.match(url)
            kernel = match.group(1) if match else None
            notebook = state["notebook"]
            if kernel is None:
                if notebook is not None:
                    state["notebook"] = None
                    changed = True
            elif notebook is None or notebook["kernel"] != kernel:
                worker = next((wid for wid, slug in self.kernels.items() if slug == kernel), "")
                state["notebook"] = {"kernel": kernel, "worker_id": worker}
                changed = True
        return self._save(state) if changed else state

    # ------------------------------------------------------------------ đăng nhập Kaggle
    def mark_logged_in(self, worker_id: str) -> dict:
        """Ghi nhận đã đăng nhập Kaggle cho ``worker_id`` — chỉ trạng thái, không mật khẩu."""
        worker_id = self._require_worker(worker_id)
        state = self.load()
        if state["login"]["logged_in"] and state["login"]["worker_id"] == worker_id:
            return state                           # idempotent: không đổi saved_at
        state["login"] = {"logged_in": True, "worker_id": worker_id, "saved_at": self.clock()}
        return self._save(state)

    def forget_login(self) -> dict:
        """"Quên đăng nhập": xóa cờ đã lưu VÀ xóa phiên mã hóa trong Vault (``kaggle.bin``).

        Chỉ xóa trạng thái đã lưu trên đĩa; Chromium đang chạy (nếu có) phải tắt bằng
        ``KiteBrowser.close()`` ở tầng gọi. Lịch sử tab (chỉ là địa chỉ) được giữ lại;
        notebook đang mở bị xóa vì mở lại nó sẽ đòi đăng nhập. Idempotent.
        """
        state = self.load()
        self.vault.forget()
        if not state["login"]["logged_in"] and state["notebook"] is None:
            return state
        state["login"] = {"logged_in": False, "worker_id": "", "saved_at": 0.0}
        state["notebook"] = None
        return self._save(state)

    # ------------------------------------------------------------------ tab
    def open_tab(self, url: str = "https://www.kaggle.com/", view: str = "home") -> dict:
        """Mở tab mới (tối đa ``MAX_TABS``) và chọn nó; trả về tab vừa tạo."""
        url = self._require_url(url)
        if view not in VIEWS:
            raise ValueError(f"view phải là một trong: {', '.join(VIEWS)}")
        state = self.load()
        if len(state["tabs"]) >= MAX_TABS:
            raise ValueError(f"đã mở tối đa {MAX_TABS} tab")
        tab_id = f"tab-{len(state['tabs']) + 1}-{int(self.clock() * 1000) % 1_000_000}"
        tab = {"id": tab_id, "view": view, "url": url, "history": [url], "history_index": 0}
        state["tabs"].append(tab)
        state["active_tab_id"] = tab_id
        self._save(state)
        return dict(tab)

    def switch_tab(self, tab_id: str) -> dict:
        state = self.load()
        if not any(tab["id"] == tab_id for tab in state["tabs"]):
            raise ValueError(f"không có tab {tab_id}")
        if state["active_tab_id"] == tab_id:
            return state
        state["active_tab_id"] = tab_id
        return self._save(state)

    def navigate_tab(self, tab_id: str, url: str) -> dict:
        """Chuyển tab tới ``url`` (chỉ kaggle.com / Google sign-in); trùng url thì không thêm history."""
        url = self._require_url(url)
        state = self.load()
        tab = self._tab(state, tab_id)
        if tab["url"] == url:
            return state                           # idempotent
        self._navigate(tab, url)
        return self._save(state)

    @staticmethod
    def _navigate(tab: dict, url: str) -> None:
        tab["history"] = tab["history"][:tab["history_index"] + 1] + [url]
        if len(tab["history"]) > MAX_HISTORY:
            tab["history"] = tab["history"][-MAX_HISTORY:]
        tab["history_index"] = len(tab["history"]) - 1
        tab["url"] = url
        if "/code/" in url and "/edit" in url:
            tab["view"] = "notebook"
        elif "/account/login" in url:
            tab["view"] = "login"
        elif url in ("https://www.kaggle.com/", "https://www.kaggle.com"):
            tab["view"] = "home"

    def go_back(self, tab_id: str) -> dict:
        state = self.load()
        tab = self._tab(state, tab_id)
        if tab["history_index"] == 0:
            return state                           # ở biên: đứng yên (idempotent)
        tab["history_index"] -= 1
        tab["url"] = tab["history"][tab["history_index"]]
        return self._save(state)

    def go_forward(self, tab_id: str) -> dict:
        state = self.load()
        tab = self._tab(state, tab_id)
        if tab["history_index"] >= len(tab["history"]) - 1:
            return state
        tab["history_index"] += 1
        tab["url"] = tab["history"][tab["history_index"]]
        return self._save(state)

    def close_tab(self, tab_id: str) -> dict:
        """Đóng tab; tab lạ thì không làm gì (idempotent). Tab đang hoạt động bị đóng thì
        chọn tab kề trước, nếu không còn thì tab kề sau, hết tab thì không còn tab active."""
        state = self.load()
        index = next((i for i, tab in enumerate(state["tabs"]) if tab["id"] == tab_id), None)
        if index is None:
            return state
        tabs = [tab for tab in state["tabs"] if tab["id"] != tab_id]
        state["tabs"] = tabs
        if state["active_tab_id"] == tab_id:
            state["active_tab_id"] = (tabs[index - 1]["id"] if index > 0
                                      else tabs[0]["id"] if tabs else None)
        return self._save(state)

    # ------------------------------------------------------------------ notebook + "Kite tự bấm"
    def open_notebook(self, kernel: str, worker_id: str) -> dict:
        """Mở notebook ``kernel`` (``<user>/<slug>``) cho ``worker_id`` ở tab đang hoạt động
        (mở tab mới nếu chưa có tab nào); trùng kernel đang mở thì không thêm history."""
        if not KERNEL.fullmatch(kernel or ""):
            raise ValueError(f"kernel phải có dạng <user>/<slug>, nhận được: {kernel!r}")
        worker_id = self._require_worker(worker_id)
        if self.kernels and self.kernels.get(worker_id) != kernel:
            raise ValueError(f"worker {worker_id} không có notebook {kernel}")
        state = self.load()
        if state["notebook"] == {"kernel": kernel, "worker_id": worker_id}:
            tab = next((t for t in state["tabs"] if t["id"] == state["active_tab_id"]), None)
            if tab is not None and tab["url"] == editor_url(kernel):
                return state                       # idempotent
        url = editor_url(kernel)
        tab = next((t for t in state["tabs"] if t["id"] == state["active_tab_id"]), None)
        if tab is None:
            tab = self.open_tab(url, "notebook")
            state = self.load()
        else:
            self.navigate_tab(tab["id"], url)
            state = self.load()
        state["notebook"] = {"kernel": kernel, "worker_id": worker_id}
        return self._save(state)

    def close_notebook(self) -> dict:
        state = self.load()
        if state["notebook"] is None:
            return state                           # idempotent
        state["notebook"] = None
        return self._save(state)

    def auto_click(self, worker_id: str) -> bool:
        """Công tắc "Kite tự bấm" của worker (đọc từ ``browser/auto_click.json``)."""
        return auto_click_on(self.state_dir, self._require_worker(worker_id))

    def set_auto_click(self, worker_id: str, on: bool) -> dict:
        """Bật/tắt "Kite tự bấm" cho worker (ghi vào ``browser/auto_click.json``)."""
        worker_id = self._require_worker(worker_id)
        if self.kernels and worker_id not in self.kernels:
            raise ValueError(f"worker {worker_id} chưa có notebook")
        set_auto_click(self.state_dir, worker_id, bool(on))
        return self.snapshot()

    # ------------------------------------------------------------------ kiểm tra đầu vào
    @staticmethod
    def _require_url(url: str) -> str:
        if not isinstance(url, str) or not allowed_url(url):
            raise ValueError("trình duyệt Kite chỉ mở trang kaggle.com (và Google sign-in)")
        return url

    def _require_worker(self, worker_id: str) -> str:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id phải là chuỗi không rỗng")
        return worker_id.strip()

    @staticmethod
    def _tab(state: dict, tab_id: str) -> dict:
        for tab in state["tabs"]:
            if tab["id"] == tab_id:
                return tab
        raise ValueError(f"không có tab {tab_id}")
