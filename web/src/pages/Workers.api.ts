// Helper API riêng của trang Worker: mọi lệnh gọi mạng của Workers.tsx /
// WorkerForm.tsx đi qua đây, không sửa web/src/api.ts (file dùng chung).
// Các hằng dưới đây lấy đúng từ code thật: presets.py (10 preset relay),
// notebook kaggle_model_worker.ipynb (roster + dataset), workers_store.py
// (CLIProxyAPI 127.0.0.1:8317, model Muse) và web/workers.py (build_provider).
import { ApiError, api, del, get, invalidateApiCache, patch, post, type ProviderType, type WorkerRow } from '../api'
import { requireArrayField } from '../responseShapeLogic'

export type { ProviderType, WorkerRow }

/** Hàng worker như GET /api/workers trả từ bản sửa F-C1: thêm cờ pending bền
 * của BE và trạng thái phía gateway. ``gateway_state='unknown'`` khi gateway
 * không trả lời — lúc đó in_gateway=false chỉ là mặc định vắng mặt, không phải
 * bằng chứng worker đã tắt phía gateway. */
export type WorkerRowExt = WorkerRow & {
  restart_needed?: boolean
  gateway_state?: 'loaded' | 'not_loaded' | 'unknown'
  /** Trần quota GPU (giờ) chủ đặt cho worker Kaggle (BE: quota.gpu_seconds / 3600). */
  kaggle?: NonNullable<WorkerRow['kaggle']> & { gpu_hours?: number }
  /** Trần quota GPU cấp hàng (BE trả cho mọi worker pull, kể cả không launch). */
  gpu_hours?: number
}

export type ProviderPreset = {
  brand: string
  label: string
  type: string
  base_url: string
  models: { id: string; price_in: number; price_out: number; price_cached?: number; context: number }[]
  note: string
  catalog_date: string
}

export type GpuQuota = Record<string, { status: string; detail: string }>

// ------------------------------------------------------------------ hằng thật
/** 7 dataset Kaggle dưới tài khoản hhuynhthi: kite-llama-bin + 6 kite-gguf-*
 * (6 model chính của roster, không tính dataset MTP phụ kite-gguf-qwen3-6-mtp
 * và model chat-only r1-distill). */
export const KAGGLE_DATASETS: { slug: string; url: string }[] = [
  'kite-llama-bin',
  'kite-gguf-gemma4-26b',
  'kite-gguf-qwen3-6',
  'kite-gguf-devstral',
  'kite-gguf-gemma4-12b',
  'kite-gguf-qwen3-coder-next',
  'kite-gguf-qwen3-coder-30b',
].map((slug) => ({ slug, url: `https://www.kaggle.com/datasets/hhuynhthi/${slug}` }))

/** Kernel mặc định khi tạo worker Kaggle mới (điền sẵn, chỉ đọc ở Bước 2). */
export const KAGGLE_DEFAULT_KERNEL = 'han/kite-worker-moi'

/** Model chính của notebook Kaggle (roster): gửi kèm khi tạo worker Kaggle
 * đầu tiên, vì backend bắt buộc ít nhất một model và lúc đó chưa có worker
 * mẫu để chép. Đã có worker Kaggle rồi thì backend tự chép model của worker
 * mẫu, form không gửi gì. */
export const KAGGLE_MAIN_MODEL = 'qwen3.6'

/** Quota GPU tuần mặc định của Kite: quota.gpu_seconds = 108000 trong
 * build_provider. Dùng khi chưa đọc được quota thật từ Kaggle. */
export const KAGGLE_DEFAULT_GPU_HOURS = 30

/** Đăng nhập Meta (Muse): link + mã device-code. */
export const META_DEVICE_URL = 'https://auth.meta.com/device'

/** Sidecar CLIProxyAPI bọc tài khoản Muse thành API OpenAI-compatible
 * (workers_store.py: chạy ở 127.0.0.1:8317, kiểm bằng GET /v1/models). */
export const CLIPROXY_BASE_URL = 'http://127.0.0.1:8317/v1'
export const CLIPROXY_MODELS = ['muse-spark-1.3', 'muse-wonder-1.0'] as const

// ------------------------------------------------------------------ lệnh gọi
export const listWorkers = async (): Promise<{
  gateway_up: boolean
  gateway_reachable?: boolean
  restart_needed?: boolean
  workers: WorkerRowExt[]
}> => {
  const data = await get<{ gateway_up: boolean; gateway_reachable?: boolean; restart_needed?: boolean; workers: WorkerRowExt[] }>(
    '/api/workers',
  )
  try {
    requireArrayField(data, 'workers')
  } catch (e) {
    // Payload hỏng rời cache GET (TTL 4s) để Thử lại gọi mạng thật.
    invalidateApiCache('/api/workers')
    throw e
  }
  return data
}
export const listPresets = () => get<{ presets: ProviderPreset[] }>('/api/provider-presets')
export const listProviderTypes = () => get<{ types: ProviderType[] }>('/api/provider-types')
/** Quota GPU Kaggle dạng CLI (detail "còn Xh / Yh" từng worker) cho ô quota
 * trên thẻ. Trước đây đọc qua GET /api/overview — endpoint nặng nhất trang
 * (danh sách task + hàng worker + quota) chỉ để lấy một trường. Nay đọc
 * GET /api/overview/gpu-quota: trường `kaggle_cli` là đúng kết quả
 * `ctx.quota()` mà /api/overview trả ở `gpu_quota` (cùng một nguồn, cùng
 * chuỗi detail), nhưng handler dùng trạng thái dùng chung SWR của router
 * Tổng quan và không dựng danh sách task/hàng worker. Máy chưa có quota
 * CLI (ctx.quota trống) thì kaggle_cli null → {} như trước. */
export const getGpuQuota = () =>
  get<{ kaggle_cli: GpuQuota | null }>('/api/overview/gpu-quota').then((r) => r.kaggle_cli ?? {})

export const createWorker = (body: Record<string, unknown>) => post<Record<string, any>>('/api/workers', body)
export const updateWorker = (id: string, changes: Record<string, unknown>) =>
  patch<{ updated: string; fields: string[]; backup?: string; restart_needed?: boolean }>(
    `/api/workers/${encodeURIComponent(id)}`,
    changes,
  )
export const deleteWorker = (id: string) => del(`/api/workers/${encodeURIComponent(id)}`)
export const testProvider = (body: Record<string, unknown>) => post<Record<string, any>>('/api/providers/test', body)

// ------------------------------------------------------------------ Kaggle (token cấp trước khi tạo)
// Contract thật trong poc/kaggle_worker/web/workers_api.py +
// web/workers.py (mint_kaggle_token):
//   POST /api/workers/kaggle/token → {worker_token, next}
//                                  token chỉ hiện một lần, chỉ lưu SHA-256
//                                  digest cho tới lúc tạo worker dùng nó;
//                                  không dùng trong 24 giờ thì hết hiệu lực.
//   POST /api/workers {"type": "kaggle", "worker_token": ...} → tạo worker
//                                  dùng đúng token đã cấp (dùng 1 lần; token
//                                  chưa cấp hoặc đã dùng thì 400). Không gửi
//                                  worker_token thì backend tự sinh token mới
//                                  như trước.
// Đã mount trong app.py (register_kaggle_token_route). Nếu request rớt 404
// (server cũ chưa mount) thì form giữ ô token trống với câu ghi rõ, không bịa token.
export const mintKaggleToken = () => post<{ worker_token: string; next?: string }>('/api/workers/kaggle/token', {})
export const startWorker = (id: string) => post(`/api/workers/${encodeURIComponent(id)}/start`, {})
export const stopWorker = (id: string) => post(`/api/workers/${encodeURIComponent(id)}/stop`, {})
export const setWorkerAuto = (id: string, on: boolean) => post(`/api/workers/${encodeURIComponent(id)}/auto`, { on })
export const setAutoClick = (id: string, on: boolean) => post(`/api/workers/${encodeURIComponent(id)}/auto-click`, { on })
export const openKaggleBrowser = (id: string) => post(`/api/workers/${encodeURIComponent(id)}/browser`, {})

// ------------------------------------------------------------------ khởi động lại gateway (áp dụng cấu hình)
// Gateway chỉ nạp worker lúc khởi động (config.py: WorkerAuth chỉ cho provider
// enabled; workers.py: "A change takes effect when the gateway restarts"), nên
// PATCH enabled trả restart_needed: true và thay đổi chỉ có hiệu lực sau
// POST /api/system/restart {services: ['kite-gateway']} (app.py — 409 khi có
// task LEASED mà force=false, kèm id các task đang chạy trong message).
export type RestartReport = { ok?: boolean; queued?: boolean; services?: string[]; error?: string | null }

export const restartGateway = (force = false) =>
  post<RestartReport>('/api/system/restart', { services: ['kite-gateway'], force })

/** Lỗi 409 của /api/system/restart: đang có task chạy, chưa restart được. */
export function isRestartConflict(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 409
}

/** Trạng thái "chưa áp dụng" của một worker: cấu hình (enabled, nguồn sự thật
 * cấu hình) lệch với trạng thái gateway đang áp dụng (in_gateway — gateway có
 * nạp worker này lúc khởi động hay không, workers.py worker_rows).
 * - 'enable': đã bật trong cấu hình nhưng gateway chưa nạp (worker mới hoặc
 *   vừa bật lại) — gateway chưa giao việc cho nó.
 * - 'disable': đã tắt trong cấu hình nhưng gateway vẫn nạp — gateway vẫn giao
 *   việc cho nó tới khi khởi động lại (hiện "Đã tắt" là gây hiểu nhầm).
 * - 'disable-switch-off': đã tắt trong cấu hình và công tắc nhận việc
 *   (switch.on, chỉ worker API relay mới bị nó chặn việc) cũng đang tắt —
 *   gateway không còn giao việc nữa nhưng vẫn giữ worker trong danh sách nạp;
 *   khởi động lại để gỡ hẳn khỏi gateway. Công tắc thẻ luôn theo enabled,
 *   switch.on chỉ đổi câu giải thích, không đổi trạng thái công tắc thẻ.
 * Gateway không trả lời thì in_gateway luôn false (không có status) nên không
 * kết luận được lệch — trả null, trang dựa vào restart_needed của PATCH. */
export type WorkerPending = 'enable' | 'disable' | 'disable-switch-off' | null

export function workerPendingRestart(
  w: Pick<WorkerRow, 'enabled' | 'in_gateway' | 'switch' | 'type' | 'pod'>,
  gatewayUp: boolean,
): WorkerPending {
  if (!gatewayUp) return null
  if (w.enabled && !w.in_gateway) return 'enable'
  if (!w.enabled && w.in_gateway) {
    // switch.on chỉ chặn việc của worker API relay (starters.Switches +
    // relay available); Kaggle/RunPod tắt bằng dừng máy nên không xét.
    if (workerKind(w) === 'api' && w.switch && !w.switch.on) return 'disable-switch-off'
    return 'disable'
  }
  return null
}

/** Pending đọc từ cờ bền của BE (restart_needed trên từng hàng, sống qua
 * reload và qua lúc gateway tắt — F-C1). BE có cờ thì cờ quyết định có
 * pending hay không; loại pending suy như cũ khi gateway trả lời (giữ biến
 * thể disable-switch-off), còn gateway tắt thì suy từ enabled (bật mà chưa
 * nạp → 'enable', tắt mà gateway còn nạp lần cuối đã biết → 'disable').
 * BE cũ không có cờ: quay về suy từ enabled/in_gateway như trước. */
export function workerPendingFromApi(w: WorkerRowExt, gatewayReachable: boolean): WorkerPending {
  if (typeof w.restart_needed !== 'boolean') return workerPendingRestart(w, gatewayReachable)
  if (!w.restart_needed) return null
  if (!gatewayReachable) return w.enabled ? 'enable' : 'disable'
  return workerPendingRestart(w, true) ?? (w.enabled ? 'enable' : 'disable')
}

// ------------------------------------------------------------------ Muse (Meta)
// Contract thật trong poc/kaggle_worker/web/workers_api.py + muse_sidecar.py:
//   POST /api/workers/muse/login  → chạy --meta-login nền (202, lũy đẳng:
//                                  đang chạy thì không chạy lại)
//   GET  /api/workers/muse/login  → {state, login_url, user_code, detail?}
//                                  state: unknown | waiting | code_ready | done | failed
//   GET  /api/workers/muse/health → {ok, logged_in, reachable, email?, detail?}
//                                  (hỏi sidecar GET /v1/models bằng khóa client;
//                                  email là địa chỉ Meta đọc từ token store của
//                                  sidecar, null khi token store không có email)
//   POST /api/workers/muse/sidecar/start → ghi config v8 + khởi động sidecar
//   GET  /api/workers/muse/sidecar/key   → {api_key, base_url, configured}
//                                  (key sidecar của máy này cho ô API key
//                                  điền sẵn của form Meta; ?worker_id= lấy
//                                  key của đúng worker Muse đó)
// Đã mount trong app.py (register_muse_routes). Nếu request rớt 404
// (server cũ chưa mount) thì form hiện trạng thái trung thực thay vì bịa mã.
export type MuseLoginState = {
  state: 'unknown' | 'waiting' | 'code_ready' | 'done' | 'failed' | string
  login_url?: string | null
  user_code?: string | null
  detail?: string | null
  /** Mốc hết hạn (epoch giây) của mã: máy chủ trả kèm mỗi mã code_ready
   * (mốc xoay mã), FE đếm ngược từ mốc này nên đóng/mở lại form hay
   * reload trang vẫn đúng cửa sổ còn lại — xem metaLoginLogic.ts. */
  code_expires_at?: number | string | null
  expires_at?: number | string | null
  expires_in?: number | null
}
export type MuseHealth = {
  ok: boolean
  logged_in: boolean
  reachable: boolean
  /** Địa chỉ Meta đọc từ token store của sidecar; null khi token store không có email. */
  email?: string | null
  detail?: string | null
  /** Model sidecar liệt kê (bằng chứng đăng nhập khi có model Muse). */
  models?: string[]
}

/** Trần chờ cho một lần gọi poll/login Meta: máy chủ Kite treo (nhận kết
 * nối nhưng không trả lời) không được giết vòng poll của form — fetch
 * quá hạn bị hủy, hook phân loại lỗi mạng, giãn nhịp và poll tiếp
 * (metaLoginLogic). Health phía máy chủ tự giới hạn 10 giây; POST login
 * lần đầu chờ sidecar khởi động nên trần rộng hơn. */
export const META_POLL_TIMEOUT_MS = 15_000
export const META_LOGIN_TIMEOUT_MS = 30_000

export const startMetaLogin = () =>
  api<MuseLoginState>('/api/workers/muse/login', {
    method: 'POST',
    body: {},
    signal: AbortSignal.timeout(META_LOGIN_TIMEOUT_MS),
  })
export const getMetaLoginState = () =>
  get<MuseLoginState>('/api/workers/muse/login', AbortSignal.timeout(META_POLL_TIMEOUT_MS))
export const getMetaHealth = () =>
  get<MuseHealth>('/api/workers/muse/health', AbortSignal.timeout(META_POLL_TIMEOUT_MS))

/** Key sidecar cho ô API key điền sẵn của form Meta (GET
 * /api/workers/muse/sidecar/key, cần đăng nhập): key config sidecar đang
 * chấp nhận, hoặc key của worker Muse khi kèm worker_id (form sửa hiện
 * read-only). api_key null khi máy chưa có config sidecar lẫn worker Muse —
 * form để trống và Kite tự sinh key lúc tạo worker. */
export type MuseSidecarKey = { api_key: string | null; base_url: string; configured: boolean }
export const getMetaSidecarKey = (workerId?: string) =>
  get<MuseSidecarKey>(
    workerId ? `/api/workers/muse/sidecar/key?worker_id=${encodeURIComponent(workerId)}` : '/api/workers/muse/sidecar/key',
  )
export const startMetaSidecar = (workerId?: string) =>
  post<Record<string, unknown>>('/api/workers/muse/sidecar/start', workerId ? { worker_id: workerId } : {})

/** Model Muse Standard duy nhất backend chấp nhận (workers.py MUSE_MODELS):
 * bản -contributor bị từ chối vì Meta được dùng code để huấn luyện. */
export const MUSE_MODELS = ['muse-spark-1.3', 'muse-wonder-1.0'] as const

// ------------------------------------------------------------------ phân loại
export type WorkerKind = 'api' | 'kaggle' | 'runpod'

export function workerKind(w: Pick<WorkerRow, 'type' | 'pod'>): WorkerKind {
  if (w.type === 'kaggle') return 'kaggle'
  if (w.type === 'runpod' || w.pod) return 'runpod'
  return 'api'
}

/** Một model duy nhất mà khung hiển thị: model đang nạp, không thì model đầu. */
export function displayModel(w: WorkerRow): string {
  return w.loaded_model ?? w.models[0] ?? '—'
}

/** Trần chi tiêu USD duy nhất của worker API/RunPod: tháng nếu có, không thì
 * ngày (đúng luật spend_cap trong workers_store.py); không có cả hai thì
 * không giới hạn. `spent` phải cùng kỳ với trần. */
export function usdCap(w: WorkerRow): { cap: number; period: 'monthly' | 'daily'; spent: number } | null {
  const caps = w.api?.caps
  if (caps?.monthly_usd !== null && caps?.monthly_usd !== undefined)
    return { cap: caps.monthly_usd, period: 'monthly', spent: w.spend.month_usd }
  if (caps?.daily_usd !== null && caps?.daily_usd !== undefined)
    return { cap: caps.daily_usd, period: 'daily', spent: w.spend.today_usd }
  return null
}

/** RunPod: trần quy ra giờ = trần USD / giá mỗi giờ. */
export function runpodHours(w: WorkerRow): { remaining: number; total: number } | null {
  const cap = usdCap(w)
  const priceHour = w.pod?.price_hour
  if (!cap || !priceHour || priceHour <= 0) return null
  return { remaining: Math.max(0, cap.cap - cap.spent) / priceHour, total: cap.cap / priceHour }
}

/** Đọc "còn 21.5h / 30h" trong detail của gpu_quota (doctor.gpu_quota trả
 * đúng dạng này từ `kaggle quota -v`). */
export function parseGpuQuota(detail: string | null | undefined): { remaining: number; total: number } | null {
  if (!detail) return null
  const m = /còn\s*([\d.,]+)\s*h?\s*\/\s*([\d.,]+)/i.exec(detail)
  if (!m) return null
  const num = (s: string) => Number(s.replace(',', '.'))
  const remaining = num(m[1])
  const total = num(m[2])
  if (!Number.isFinite(remaining) || !Number.isFinite(total) || total <= 0) return null
  return { remaining, total }
}

// ------------------------------------------------------------------ định dạng
/** $21,40 (VI) / $21.40 (EN) — dấu thập phân theo ngôn ngữ UI. */
export function fmtUsd(value: number, lang: 'vi' | 'en' = 'vi'): string {
  return `$${value.toLocaleString(lang === 'en' ? 'en-US' : 'vi-VN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

/** 21,5 giờ (VI) / 21.5 h (EN) — đơn vị + dấu thập phân theo ngôn ngữ UI
 * (B2: thẻ Kaggle EN không còn chữ "giờ" cứng). */
export function fmtHours(value: number, lang: 'vi' | 'en' = 'vi'): string {
  if (lang === 'en') return `${value.toLocaleString('en-US', { maximumFractionDigits: 1 })} h`
  return `${value.toLocaleString('vi-VN', { maximumFractionDigits: 1 })} giờ`
}
