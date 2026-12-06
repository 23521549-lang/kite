"""model_verdict của test_connection (quyết Thuận 05/12/2026).

Thử kết nối phải phân biệt "model chắc chắn không dùng được" (unusable)
với "chưa kết luận được" (inconclusive) và "dùng được" (ok), thay vì chỉ
model_ok true/false: một probe timeout hay 5xx không chứng minh model
hỏng, còn model vắng mặt trong danh sách hãng liệt kê (danh sách không bị
cắt ở 50) hay probe 400/404 nhắc tới model thì chắc chắn không dùng được.

Hợp đồng cũ giữ nguyên: ok / model_ok / chat_detail không đổi ý nghĩa;
model_verdict chỉ xuất hiện khi có model_tested. Kaggle/RunPod không có
verdict. Mẫu fake session theo test_workers_muse.py (_RecordingSession):
route thiếu trả 404 và mọi lần gọi được ghi lại, nên "không gọi probe"
được chứng minh bằng calls chứ không bằng KeyError.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from poc.kaggle_worker.web import workers as wk
from poc.kaggle_worker.web.muse_sidecar import BASE_URL as MUSE_BASE

B = "https://api.example/v1"
KEY = "sk-fake-verdict"


class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._text = payload if isinstance(payload, str) else json.dumps(payload)

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingSession:
    """aiohttp-shaped stand-in: canned answers keyed by (method, exact URL);
    a route value that is an exception instance is raised, so timeout and
    network failures are scriptable; a missing route answers 404."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _respond(self, method, url):
        self.calls.append((method, url))
        answer = self.routes.get((method, url), (404, {"error": "no route"}))
        if isinstance(answer, BaseException):
            raise answer
        status, payload = answer
        return _FakeResponse(status, payload)

    def get(self, url, headers=None, timeout=None):
        return self._respond("GET", url)

    def post(self, url, headers=None, json=None, timeout=None):
        return self._respond("POST", url)


def _probe(routes, **body):
    session = _RecordingSession(routes)
    body.setdefault("type", "openai")
    body.setdefault("base_url", B)
    body.setdefault("api_key", KEY)
    return asyncio.run(wk.test_connection(body, session_factory=lambda: session)), session


def _listed(*ids):
    return (200, {"data": [{"id": m} for m in ids]})


_OK_CHAT = (200, {"choices": [{"message": {"content": "pong"}}],
                  "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


# ---------------------------------------------------------- (1) vắng mặt trong danh sách
def test_typed_model_absent_from_a_short_listing_is_unusable_without_a_probe():
    result, session = _probe(
        {("GET", B + "/models"): _listed("m1", "m2"),
         ("POST", B + "/chat/completions"): _OK_CHAT},
        models=["mX"])
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_tested"] == "mX" and result["model_verdict"] == "unusable"
    assert "không có trong danh sách" in result["chat_detail"]
    assert session.calls == [("GET", B + "/models")]  # chắc chắn rồi: không tốn probe


def test_typed_model_absent_from_an_empty_listing_is_unusable():
    result, session = _probe(
        {("GET", B + "/models"): (200, {"data": []}),
         ("POST", B + "/chat/completions"): (404, "no model")},
        models=["gpt-x"])
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_verdict"] == "unusable"
    assert "không có trong danh sách" in result["chat_detail"]
    assert session.calls == [("GET", B + "/models")]


# ---------------------------------------------------------- (2) probe 400/404 nhắc model
def test_probe_404_model_not_found_is_unusable():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"):
         (404, {"error": {"code": "model_not_found",
                          "message": "The model m1 does not exist"}})},
        models=["m1"])
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_verdict"] == "unusable"
    assert "404" in result["chat_detail"]


def test_probe_400_invalid_model_is_unusable():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"):
         (400, {"error": {"message": "Invalid model: m1"}})},
        models=["m1"])
    assert result["model_ok"] is False and result["model_verdict"] == "unusable"


def test_anthropic_probe_404_not_found_error_about_the_model_is_unusable():
    result, session = _probe(
        {("GET", "https://api.anthropic.com/v1/models"): _listed("claude-x"),
         ("POST", "https://api.anthropic.com/v1/messages"):
         (404, {"error": {"type": "not_found_error",
                          "message": "model: claude-x"}})},
        type="anthropic", base_url="https://api.anthropic.com", models=["claude-x"])
    assert result["model_ok"] is False and result["model_verdict"] == "unusable"
    assert ("POST", "https://api.anthropic.com/v1/messages") in session.calls


def test_probe_404_without_a_model_mention_is_inconclusive():
    # 404 vì sai đường dẫn (base URL lệch) không chứng minh model hỏng.
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"): (404, "Not Found")},
        models=["m1"])
    assert result["model_ok"] is False and result["model_verdict"] == "inconclusive"


def test_probe_400_without_a_model_mention_is_inconclusive():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"):
         (400, {"error": {"message": "max_tokens must be positive"}})},
        models=["m1"])
    assert result["model_ok"] is False and result["model_verdict"] == "inconclusive"


# ---------------------------------------------------------- (3)(4) chưa kết luận được
def test_probe_timeout_is_inconclusive():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"): asyncio.TimeoutError()},
        models=["m1"])
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_verdict"] == "inconclusive"
    assert "TimeoutError" in result["chat_detail"]


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_probe_auth_rate_limit_and_server_errors_are_inconclusive(status):
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"): (status, {"error": "boom"})},
        models=["m1"])
    assert result["model_ok"] is False and result["model_verdict"] == "inconclusive", status


# ---------------------------------------------------------- (5) probe 200
def test_probe_200_is_ok():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1", "m2"),
         ("POST", B + "/chat/completions"): _OK_CHAT},
        models=["m1"])
    assert result["ok"] is True and result["model_ok"] is True
    assert result["model_verdict"] == "ok" and result["usage_reported"] is True


def test_first_listed_model_probed_without_a_typed_model_is_ok():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"): _OK_CHAT})
    assert result["model_tested"] == "m1" and result["model_verdict"] == "ok"


# ---------------------------------------------------------- (7) danh sách bị cắt ở 50
def test_a_truncated_listing_never_condemns_an_absent_model_without_a_probe():
    many = [f"m{i}" for i in range(55)]
    result, session = _probe(
        {("GET", B + "/models"): _listed(*many),
         ("POST", B + "/chat/completions"): _OK_CHAT},
        models=["mX"])
    assert len(result["models"]) == 50  # danh sách bị cắt ở trần 50
    assert result["model_ok"] is True and result["model_verdict"] == "ok"
    assert ("POST", B + "/chat/completions") in session.calls  # vẫn probe để kết luận


def test_a_truncated_listing_with_a_model_404_probe_is_unusable():
    many = [f"m{i}" for i in range(55)]
    result, _ = _probe(
        {("GET", B + "/models"): _listed(*many),
         ("POST", B + "/chat/completions"):
         (404, {"error": {"code": "model_not_found"}})},
        models=["mX"])
    assert result["model_ok"] is False and result["model_verdict"] == "unusable"


# ---------------------------------------------------------- (6) Muse qua sidecar
def test_muse_typed_model_missing_from_the_sidecar_listing_is_unusable():
    result, session = _probe(
        {("GET", MUSE_BASE + "/models"): _listed("muse-wonder-1.0"),
         ("POST", MUSE_BASE + "/chat/completions"): _OK_CHAT},
        type="muse", base_url=MUSE_BASE, api_key="k" * 32,
        models=["muse-spark-1.3"])
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_tested"] == "muse-spark-1.3"
    assert result["model_verdict"] == "unusable"
    assert session.calls == [("GET", MUSE_BASE + "/models")]


def test_muse_probe_verdict_follows_the_probe():
    ok, _ = _probe(
        {("GET", MUSE_BASE + "/models"): _listed("muse-spark-1.3"),
         ("POST", MUSE_BASE + "/chat/completions"): _OK_CHAT},
        type="muse", base_url=MUSE_BASE, api_key="k" * 32,
        models=["muse-spark-1.3"])
    assert ok["model_ok"] is True and ok["model_verdict"] == "ok"
    down, _ = _probe(
        {("GET", MUSE_BASE + "/models"): _listed("muse-spark-1.3"),
         ("POST", MUSE_BASE + "/chat/completions"): (500, "boom")},
        type="muse", base_url=MUSE_BASE, api_key="k" * 32,
        models=["muse-spark-1.3"])
    assert down["model_ok"] is False and down["model_verdict"] == "inconclusive"


# ---------------------------------------------------------- biên hợp đồng
def test_no_model_tested_means_no_verdict():
    result, session = _probe({("GET", B + "/models"): (200, {"data": []})})
    assert result == {"ok": True, "detail": "kết nối được; 0 model", "models": []}
    assert session.calls == [("GET", B + "/models")]


def test_a_failed_listing_carries_no_verdict():
    result, _ = _probe({("GET", B + "/models"): (500, {"error": "boom"})},
                       models=["m1"])
    assert result["ok"] is False and "model_verdict" not in result


def test_an_unusable_probe_detail_never_echoes_the_key():
    result, _ = _probe(
        {("GET", B + "/models"): _listed("m1"),
         ("POST", B + "/chat/completions"):
         (404, {"error": {"code": "model_not_found",
                          "message": f"model m1 not found for key {KEY}"}})},
        models=["m1"])
    assert result["model_verdict"] == "unusable"
    assert KEY not in json.dumps(result) and "***" in result["chat_detail"]
