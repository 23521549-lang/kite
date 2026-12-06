// Pure-logic tests for how a test_connection result is presented
// (Pha 3 Viec 3-B attack findings).
//
// Run: `node --test web/tests/test-result.test.ts` from the worktree root
// (Node >= 22; testResultLogic.ts imports nothing at runtime, so Node's
// native type-stripping imports the .ts source directly — same pattern as
// worker-form-validation.test.ts).
//
// Rules locked here:
// - A result only counts as success when the backend said ok === true AND
//   the probed model answered (or no model was probed). ok === true with
//   model_ok === false (sidecar lists models but the typed model is not
//   among them, or the chat probe failed) is a warning, never a plain
//   success — the backend contract keeps ok:true there (owner decision
//   pending), so the form must not present it as fake success.
// - A failure without a readable detail (non-JSON body, missing detail)
//   must still show a real sentence: testResultDetail returns null and the
//   form falls back to its i18n "unreadable result" line instead of an
//   empty red box.
// - Editing a field that changes what was tested (model, gateway, API
//   key) invalidates the shown result; editing label/cap does not.
// - Model verdict (owner decision 05/12): the backend classifies the
//   probed model as ok / unusable / inconclusive (model_verdict, next to
//   model_tested/model_ok/chat_detail). unusable = proven unusable (the
//   model is not served by the account, or the provider rejected the
//   chat call for a model-side reason) — the form shows a red alert and
//   blocks saving until a probed field changes (which clears the
//   result). inconclusive = the probe could not decide (timeout, 5xx,
//   rate limit) — yellow warning, saving stays allowed. A backend
//   without model_verdict falls back to the old reading: model_ok false
//   is inconclusive (the old yellow), model_ok true is ok.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  modelVerdict,
  saveBlockedByTest,
  shouldClearTestResult,
  testResultDetail,
  testResultTone,
} from '../src/pages/testResultLogic.ts'

describe('tông kết quả thử kết nối', () => {
  it('ok thật + model trả lời được thì thành công', () => {
    assert.equal(testResultTone({ ok: true, model_tested: 'muse-spark-1.3', model_ok: true }), 'ok')
    assert.equal(testResultTone({ ok: true, detail: 'kết nối được; 2 model' }), 'ok')
  })

  it('ok nhưng model không trả lời được thì cảnh báo, không phải thành công trơn', () => {
    assert.equal(
      testResultTone({ ok: true, model_tested: 'muse-wonder-1.0', model_ok: false }),
      'warn',
    )
  })

  it('ok:false thì lỗi', () => {
    assert.equal(testResultTone({ ok: false, detail: 'key sai' }), 'fail')
  })

  it('kết quả không phải object / ok không phải true thì lỗi, không giả thành công', () => {
    assert.equal(testResultTone('<html>proxy error</html>'), 'fail')
    assert.equal(testResultTone(null), 'fail')
    assert.equal(testResultTone(undefined), 'fail')
    assert.equal(testResultTone({}), 'fail')
    assert.equal(testResultTone({ ok: 'true' }), 'fail')
    assert.equal(testResultTone({ ok: 1 }), 'fail')
  })
})

describe('phán quyết model (model_verdict)', () => {
  it('đọc đúng ba giá trị của backend mới', () => {
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: true, model_verdict: 'ok' }), 'ok')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'unusable' }), 'unusable')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'inconclusive' }), 'inconclusive')
  })

  it('model_verdict mới thắng model_ok cũ khi hai trường lệch nhau', () => {
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: true, model_verdict: 'unusable' }), 'unusable')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'ok' }), 'ok')
  })

  it('backend cũ không có model_verdict thì suy luận từ model_ok', () => {
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: false }), 'inconclusive')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: true }), 'ok')
  })

  it('model_verdict lạ thì suy luận từ model_ok, không có model_ok thì null', () => {
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'weird' }), 'inconclusive')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_ok: true, model_verdict: 42 }), 'ok')
    assert.equal(modelVerdict({ ok: true, model_tested: 'm', model_verdict: 'weird' }), null)
  })

  it('không có model_tested / kết quả không đọc được thì null', () => {
    assert.equal(modelVerdict({ ok: true, detail: 'kết nối được; 2 model' }), null)
    assert.equal(modelVerdict({ ok: true, model_verdict: 'unusable' }), null)
    assert.equal(modelVerdict({ ok: true, model_tested: '', model_ok: false, model_verdict: 'unusable' }), null)
    assert.equal(modelVerdict({ ok: true, model_tested: 'm' }), null)
    assert.equal(modelVerdict('<html>proxy error</html>'), null)
    assert.equal(modelVerdict(null), null)
    assert.equal(modelVerdict(undefined), null)
  })
})

describe('tông theo phán quyết model', () => {
  it('unusable thì đỏ kể cả khi ok:true', () => {
    assert.equal(testResultTone({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'unusable' }), 'fail')
  })

  it('inconclusive thì vàng, ok thì xanh', () => {
    assert.equal(testResultTone({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'inconclusive' }), 'warn')
    assert.equal(testResultTone({ ok: true, model_tested: 'm', model_ok: true, model_verdict: 'ok' }), 'ok')
  })

  it('ok:false vẫn đỏ kể cả khi kèm verdict', () => {
    assert.equal(testResultTone({ ok: false, model_tested: 'm', model_ok: false, model_verdict: 'ok' }), 'fail')
  })
})

describe('khóa lưu theo phán quyết model', () => {
  it('chỉ unusable mới khóa lưu', () => {
    assert.equal(saveBlockedByTest({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'unusable' }), true)
    assert.equal(saveBlockedByTest({ ok: false, model_tested: 'm', model_ok: false, model_verdict: 'unusable' }), true)
  })

  it('inconclusive, ok, backend cũ và lỗi kết nối thường đều cho lưu', () => {
    assert.equal(saveBlockedByTest({ ok: true, model_tested: 'm', model_ok: false, model_verdict: 'inconclusive' }), false)
    assert.equal(saveBlockedByTest({ ok: true, model_tested: 'm', model_ok: true, model_verdict: 'ok' }), false)
    // Backend cũ: model_ok:false là inconclusive (vàng cũ) — cho lưu.
    assert.equal(saveBlockedByTest({ ok: true, model_tested: 'm', model_ok: false }), false)
    // Lỗi kết nối không kèm phán quyết model: hành vi cũ, không khóa lưu.
    assert.equal(saveBlockedByTest({ ok: false, detail: 'key sai' }), false)
    assert.equal(saveBlockedByTest({ ok: true, detail: 'kết nối được; 2 model' }), false)
  })

  it('kết quả bị xóa (sửa trường đã probe) thì mở khóa tự nhiên', () => {
    assert.equal(saveBlockedByTest(null), false)
    assert.equal(saveBlockedByTest(undefined), false)
    assert.equal(saveBlockedByTest('<html>proxy error</html>'), false)
    assert.equal(shouldClearTestResult('model'), true)
  })
})

describe('chi tiết kết quả thử kết nối', () => {
  it('có detail chữ thì hiện đúng detail của máy chủ', () => {
    assert.equal(testResultDetail({ ok: false, detail: 'key sai: sidecar từ chối khóa' }), 'key sai: sidecar từ chối khóa')
    assert.equal(testResultDetail({ ok: true, detail: 'kết nối được; 2 model' }), 'kết nối được; 2 model')
  })

  it('thiếu detail / detail rỗng / không phải object thì null để form hiện câu dự phòng', () => {
    assert.equal(testResultDetail({ ok: false }), null)
    assert.equal(testResultDetail({ ok: false, detail: '' }), null)
    assert.equal(testResultDetail({ ok: false, detail: '   ' }), null)
    assert.equal(testResultDetail({ ok: false, detail: 502 }), null)
    assert.equal(testResultDetail('<html>proxy error</html>'), null)
    assert.equal(testResultDetail(null), null)
  })
})

describe('kết quả cũ hết hiệu lực khi sửa trường đã thử', () => {
  it('sửa model/gateway/API key thì xóa kết quả đang hiện', () => {
    assert.equal(shouldClearTestResult('model'), true)
    assert.equal(shouldClearTestResult('gateway'), true)
    assert.equal(shouldClearTestResult('api_key'), true)
  })

  it('sửa trường mà nút kiểm của Kaggle/RunPod probe thì xóa kết quả', () => {
    assert.equal(shouldClearTestResult('kernel'), true)
    assert.equal(shouldClearTestResult('kaggle_api_token'), true)
    assert.equal(shouldClearTestResult('runpod_api_key'), true)
    assert.equal(shouldClearTestResult('pod_id'), true)
    assert.equal(shouldClearTestResult('port'), true)
  })

  it('sửa trần/tên/trường khác thì giữ kết quả (không đổi thứ đã thử)', () => {
    assert.equal(shouldClearTestResult('cap'), false)
    assert.equal(shouldClearTestResult('label'), false)
    assert.equal(shouldClearTestResult('price_hour'), false)
    assert.equal(shouldClearTestResult('idle_minutes'), false)
    assert.equal(shouldClearTestResult('gpu_hours'), false)
    assert.equal(shouldClearTestResult('via'), false)
  })
})
