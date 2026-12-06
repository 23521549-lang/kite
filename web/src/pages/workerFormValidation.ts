// Logic kiểm tra trường của form worker — thuần, không React, không
// fetch, để kiểm bằng `node --test web/tests/worker-form-validation.test.ts`
// (cùng mẫu với metaLoginLogic.ts). WorkerForm.tsx gọi các hàm này khi
// bấm Thử kết nối / Tạo worker / Cập nhật và hiện lỗi ngay tại trường
// sai; mỗi hàm trả mã lỗi (hoặc null khi hợp lệ), form ánh xạ mã sang
// khóa i18n workers.form.error.* / workers.muse.error.*.
//
// Luật khớp với backend (poc/kaggle_worker/web/workers.py):
// - Tên hiển thị: bắt buộc khi tạo, tối đa 100 ký tự, và phải slugify
//   được thành id khớp ^[a-z][a-z0-9-]{1,62}$ (SLUG_RE ở WorkerForm).
// - Model: bắt buộc cho API/RunPod/Muse; Muse chỉ nhận bản Standard
//   (MUSE_MODELS) — bản -contributor bị backend từ chối.
// - Gateway Muse: phải là địa chỉ sidecar CLIProxyAPI trên máy này
//   (MUSE_BASE_URL); backend từ chối địa chỉ khác.
// - Trần chi: backend lưu nguyên giá trị nhận được (kể cả âm) nên FE là
//   nơi chặn số âm / không phải số; để trống = không đặt trần.
// - Khóa sidecar: để trống thì Kite tự sinh; có khóa thì tối thiểu 24
//   ký tự (backend từ chối ngắn hơn).

export type NameErrorCode = 'required' | 'slug'
export type EditNameErrorCode = 'required' | 'max'
export type ModelErrorCode = 'required' | 'muse-standard'
export type GatewayErrorCode = 'required' | 'format' | 'sidecar'
export type CapErrorCode = 'invalid'
export type MuseKeyErrorCode = 'too-short' | 'control-chars'
export type IdleErrorCode = 'range'
export type PortErrorCode = 'range'
export type KaggleKernelErrorCode = 'required' | 'format'

/** Mẫu id kỹ thuật — giữ đồng bộ với SLUG_RE trong WorkerForm.tsx và
 * _ID trong workers.py (test_worker_page.py ghim hai mẫu này khớp nhau). */
const SLUG_RE = /^[a-z][a-z0-9-]{1,62}$/

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/** Tên hiển thị lúc tạo mới: trống/quá 100 ký tự → 'required'; slug
 * không khớp mẫu id → 'slug'. Slug do WorkerForm tính bằng slugifyLabel
 * rồi truyền vào (hàm slugify ở lại WorkerForm vì test phía Python ghim
 * SLUG_RE tại đó). */
export function nameErrorCode(label: string, slug: string): NameErrorCode | null {
  const name = label.trim()
  // Đếm theo code point như backend (len() của Python), không theo đơn vị
  // UTF-16: 60 emoji là 60 ký tự, không phải 120.
  if (!name || [...name].length > 100) return 'required'
  if (!SLUG_RE.test(slug)) return 'slug'
  return null
}

/** Tên hiển thị lúc sửa: quá 100 ký tự → 'max'; xóa trắng một tên đang
 * có → 'required' (trường đánh dấu bắt buộc, không gửi được). Worker
 * chưa từng có tên (giao diện hiện id thay tên) thì để trống vẫn sửa
 * được các trường khác — chặn ở đây sẽ khóa cứng worker không tên. */
export function editNameErrorCode(label: string, currentLabel: string | null | undefined): EditNameErrorCode | null {
  const name = label.trim()
  if ([...name].length > 100) return 'max'
  if (!name && asText(currentLabel)) return 'required'
  return null
}

/** Model: trống → 'required'; Muse mà không thuộc danh sách Standard
 * → 'muse-standard'. */
export function modelErrorCode(model: unknown, isMuse: boolean, museModels: readonly string[]): ModelErrorCode | null {
  const value = asText(model)
  if (!value) return 'required'
  if (isMuse && !museModels.includes(value)) return 'muse-standard'
  return null
}

/** Địa chỉ gateway của worker Muse: trống → 'required'; không đọc
 * được thành URL http(s) → 'format'; URL hợp lệ nhưng khác địa chỉ
 * sidecar (so sau khi cắt khoảng trắng và dấu / cuối, như backend)
 * → 'sidecar'. */
export function gatewayErrorCode(gateway: unknown, sidecarBaseUrl: string): GatewayErrorCode | null {
  const value = asText(gateway)
  if (!value) return 'required'
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return 'format'
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return 'format'
  if (value.replace(/\/+$/, '') !== sidecarBaseUrl) return 'sidecar'
  return null
}

/** Trần chi tiêu: trống/null = không đặt trần (hợp lệ); số âm, chữ,
 * NaN hay vô cực → 'invalid'. Ô nhập là NumberInput nên chữ thường
 * không gõ vào được, nhưng giá trị dán vào/chuyển qua vẫn có thể là
 * chuỗi — kiểm cả hai dạng. */
export function capErrorCode(cap: unknown): CapErrorCode | null {
  if (cap === null || cap === undefined) return null
  if (typeof cap === 'string' && !cap.trim()) return null
  // Chỉ số và chuỗi số mới là trần: Number([]) = 0, Number(true) = 1 là ép
  // kiểu lặng lẽ, không phải giá trị chủ đã nhập.
  if (typeof cap !== 'number' && typeof cap !== 'string') return 'invalid'
  const value = typeof cap === 'number' ? cap : Number(cap)
  if (!Number.isFinite(value) || value < 0) return 'invalid'
  return null
}

/** Trần chi đã qua kiểm tra, đưa về số (hoặc null khi không đặt trần)
 * để gửi lên backend đúng kiểu. Giá trị không hợp lệ (âm, không hữu hạn,
 * kiểu lạ) cũng về null — normalizeCap không bao giờ phát một trần sai
 * ngay cả khi nơi gọi quên kiểm tra capErrorCode trước. */
export function normalizeCap(cap: unknown): number | null {
  if (capErrorCode(cap)) return null
  if (cap === null || cap === undefined) return null
  if (typeof cap === 'string' && !cap.trim()) return null
  const value = typeof cap === 'number' ? cap : Number(cap)
  return Number.isFinite(value) ? value : null
}

/** Khóa sidecar Muse: trống hợp lệ (Kite tự sinh khi tạo worker);
 * có khóa mà ngắn hơn 24 ký tự → 'too-short' (backend từ chối); khóa
 * chứa ký tự điều khiển (vd xuống dòng ở giữa) → 'control-chars' vì
 * khóa như vậy không gửi được qua HTTP header (backend từ chối lúc ghi). */
export function museKeyErrorCode(apiKey: unknown): MuseKeyErrorCode | null {
  const value = asText(apiKey)
  if (!value) return null
  if (/[\u0000-\u001f\u007f]/.test(value)) return 'control-chars'
  if (value.length < 24) return 'too-short'
  return null
}

/** Số nguyên trong khoảng đóng [min, max] — dạng chuỗi số cũng nhận như
 * backend (_int_field); thập phân/chữ/NaN/kiểu lạ đều lỗi. */
function intInRange(value: unknown, min: number, max: number): boolean {
  if (typeof value !== 'number' && typeof value !== 'string') return false
  if (typeof value === 'string' && !value.trim()) return false
  const number = typeof value === 'number' ? value : Number(value)
  return Number.isInteger(number) && number >= min && number <= max
}

/** Tự tắt sau (phút) của Kaggle/RunPod: backend bắt 5–720 (config.py).
 * Form luôn gửi idle (mặc định 30) nên trống cũng là lỗi — ô NumberInput
 * để trống gửi null và backend từ chối bằng thông báo cấu hình. */
export function idleErrorCode(idle: unknown): IdleErrorCode | null {
  return intInRange(idle, 5, 720) ? null : 'range'
}

/** Cổng model server trên pod: backend bắt 1–65535 (config.py). */
export function portErrorCode(port: unknown): PortErrorCode | null {
  return intInRange(port, 1, 65535) ? null : 'range'
}

/** Mẫu kernel backend (_KERNEL trong config.py): giữ đồng bộ hai nơi. */
const KERNEL_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\/[a-z0-9][a-z0-9-]{0,99}$/

/** Kernel Kaggle ở form có launch (tạo Bước 2 + sửa worker có kernel):
 * trống → 'required'; sai dạng <user>/<slug> → 'format'. Trước đây form
 * sửa không kiểm kernel nên xóa trắng kernel chỉ nhận toast lỗi cấu hình
 * của backend ("providers[i].launch.kernel must be…") thay vì báo ngay
 * tại form. */
export function kaggleKernelErrorCode(kernel: unknown): KaggleKernelErrorCode | null {
  const value = asText(kernel)
  if (!value) return 'required'
  if (!KERNEL_RE.test(value)) return 'format'
  return null
}
