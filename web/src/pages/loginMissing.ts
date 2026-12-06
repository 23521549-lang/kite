// Luật UI 4 (nút khóa kèm lý do) cho trang Đăng nhập: danh sách ô bắt
// buộc còn thiếu theo trạng thái điền hiện tại. Login.tsx dùng danh sách
// này cho cả điều kiện khóa nút gửi lẫn title nêu lý do khóa, nên hai
// thứ không bao giờ lệch nhau. Nhãn ô do caller đưa vào (đã dịch qua t())
// để hàm thuần này không phụ thuộc ngôn ngữ giao diện.

export type LoginMissingLabels = {
  username: string
  password: string
  code: string
}

export function missingLoginFields(
  args: { username: string; password: string; codeOk: boolean },
  labels: LoginMissingLabels,
): string[] {
  const missing: string[] = []
  if (!args.username.trim()) missing.push(labels.username)
  if (!args.password) missing.push(labels.password)
  if (!args.codeOk) missing.push(labels.code)
  return missing
}
