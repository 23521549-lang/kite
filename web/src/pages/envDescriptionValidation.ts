// Logic kiểm tra độ dài mô tả môi trường — thuần, không React, không
// fetch, để kiểm bằng `node --test web/tests/env-description-validation.test.ts`
// (cùng mẫu với workerFormValidation.ts).
//
// Backend chặn mô tả quá 2000 ký tự (EnvPatchIn.description,
// environments_api.py). Ba ô mô tả trước đây mang maxLength={2000}:
// dán mô tả dài hơn bị trình duyệt cắt lặng phần vượt và bản đã cắt được
// lưu mà không ai biết. Nay validation tại trường báo lỗi kèm số ký tự
// hiện tại và nút Lưu/Tạo khóa khi quá trần — 0 request gửi đi.
//
// Đếm theo code point như len() của Python, không theo đơn vị UTF-16
// như maxlength của HTML: 1001 emoji là 1001 ký tự hợp lệ với backend,
// không phải 2002.

/** Trần mô tả — giữ khớp Field(max_length=2000) ở environments_api.py. */
export const ENV_DESCRIPTION_MAX = 2000

export type EnvDescriptionErrorCode = 'max'

/** Số ký tự theo code point (như backend đếm). */
export function envDescriptionLength(value: string): number {
  return [...value].length
}

/** Mô tả quá trần → 'max'; còn lại (kể cả rỗng) hợp lệ. Nơi gọi truyền
 * đúng chuỗi sẽ gửi lên backend: modal Tạo gửi bản đã trim, hai bề mặt
 * sửa gửi nguyên văn. */
export function envDescriptionErrorCode(value: string): EnvDescriptionErrorCode | null {
  return envDescriptionLength(value) > ENV_DESCRIPTION_MAX ? 'max' : null
}
