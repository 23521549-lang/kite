// Helper API riêng của trang Worker: mọi lệnh gọi mạng của Workers.tsx /
// WorkerForm.tsx đi qua đây, không sửa web/src/api.ts (file dùng chung).
// Các hằng dưới đây lấy đúng từ code thật: presets.py (10 preset relay),
// notebook kaggle_model_worker.ipynb (roster + dataset), workers_store.py
// (CLIProxyAPI 127.0.0.1:8317, model Muse) và web/workers.py (build_provider).
import { del, get, patch, post, type ProviderType, type WorkerRow } from '../api'

export type { ProviderType, WorkerRow }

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
  'kite-gguf-qwen3-6',
  'kite-gguf-devstral',
  'kite-gguf-gemma4-26b',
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
export const listWorkers = () => get<{ gateway_up: boolean; workers: WorkerRow[] }>('/api/workers')
export const listPresets = () => get<{ presets: ProviderPreset[] }>('/api/provider-presets')
export const listProviderTypes = () => get<{ types: ProviderType[] }>('/api/provider-types')
export const getGpuQuota = () => get<{ gpu_quota: GpuQuota | null }>('/api/overview').then((r) => r.gpu_quota ?? {})

export const createWorker = (body: Record<string, unknown>) => post<Record<string, any>>('/api/workers', body)
export const updateWorker = (id: string, changes: Record<string, unknown>) =>
  patch<Record<string, any>>(`/api/workers/${encodeURIComponent(id)}`, changes)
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
// Đã mount trong app.py (register_muse_routes). Nếu request rớt 404
// (server cũ chưa mount) thì form hiện trạng thái trung thực thay vì bịa mã.
export type MuseLoginState = {
  state: string
  login_url?: string | null
  user_code?: string | null
  detail?: string | null
}
export type MuseHealth = {
  ok: boolean
  logged_in: boolean
  reachable: boolean
  /** Địa chỉ Meta đọc từ token store của sidecar; null khi token store không có email. */
  email?: string | null
  detail?: string | null
}

export const startMetaLogin = () => post<MuseLoginState>('/api/workers/muse/login', {})
export const getMetaLoginState = () => get<MuseLoginState>('/api/workers/muse/login')
export const getMetaHealth = () => get<MuseHealth>('/api/workers/muse/health')
export const startMetaSidecar = (workerId?: string) =>
  post<Record<string, unknown>>('/api/workers/muse/sidecar/start', workerId ? { worker_id: workerId } : {})

/** Model Muse Standard duy nhất backend chấp nhận (workers.py MUSE_MODELS):
 * bản -contributor bị từ chối vì Meta được dùng code để huấn luyện. */
export const MUSE_MODELS = ['muse-spark-1.3', 'muse-wonder-1.0'] as const

// ------------------------------------------------------------------ phân loại
export type WorkerKind = 'api' | 'kaggle' | 'runpod'

export function workerKind(w: WorkerRow): WorkerKind {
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
/** $21,40 — dấu thập phân kiểu Việt Nam, đúng chuỗi khung API hiển thị. */
export function fmtUsd(value: number): string {
  return `$${value.toLocaleString('vi-VN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

/** 21,5 giờ */
export function fmtHours(value: number): string {
  return `${value.toLocaleString('vi-VN', { maximumFractionDigits: 1 })} giờ`
}
