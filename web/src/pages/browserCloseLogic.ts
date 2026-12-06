// Phân loại mã đóng WebSocket màn hình trình duyệt (thuần logic, không import
// gì lúc chạy để test bằng `node --test` như kaggleMintLogic.ts).
//
// Hợp đồng mã đóng với back end (poc/kaggle_worker/web/app.py, browser_screen):
// - 4401: hết phiên đăng nhập Kite — không tự nối lại, luồng đăng nhập xử lý.
// - 4403: phiên đã đổi địa chỉ IP hoặc trình duyệt — BE đóng để trang đưa chủ
//   đi xác thực lại (mật khẩu + mã 2FA); nối lại bằng phiên cũ vẫn bị đóng
//   4403 nên tuyệt đối không tự thử lại, và không kiểm chứng bằng trạng thái
//   (đọc trạng thái vẫn qua được trên phiên lệch nên sẽ kết luận sai là
//   "đang nối lại").
// - 4503: gateway trả lời, trình duyệt chưa khởi động — BE đã phân biệt sẵn.
// - Còn lại (4502, 1006, 1011…): chưa đủ căn cứ kết luận gateway lỗi, phải
//   kiểm chứng bằng trạng thái thật trước khi báo.

export type CloseAction = 'session-over' | 'reauth' | 'not-started' | 'probe'

export function closeCodeAction(code: number): CloseAction {
  if (code === 4401) return 'session-over'
  if (code === 4403) return 'reauth'
  if (code === 4503) return 'not-started'
  return 'probe'
}

/** Sau mã đóng này client có tự nối lại theo vòng lùi dần hay không. */
export function retriesAfterClose(code: number): boolean {
  const action = closeCodeAction(code)
  return action === 'probe' || action === 'not-started'
}
