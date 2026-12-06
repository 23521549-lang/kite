// Hạn chờ phía FE cho lượt gọi API (Pha 3 Việc 4): máy chủ treo (nhận
// kết nối nhưng không trả lời — tunnel chết giữa chừng, máy đói CPU) mà
// fetch không có hạn thì skeleton treo vô hạn và single-flight của
// useLoad chặn cả các vòng poll sau (cùng cơ chế đã sửa riêng cho
// /api/chat/info ở Pha 3 Việc 1-A, nay áp cho mọi GET). Thuần, không
// import gì lúc chạy: api.ts ghép signal ở đây vào fetch, test node
// khóa hợp đồng trong web/tests/fetch-timeout.test.ts.

/** Hạn chờ mặc định cho GET (đọc, idempotent): quá hạn thì fetch reject
 * như lỗi mạng — trang hiện lỗi + nút thử lại, poll vòng sau chạy tiếp.
 * 30s rộng hơn mọi lượt đọc bình thường (máy chủ tự giới hạn các lượt
 * gọi con ở vài giây); chat/info giữ hạn riêng 15s qua signal người gọi. */
export const GET_TIMEOUT_MS = 30_000

/** GET có hạn chờ; mutation (POST/PUT/PATCH/DELETE) không đặt hạn phía
 * FE: hủy một mutation đang chạy dở ở máy chủ rồi thử lại có thể nhân
 * đôi tác dụng (tạo worker, chạy bench…) — nút busy + lỗi máy chủ là
 * đường xử lý của mutation, không phải timeout đọc. */
export function timeoutForMethod(method: string): number | null {
  return method.toUpperCase() === 'GET' ? GET_TIMEOUT_MS : null
}

/** Ghép signal của người gọi với hạn chờ: tín hiệu nào hủy trước thắng.
 * Không hạn (mutation) → giữ nguyên signal người gọi. AbortSignal.any
 * có ở mọi trình duyệt đích hiện tại; thiếu nó thì ghép tay bằng
 * AbortController (chuyển tiếp lý do hủy của phía hủy trước). */
export function combineTimeoutSignal(
  caller: AbortSignal | undefined,
  timeoutMs: number | null,
): AbortSignal | undefined {
  if (timeoutMs == null) return caller
  const timeoutSignal = AbortSignal.timeout(timeoutMs)
  if (!caller) return timeoutSignal
  const anyFn = (AbortSignal as { any?: (signals: AbortSignal[]) => AbortSignal }).any
  if (typeof anyFn === 'function') return anyFn([caller, timeoutSignal])
  const controller = new AbortController()
  const forward = (source: AbortSignal) => () => controller.abort(source.reason)
  if (caller.aborted) controller.abort(caller.reason)
  else caller.addEventListener('abort', forward(caller), { once: true })
  if (timeoutSignal.aborted) controller.abort(timeoutSignal.reason)
  else timeoutSignal.addEventListener('abort', forward(timeoutSignal), { once: true })
  return controller.signal
}
