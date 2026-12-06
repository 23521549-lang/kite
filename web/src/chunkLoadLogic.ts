// Pure chunk-load recovery logic (Pha 2 Việc 4): a lazy page chunk that
// fails to load (stale chunk after a redeploy — Kite auto-updates its
// stack, so an open tab's next SPA navigation can request a chunk name
// that no longer exists) must not black out the whole app. App.tsx wires
// these decisions into its page error boundary; web/tests/chunk-load.test.ts
// locks the contracts (chunk errors recognised across browsers, one
// auto-reload per cooldown window so a dead server cannot loop reloads,
// import retries stop at the attempt cap).

/** Lỗi tải chunk động của các trình duyệt (Chrome/Firefox/Safari) +
 * ChunkLoadError của webpack — nhận diện theo thông điệp vì lỗi gốc
 * không có mã riêng. */
const CHUNK_ERROR_RE =
  /Failed to fetch dynamically imported module|Importing a module script failed|ChunkLoadError|Loading chunk [\w-]+ failed|error loading dynamically imported module/i

export function isChunkLoadError(error: unknown): boolean {
  const message =
    error instanceof Error ? `${error.name}: ${error.message}` : typeof error === 'string' ? error : ''
  return CHUNK_ERROR_RE.test(message)
}

/** Khoảng nghỉ tối thiểu giữa hai lần tự tải lại vì lỗi chunk: tải lại
 * một lần để lấy index.html + chunk mới sau khi máy chủ cập nhật; nếu
 * chunk vẫn hỏng trong cửa sổ này thì hiện thẻ lỗi thay vì vòng lặp
 * tải lại vô hạn. */
export const CHUNK_RELOAD_COOLDOWN_MS = 30_000
export const CHUNK_RELOAD_STORAGE_KEY = 'kite-chunk-reload-at'

export type ChunkRecovery = 'reload' | 'show-error'

export function chunkRecoveryDecision(input: {
  error: unknown
  lastReloadAt: number | null
  now: number
}): ChunkRecovery {
  if (!isChunkLoadError(input.error)) return 'show-error'
  if (input.lastReloadAt == null || !Number.isFinite(input.lastReloadAt)) return 'reload'
  return input.now - input.lastReloadAt >= CHUNK_RELOAD_COOLDOWN_MS ? 'reload' : 'show-error'
}

/** Số lần thử nạp chunk trước khi bỏ cuộc cho error boundary xử lý:
 * một lần thử lại sau nhịp ngắn đỡ lỗi mạng thoáng qua; lỗi chunk cũ
 * (404) thử lại cũng 404 nên không thử nhiều. */
export const CHUNK_IMPORT_ATTEMPTS = 2
export const CHUNK_IMPORT_RETRY_DELAY_MS = 400

export async function retryImport<T>(
  factory: () => Promise<T>,
  attempts: number = CHUNK_IMPORT_ATTEMPTS,
  delayMs: number = CHUNK_IMPORT_RETRY_DELAY_MS,
  sleep: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
): Promise<T> {
  const total = Math.max(1, Math.floor(attempts) || 1)
  let lastError: unknown
  for (let attempt = 1; attempt <= total; attempt++) {
    try {
      return await factory()
    } catch (error) {
      lastError = error
      if (attempt < total) await sleep(delayMs)
    }
  }
  throw lastError
}

/** Trạng thái nạp một chunk trang cho App (Pha 3 Việc 4): React.lazy
 * giữ rejection vĩnh viễn — chunk hỏng một lần thì điều hướng đi/về
 * vẫn thẻ lỗi dù mạng đã hồi, chỉ tải lại cả trang mới thoát. Bộ nạp
 * này cho App reset sau khi error boundary đã bắt lỗi: lần mount sau
 * (đổi trang rồi quay lại) gọi factory lại từ đầu. Đã kiểm chứng trên
 * trình duyệt thật: import() một chunk từng bị chặn mạng tải lại được
 * sau khi bỏ chặn (module map không giữ lỗi fetch). */
export type PageSourceState<T> =
  | { status: 'pending'; promise: Promise<void> }
  | { status: 'ready'; value: T }
  | { status: 'error'; error: unknown }

export function createPageSource<T>(factory: () => Promise<{ default: T }>): {
  load: () => PageSourceState<T>
  reset: () => void
} {
  let state: PageSourceState<T> | null = null
  const load = (): PageSourceState<T> => {
    if (state) return state
    // Promise ném cho Suspense không bao giờ reject: kết quả (kể cả lỗi)
    // nằm trong state, render sau đọc state mà quyết định.
    const promise = retryImport(factory).then(
      (mod) => {
        state = { status: 'ready', value: mod.default }
      },
      (error: unknown) => {
        state = { status: 'error', error }
      },
    )
    state = { status: 'pending', promise }
    return state
  }
  const reset = () => {
    state = null
  }
  return { load, reset }
}
