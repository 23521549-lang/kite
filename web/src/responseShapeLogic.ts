// Chốt hình dạng dữ liệu API (Pha 3 Việc 4): máy chủ/proxy trả 200
// nhưng sai định dạng (trang lỗi HTML của tunnel, JSON thiếu trường)
// từng bị nuốt thành trạng thái trống ("Chưa có môi trường nào") hoặc
// làm sập render vào error boundary chung chung. Bộ nạp chính kiểm
// trường bắt buộc ở đây: sai hình dạng thì ném lỗi đánh dấu, giao diện
// hiện "Máy chủ trả dữ liệu không đúng định dạng" + nút thử lại qua
// đường lỗi tải như mọi lỗi khác. Thuần, không import gì lúc chạy:
// util.displayErrorText dịch dấu lỗi sang câu theo ngôn ngữ.

/** Dấu lỗi sai định dạng: thông điệp Error mang đúng chuỗi này,
 * displayErrorText nhận diện và hiện common.bad-response. */
export const BAD_RESPONSE_MARKER = 'kite-bad-response'

export function badResponseError(): Error {
  return new Error(BAD_RESPONSE_MARKER)
}

export function isBadResponseError(message: string): boolean {
  return message.trim() === BAD_RESPONSE_MARKER
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return value != null && typeof value === 'object' && !Array.isArray(value)
}

/** Object bắt buộc: null/mảng/giá trị nguyên thủy đều là sai định dạng. */
export function requireRecord(value: unknown): Record<string, unknown> {
  if (!isRecord(value)) throw badResponseError()
  return value
}

/** Trường mảng bắt buộc của một object trả về. */
export function requireArrayField(data: unknown, field: string): unknown[] {
  const record = requireRecord(data)
  const value = record[field]
  if (!Array.isArray(value)) throw badResponseError()
  return value
}

/** Danh sách chấp nhận cả mảng trần lẫn object bọc trường (hai dạng
 * máy chủ từng trả): dạng nào cũng phải là mảng thật, thiếu trường
 * không còn lặng lẽ thành danh sách trống. */
export function requireArrayOrField(data: unknown, field: string): unknown[] {
  if (Array.isArray(data)) return data
  return requireArrayField(data, field)
}

/** Trường object bắt buộc (vd khối spend của Tổng quan). */
export function requireRecordField(data: unknown, field: string): Record<string, unknown> {
  const record = requireRecord(data)
  const value = record[field]
  if (!isRecord(value)) throw badResponseError()
  return value
}

/** Trường số hữu hạn bắt buộc (số liệu thẻ Tổng quan). */
export function requireNumberField(data: unknown, field: string): number {
  const record = requireRecord(data)
  const value = record[field]
  if (typeof value !== 'number' || !Number.isFinite(value)) throw badResponseError()
  return value
}

/** Trường boolean bắt buộc (trạng thái 2FA/thông báo của Cài đặt):
 * thiếu trường không được lặng lẽ thành "tắt". */
export function requireBooleanField(data: unknown, field: string): boolean {
  const record = requireRecord(data)
  const value = record[field]
  if (typeof value !== 'boolean') throw badResponseError()
  return value
}
