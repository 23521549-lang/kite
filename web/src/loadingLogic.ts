// Pure loading-experience logic (Việc 4 vòng 3, lane UNIT U6): the
// skeleton decisions behind components/Loading, the Login session-hint
// decision, and idle scheduling for heavy mounts. Nothing here imports
// React or touches the DOM at runtime — components wire these decisions
// in, and web/tests/loading-poll-busy.test.ts locks the contracts
// (unknown skeleton variant falls back safely, the idle callback fires
// once and dies on cancel, the hint picks the right Login chunk).

/** Hình khung xương khớp nội dung sắp hiện (Việc 4 vòng 3). */
export const LOADING_VARIANTS = ['lines', 'table', 'cards', 'detail', 'form', 'block', 'page'] as const
export type LoadingVariant = (typeof LOADING_VARIANTS)[number]

export const SKELETON_DEFAULT_ROWS = 3
export const SKELETON_MAX_ROWS = 24
export const SKELETON_DEFAULT_HEIGHT = 220
export const SKELETON_MAX_HEIGHT = 2000

/** Variant lạ (JS gọi sai, dữ liệu cũ) rơi về `lines` — khung xương vẫn
 * hiện, trang không sập vì một chuỗi sai. */
export function resolveLoadingVariant(variant: unknown): LoadingVariant {
  return typeof variant === 'string' && (LOADING_VARIANTS as readonly string[]).includes(variant)
    ? (variant as LoadingVariant)
    : 'lines'
}

/** Số hàng khung xương: kẹp [1, 24] để một `rows` sai (âm, khổng lồ) không
 * dựng hàng nghìn node; không phải số hữu hạn → mặc định 3. */
export function clampSkeletonRows(rows: unknown): number {
  if (typeof rows !== 'number' || !Number.isFinite(rows)) return SKELETON_DEFAULT_ROWS
  return Math.min(SKELETON_MAX_ROWS, Math.max(1, Math.floor(rows)))
}

/** Chiều cao khối khung xương: dương thì giữ (trần 2000), còn lại → 220. */
export function clampSkeletonHeight(height: unknown): number {
  if (typeof height !== 'number' || !Number.isFinite(height) || height <= 0) return SKELETON_DEFAULT_HEIGHT
  return Math.min(SKELETON_MAX_HEIGHT, height)
}

/** Chữ chú thích quá trình dưới khung xương: chỉ khi label mang thông tin
 * thật (không rỗng/toàn khoảng trắng) mới hiện; aria-label cũng dựa vào
 * đây để không bao giờ rỗng. */
export function skeletonLabelText(label: string | null | undefined): string | null {
  return label != null && label.trim() !== '' ? label : null
}

/** Có phải trạng thái lỗi không: useLoad chỉ đặt `error` khi fetch hỏng, nên
 * cả chuỗi rỗng (Error('')) cũng là lỗi — hiện Alert thay vì skeleton vô
 * hạn. `null`/`undefined` là "chưa lỗi". */
export function isLoadingError(error: string | null | undefined): boolean {
  return error != null
}

/** Chữ trong Alert lỗi: rỗng/toàn khoảng trắng → null (Alert chỉ còn tiêu
 * đề "Không tải được", không hiện khoảng trắng trơ). */
export function loadingErrorText(error: string | null | undefined): string | null {
  return error != null && error.trim() !== '' ? error : null
}

/** Nút thử lại trong thẻ lỗi tải (Pha 3 Việc 4): chỉ hiện khi đang lỗi
 * VÀ nơi gọi truyền được đường nạp lại — thẻ lỗi không nút là ngõ cụt
 * (chỉ còn tải lại trang tay). Không lỗi thì không nút thừa. */
export function loadingRetryVisible(
  error: string | null | undefined,
  hasRetry: boolean,
): boolean {
  return isLoadingError(error) && hasRetry
}

// ------------------------------------------------------------ session hint

/**
 * Gợi ý phiên `kite-had-session` (V4-6): chỉ là gợi ý giao diện cho lần
 * tải sau, không phải bằng chứng đăng nhập. Có hint → lần trước có phiên,
 * không nạp chunk Login; không hint → nạp song song với loadMe để form
 * hiện ngay khi biết chưa đăng nhập. Storage đọc hỏng → nạp (an toàn:
 * thừa một chunk còn hơn form hiện muộn). Hint cũ/sai vẫn đúng hành vi:
 * Login lazy qua Suspense khi thật sự cần, hint chỉ đổi thời điểm nạp.
 */
export function shouldPreloadLogin(hint: string | null | undefined, storageFailed: boolean): boolean {
  if (storageFailed) return true
  return !hint
}

/** Ghi hint cho lần tải sau: chỉ khi đã biết chắc trạng thái đăng nhập
 * (`me` khác undefined) — đang chờ loadMe thì không đụng storage. */
export function sessionHintWrite(me: unknown): 'set' | 'remove' | 'none' {
  if (me === undefined) return 'none'
  return me ? 'set' : 'remove'
}

// -------------------------------------------------------------------- idle

/** Fallback khi trình duyệt không có requestIdleCallback. */
export const IDLE_FALLBACK_MS = 250

export type IdleEnv = {
  requestIdleCallback?: (cb: () => void, opts: { timeout: number }) => number
  cancelIdleCallback?: (id: number) => void
  setTimeout: (cb: () => void, ms: number) => number
  clearTimeout: (id: number) => void
}

/**
 * Chạy `cb` khi trình duyệt rảnh (có trần chờ `timeoutMs`), trả hàm hủy
 * cho cleanup của effect. Callback chạy tối đa một lần kể cả khi môi
 * trường gọi trùng; hủy trước khi chạy thì không bao giờ chạy (unmount);
 * hủy sau khi chạy / hủy hai lần đều vô hại. Trình duyệt thiếu
 * requestIdleCallback rơi về timer ngắn.
 */
export function scheduleIdle(cb: () => void, timeoutMs: number, env: IdleEnv): () => void {
  let done = false
  const fire = () => {
    if (done) return
    done = true
    cb()
  }
  if (typeof env.requestIdleCallback === 'function') {
    const id = env.requestIdleCallback(fire, { timeout: timeoutMs })
    return () => {
      done = true
      env.cancelIdleCallback?.(id)
    }
  }
  const id = env.setTimeout(fire, IDLE_FALLBACK_MS)
  return () => {
    done = true
    env.clearTimeout(id)
  }
}
