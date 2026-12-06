// Logic thử lại của cổng đăng nhập (loadMe) — thuần, không import gì
// lúc chạy để test node nạp trực tiếp (web/tests/auth-retry.test.ts).
// store.ts gọi các hàm này với fetchMe thật; quyết định "lỗi này có
// phải lỗi phiên không" nằm ở đây để khóa bằng test.

/** Số lần thử lại + nhịp chờ khi /api/auth/me hỏng thoáng qua: tunnel
 * rớt hay máy chủ chập chờn từng đẩy chủ về form đăng nhập ngay; nay
 * chờ thêm vài giây ở skeleton thay vì kết luận sai về phiên. */
export const LOAD_ME_RETRIES = 3
export const LOAD_ME_BACKOFF_MS = [1000, 2000, 4000]

/** Hạn chờ một lượt /api/auth/me (Pha 3 Việc 4): máy chủ treo mà fetch
 * không hạn thì vòng thử lại không bao giờ tiến — boot skeleton treo
 * vô hạn. 10s/lượt: hết hạn tính là lỗi thử-lại-được như rớt kết nối. */
export const LOAD_ME_TIMEOUT_MS = 10_000

/** Lỗi thử-lại-được: fetch tự ném (rớt kết nối, hết hạn chờ — máy chủ
 * chưa trả lời nên không nói gì về phiên) hoặc máy chủ trả 5xx. Lỗi có
 * mã trạng thái số khác (401 gồm cả) là câu trả lời về phiên. Nhận
 * diện theo thuộc tính `status` số (ApiError của api.ts mang nó) để
 * module thuần không phải import api.ts. */
export function isRetryableLoadMeError(e: unknown): boolean {
  if (e != null && typeof e === 'object' && 'status' in e) {
    const status = (e as { status: unknown }).status
    if (typeof status === 'number') return status >= 500
  }
  return true
}

export type LoadMeOutcome<T> = {
  me: T | null
  /** Hết lượt thử lại vì lỗi thử-lại-được (máy chủ không trả lời được):
   * phiên có thể vẫn còn — giao diện hiện thẻ lỗi kết nối + nút thử
   * lại thay vì form đăng nhập (Pha 3 Việc 4). */
  retryableExhausted: boolean
}

/** Vòng thử lại thuần sau loadMe: fetchMe tới khi thành công; trả null
 * khi lỗi không thử-lại-được, hoặc sau `retries` lần thử lại. */
export async function loadMeWithRetryOutcome<T>(
  fetchMe: () => Promise<T>,
  sleep: (ms: number) => Promise<void>,
  retries: number = LOAD_ME_RETRIES,
): Promise<LoadMeOutcome<T>> {
  for (let attempt = 0; ; attempt++) {
    try {
      return { me: await fetchMe(), retryableExhausted: false }
    } catch (e) {
      if (!isRetryableLoadMeError(e)) return { me: null, retryableExhausted: false }
      if (attempt >= retries) return { me: null, retryableExhausted: true }
      await sleep(LOAD_ME_BACKOFF_MS[attempt] ?? 4000)
    }
  }
}

/** Dạng cũ chỉ lấy `me` (giữ cho nơi gọi không cần phân biệt nguyên nhân). */
export async function loadMeWithRetry<T>(
  fetchMe: () => Promise<T>,
  sleep: (ms: number) => Promise<void>,
  retries: number = LOAD_ME_RETRIES,
): Promise<T | null> {
  return (await loadMeWithRetryOutcome(fetchMe, sleep, retries)).me
}
