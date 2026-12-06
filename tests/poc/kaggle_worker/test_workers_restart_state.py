"""Gateway restart pending bền qua reload + gateway-down (F-C1, review s3).

Cờ ``restart_needed`` sống trong file state của web (``gateway_restart.json`` cạnh
config): đặt khi đổi ``enabled`` lệch với tập worker gateway nạp gần nhất đã biết,
xóa khi gateway trả lời với tập nạp khớp config (đã khởi động lại và nạp config mới)
hoặc khi chủ gạt ngược về trạng thái gateway đang nạp. Gateway không trả lời thì
trạng thái worker là ``unknown`` — không khẳng định tắt/bật theo gateway.
"""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

from poc.kaggle_worker.config import ProviderConfig
from poc.kaggle_worker.web import workers as wk


def _provider(wid="kaggle-han", enabled=True):
    return ProviderConfig(id=wid, adapter="pull", enabled=enabled, model="m1",
                          capabilities=("coding",), quota_gpu_seconds=0, concurrency=1,
                          secrets={}, relay=None)


def _config(*providers):
    return SimpleNamespace(providers=list(providers))


def _status(*loaded):
    return {"workers": [{"worker_id": wid, "alive": True, "busy": False} for wid in loaded],
            "queued_jobs": 0, "running_jobs": 0}


def _state_file(tmp_path):
    return json.loads((tmp_path / wk.RESTART_STATE_FILE).read_text(encoding="utf-8"))


def test_toggle_off_sets_durable_pending_that_survives_reload_and_gateway_down(tmp_path):
    cfg_on = _config(_provider(enabled=True))
    seen = wk.observe_gateway_status(tmp_path, cfg_on, _status("kaggle-han"), now=100.0)
    assert seen["restart_needed"] is False and seen["gateway_reachable"] is True

    cfg_off = _config(_provider(enabled=False))
    noted = wk.note_worker_config_changed(tmp_path, cfg_off, "kaggle-han", now=110.0)
    assert noted["restart_needed"] is True
    assert noted["pending"]["kaggle-han"] == {"enabled": False, "since": 110.0}

    # Reload trang = đọc lại từ file: pending còn nguyên kể cả khi gateway tắt.
    down = wk.observe_gateway_status(tmp_path, cfg_off, None, now=120.0)
    assert down["gateway_reachable"] is False
    assert down["restart_needed"] is True
    assert down["pending"]["kaggle-han"]["since"] == 110.0
    assert _state_file(tmp_path)["last_loaded"] == ["kaggle-han"]


def test_gateway_down_rows_are_unknown_not_off(tmp_path):
    cfg_on = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg_on, _status("kaggle-han"), now=100.0)
    cfg_off = _config(_provider(enabled=False))
    wk.note_worker_config_changed(tmp_path, cfg_off, "kaggle-han", now=110.0)

    down = wk.observe_gateway_status(tmp_path, cfg_off, None, now=120.0)
    rows = wk.worker_rows(cfg_off, None, None, lambda wid: False,
                          restart_pending=down["pending"], gateway_reachable=down["gateway_reachable"])
    assert rows[0]["gateway_state"] == "unknown"
    assert rows[0]["restart_needed"] is True
    assert rows[0]["enabled"] is False  # cấu hình vẫn là sự thật cấu hình


def test_pending_clears_only_when_gateway_confirms_new_config_loaded(tmp_path):
    cfg_on = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg_on, _status("kaggle-han"), now=100.0)
    cfg_off = _config(_provider(enabled=False))
    wk.note_worker_config_changed(tmp_path, cfg_off, "kaggle-han", now=110.0)

    # Gateway lên lại nhưng vẫn nạp tập cũ (chưa restart): pending giữ nguyên.
    stale = wk.observe_gateway_status(tmp_path, cfg_off, _status("kaggle-han"), now=130.0)
    assert stale["restart_needed"] is True

    # Gateway khởi động lại, nạp config mới (không còn worker): pending xóa,
    # loaded hash khớp hash của tập enabled trong config.
    applied = wk.observe_gateway_status(tmp_path, cfg_off, _status(), now=140.0)
    assert applied["restart_needed"] is False and applied["pending"] == {}
    state = _state_file(tmp_path)
    assert state["last_loaded"] == []
    assert state["last_loaded_hash"] == wk._loaded_hash(set())
    assert state["last_loaded_at"] == 140.0


def test_toggling_back_to_loaded_state_clears_pending_even_while_gateway_down(tmp_path):
    cfg_on = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg_on, _status("kaggle-han"), now=100.0)
    cfg_off = _config(_provider(enabled=False))
    wk.note_worker_config_changed(tmp_path, cfg_off, "kaggle-han", now=110.0)
    assert wk.observe_gateway_status(tmp_path, cfg_off, None, now=120.0)["restart_needed"] is True

    # Chủ gạt bật lại đúng trạng thái gateway đang nạp: pending xóa ngay,
    # không cần chờ gateway trả lời.
    back = wk.note_worker_config_changed(tmp_path, cfg_on, "kaggle-han", now=130.0)
    assert back["restart_needed"] is False and back["pending"] == {}
    assert wk.observe_gateway_status(tmp_path, cfg_on, None, now=140.0)["restart_needed"] is False


def test_enable_pending_when_gateway_never_loaded_the_worker(tmp_path):
    cfg_off = _config(_provider(enabled=False))
    wk.observe_gateway_status(tmp_path, cfg_off, _status(), now=100.0)
    cfg_on = _config(_provider(enabled=True))
    noted = wk.note_worker_config_changed(tmp_path, cfg_on, "kaggle-han", now=110.0)
    assert noted["pending"]["kaggle-han"]["enabled"] is True

    rows = wk.worker_rows(cfg_on, None, None, lambda wid: False,
                          restart_pending=noted["pending"], gateway_reachable=False)
    assert rows[0]["restart_needed"] is True and rows[0]["gateway_state"] == "unknown"


def test_change_before_gateway_ever_observed_marks_the_changed_worker(tmp_path):
    cfg_off = _config(_provider(enabled=False))
    noted = wk.note_worker_config_changed(tmp_path, cfg_off, "kaggle-han", now=100.0)
    assert noted["restart_needed"] is True
    assert noted["pending"]["kaggle-han"] == {"enabled": False, "since": 100.0}

    # Lần đầu gateway trả lời với tập nạp khớp config: pending tự xóa.
    seen = wk.observe_gateway_status(tmp_path, cfg_off, _status(), now=110.0)
    assert seen["restart_needed"] is False


def test_removed_worker_still_loaded_keeps_global_restart_needed(tmp_path):
    cfg = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg, _status("kaggle-han"), now=100.0)
    empty = _config()
    noted = wk.note_worker_config_changed(tmp_path, empty, "kaggle-han", now=110.0)
    assert noted["restart_needed"] is True
    assert noted["pending"]["kaggle-han"]["enabled"] is False

    applied = wk.observe_gateway_status(tmp_path, empty, _status(), now=120.0)
    assert applied["restart_needed"] is False


def test_worker_rows_derive_pending_from_live_mismatch_without_stored_state():
    cfg_off = _config(_provider(enabled=False))
    rows = wk.worker_rows(cfg_off, _status("kaggle-han"), None, lambda wid: False)
    assert rows[0]["restart_needed"] is True and rows[0]["gateway_state"] == "loaded"

    cfg_on = _config(_provider(enabled=True))
    rows = wk.worker_rows(cfg_on, _status(), None, lambda wid: False)
    assert rows[0]["restart_needed"] is True and rows[0]["gateway_state"] == "not_loaded"

    rows = wk.worker_rows(cfg_on, _status("kaggle-han"), None, lambda wid: False)
    assert rows[0]["restart_needed"] is False and rows[0]["gateway_state"] == "loaded"

    rows = wk.worker_rows(cfg_off, None, None, lambda wid: False)
    assert rows[0]["restart_needed"] is False and rows[0]["gateway_state"] == "unknown"


def test_restart_state_file_is_owner_only_and_corrupt_file_reads_as_empty(tmp_path):
    cfg = _config(_provider(enabled=True))
    wk.observe_gateway_status(tmp_path, cfg, _status("kaggle-han"), now=100.0)
    mode = stat.S_IMODE(os.stat(tmp_path / wk.RESTART_STATE_FILE).st_mode)
    assert mode == 0o600

    (tmp_path / wk.RESTART_STATE_FILE).write_text("{hỏng", encoding="utf-8")
    seen = wk.observe_gateway_status(tmp_path, cfg, _status("kaggle-han"), now=110.0)
    assert seen["restart_needed"] is False and seen["last_loaded"] == ["kaggle-han"]
