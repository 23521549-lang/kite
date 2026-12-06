// Logic thuần của cách hiện kết quả Thử kết nối — không React, không
// fetch, để kiểm bằng `node --test web/tests/test-result.test.ts` (cùng
// mẫu workerFormValidation.ts). WorkerForm.tsx (TestResult + runTest)
// gọi các hàm này; chữ hiện cho người dùng nằm ở i18n workers.form.test-*.
//
// Luật (Pha 3 Việc 3-B, phán quyết model theo quyết Thuận 05/12):
// - Chỉ ok === true mới có thể là thành công/cảnh báo. Backend giữ
//   ok:true khi liệt kê model được nhưng model đã gõ không trả lời được
//   (model_ok:false — hợp đồng _chat_probe), nên form không hiện thành
//   công xanh trơn: kết nối được nhưng model chưa dùng được, không giả
//   thành công.
// - Phán quyết model (model_verdict của backend, kèm model_tested/
//   model_ok/chat_detail): 'unusable' là model đã chứng minh không dùng
//   được (tài khoản không có model đó, hoặc nhà cung cấp từ chối lần
//   gọi vì lý do phía model) — form hiện đỏ và khóa nút lưu tới khi
//   sửa một trường đã probe (kết quả bị xóa, khóa tự mở). 'inconclusive'
//   là lần thử chưa kết luận được (timeout, 5xx, giới hạn tần suất) —
//   cảnh báo vàng, vẫn cho lưu. 'ok' là model trả lời được.
// - Backend cũ không có model_verdict thì suy luận tương thích ngược
//   từ model_ok: false → 'inconclusive' (vàng cũ), true → 'ok'.
// - Kết quả lỗi mà không có detail đọc được (máy chủ/proxy trả không
//   phải JSON, detail thiếu) thì detail là null và form hiện câu dự
//   phòng i18n — không để hộp đỏ trống trơn.
// - Sửa một trường mà lần thử vừa rồi đã probe (model, gateway, API
//   key, kernel/token Kaggle, key/pod/cổng RunPod) thì kết quả đang
//   hiện hết hiệu lực và bị xóa; sửa tên/trần/giá không đổi thứ đã thử
//   nên kết quả giữ nguyên.

export type TestResultTone = 'ok' | 'warn' | 'fail'

export type ModelVerdict = 'ok' | 'unusable' | 'inconclusive'

function asRecord(test: unknown): Record<string, unknown> | null {
  return test && typeof test === 'object' ? (test as Record<string, unknown>) : null
}

/** Phán quyết về model đã probe: 'ok' trả lời được, 'unusable' đã
 * chứng minh không dùng được, 'inconclusive' lần thử chưa kết luận
 * được. null khi không có model nào bị probe (không có model_tested)
 * hoặc kết quả không đọc được phán quyết. Backend mới gửi
 * model_verdict và trường đó thắng model_ok cũ; backend cũ (hoặc
 * model_verdict lạ) suy luận từ model_ok: false → 'inconclusive',
 * true → 'ok'. */
export function modelVerdict(test: unknown): ModelVerdict | null {
  const rec = asRecord(test)
  if (!rec || !rec.model_tested) return null
  const verdict = rec.model_verdict
  if (verdict === 'ok' || verdict === 'unusable' || verdict === 'inconclusive') return verdict
  if (rec.model_ok === false) return 'inconclusive'
  if (rec.model_ok === true) return 'ok'
  return null
}

/** Nút lưu có bị khóa bởi kết quả thử kết nối đang hiện không: chỉ
 * khi phán quyết là 'unusable'. Kết quả bị xóa (sửa trường đã probe,
 * shouldClearTestResult) thì test là null và khóa tự mở; lỗi kết nối
 * thường không kèm phán quyết model thì không khóa (hành vi cũ). */
export function saveBlockedByTest(test: unknown): boolean {
  return modelVerdict(test) === 'unusable'
}

/** Tông hiện của kết quả thử kết nối: 'ok' thành công, 'warn' kết nối
 * được nhưng lần thử model chưa kết luận được, 'fail' không kết nối
 * được hoặc model đã chứng minh không dùng được (kể cả kết quả không
 * đọc được — không bao giờ giả thành công). */
export function testResultTone(test: unknown): TestResultTone {
  const rec = asRecord(test)
  if (!rec || rec.ok !== true) return 'fail'
  const verdict = modelVerdict(rec)
  if (verdict === 'unusable') return 'fail'
  if (verdict === 'inconclusive') return 'warn'
  return 'ok'
}

/** Câu chi tiết của máy chủ trong kết quả, hoặc null khi không có câu
 * đọc được (form hiện câu dự phòng i18n cho tông 'fail'). */
export function testResultDetail(test: unknown): string | null {
  const rec = asRecord(test)
  const detail = rec?.detail
  return typeof detail === 'string' && detail.trim() ? detail : null
}

/** Trường vừa sửa có làm kết quả thử kết nối đang hiện hết hiệu lực
 * không: đúng với mọi trường mà nút kiểm probe (địa chỉ, key, model,
 * notebook/token Kaggle, pod RunPod). */
const TESTED_FIELDS = new Set([
  'model',
  'gateway',
  'api_key',
  'kernel',
  'kaggle_api_token',
  'runpod_api_key',
  'pod_id',
  'port',
])

export function shouldClearTestResult(field: string): boolean {
  return TESTED_FIELDS.has(field)
}
