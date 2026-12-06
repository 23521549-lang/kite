"""Pha 3 (Việc 3, review độc lập mẫu form hãng): chữ tiếng Việt cứng còn sót
trong form worker phải đi qua i18n để bản EN không hiện tiếng Việt.

Ba chỗ lane này tìm thấy trên deploy thật (bundle Workers-*.js 04/12 chứa
nguyên văn): lỗi validate RunPod trong validate(), dòng "Worker token — chỉ
hiện một lần" ở màn hình đã-thêm, và dòng sửa Kaggle không-notebook. Test
ghim: WorkerForm.tsx dùng khóa t(), vi.ts giữ đúng câu tiếng Việt cũ,
en.ts có bản dịch, và không còn chuỗi cứng trong mã nguồn.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _form() -> str:
    return (ROOT / "web" / "src" / "pages" / "WorkerForm.tsx").read_text(encoding="utf-8")


def _vi() -> str:
    return (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")


def _en() -> str:
    return (ROOT / "web" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")


def test_runpod_validate_errors_go_through_i18n():
    form, vi, en = _form(), _vi(), _en()
    assert "setFormError(t('workers.form.error.runpod-key'))" in form
    assert "setFormError(t('workers.form.error.runpod-pod-id'))" in form
    assert "setFormError(t('workers.form.error.runpod-model-key'))" in form
    assert "setFormError('Máy RunPod" not in form
    assert "setFormError('Cần Pod ID.')" not in form
    assert "setFormError('Model server" not in form
    assert '"workers.form.error.runpod-key": "Máy RunPod cần RunPod API key (quyền pods:write)."' in vi
    assert '"workers.form.error.runpod-pod-id": "Cần Pod ID."' in vi
    assert '"workers.form.error.runpod-model-key": "Model server trên pod cần API key."' in vi
    assert '"workers.form.error.runpod-key": "A RunPod machine needs a RunPod API key (pods:write permission)."' in en
    assert '"workers.form.error.runpod-pod-id": "A Pod ID is required."' in en
    assert '"workers.form.error.runpod-model-key": "The model server on the pod needs an API key."' in en


def test_added_token_once_line_goes_through_i18n():
    form, vi, en = _form(), _vi(), _en()
    assert "t('workers.form.added-token-once')" in form
    assert "Worker token — chỉ hiện một lần, dán vào Kaggle" not in form
    assert '"workers.form.added-token-once": "Worker token — chỉ hiện một lần, dán vào Kaggle Secrets tên KITE_WORKER_TOKEN:"' in vi
    assert '"workers.form.added-token-once": "Worker token — shown only once; paste it into Kaggle Secrets as KITE_WORKER_TOKEN:"' in en


def test_kaggle_no_notebook_line_goes_through_i18n():
    form, vi, en = _form(), _vi(), _en()
    assert "t('workers.form.kaggle.no-notebook')" in form
    assert "Worker Kaggle này không có notebook tự bật" not in form
    assert '"workers.form.kaggle.no-notebook": "Worker Kaggle này không có notebook tự bật (không có kernel) — cấu hình kernel ở đây chưa hỗ trợ."' in vi
    assert '"workers.form.kaggle.no-notebook": "This Kaggle worker has no auto-start notebook (no kernel) — configuring a kernel here is not supported yet."' in en
