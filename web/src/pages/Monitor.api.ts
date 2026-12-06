// Trang Giám sát — dữ liệu + contract riêng của trang (không sửa web/src/api.ts).
//
// Endpoint thật đang dùng:
//   GET /api/monitor          — chi phí/quota từng worker, số cảnh báo đang vượt (Gói 8)
//   GET /api/system/doctor    — kiểm tra sức khỏe: {ok: string[], problems: [{check, status, detail, fix}], gpu_quota}
//   GET /api/monitor/alerts   — rule ngưỡng + lịch sử cảnh báo + ntfy_configured
//   GET /api/monitor-page     — 11 dịch vụ + 18 cạnh có hướng kèm evidence +
//     bảng gộp chi phí/ngưỡng/cảnh báo + trần chi phí toàn hệ gộp trong
//     trường `limits` (khối system + progress cùng hình dạng endpoint limits
//     của trang Cài đặt — trang này không gọi endpoint đó riêng nữa,
//     poc/kaggle_worker/web/monitor_api.py + web/system_limits.py)
//   GET /api/monitor/services — 11 dịch vụ ĐÃ chuẩn hóa (status theo từ vựng
//     FE, id 'kaggle-browser', last_error là chuỗi, uptime_seconds từ
//     uptime_ms thô — số thật ở Postgres, null ở dịch vụ chưa có nguồn)
//     + 18 cạnh như /api/monitor-page (cùng router; endpoint dự phòng để
//     fetchServices() không rơi về deriveServices).
//
// Danh sách cạnh CHUẨN là của BE (/api/monitor-page, 18 cạnh có hướng, mỗi
// cạnh kèm evidence là code chứng minh quan hệ). FE GIỮ một danh sách cạnh
// dự phòng (FALLBACK_EDGES trong Monitor.tsx — bản sao 18 cạnh chuẩn của BE),
// CHỈ dùng khi BE không trả cạnh (endpoint chưa có / trả rỗng) để bản đồ
// luôn có cạnh nối; BE trả về thì dùng cạnh BE (xem fetchMonitorGraph).
// Danh sách dự phòng này không bịa thêm cạnh nào ngoài 18 cạnh chuẩn của BE.
//   Cho tới khi có endpoint thật, FE suy trạng thái từ 3 endpoint trên (xem
//   deriveServices): phản hồi ms + thời gian chạy hiện "—" kèm ghi chú, KHÔNG bịa số.
import { get } from '../api'
import { getLanguage, translate, type DictKey } from '../i18n'
import { translateBeText, translateCheckName } from './Monitor.i18n'
import {
  normalizeId,
  normalizeLimits,
  normalizeServices,
  STATUS_COLOR,
  type FoldedSystemLimits,
  type ServiceStatus,
} from './monitorNormalize'

export { STATUS_COLOR, type ServiceStatus }

// Nhãn trạng thái theo ngôn ngữ: khóa i18n `monitor.status.*` (vi.ts/en.ts),
// chỗ dùng gọi t(`monitor.status.${status}`) — STATUS_LABEL tiếng Việt cứng
// cũ làm chế độ EN vẫn hiện nhãn VI (U5 Pha 4).
export function statusLabel(status: ServiceStatus): string {
  return translate(`monitor.status.${status}` as DictKey)
}

export function thresholdLabel(state: ThresholdState): string {
  return translate(`monitor.threshold.${state}` as DictKey)
}

/** Tên node theo ngôn ngữ: 3 node có tên dịch (sandbox/trình duyệt/kho),
 *  còn lại là tên riêng giữ nguyên (Pha 3 vòng 3, mảng B). */
function nodeLabel(id: string, fallback: string): string {
  if (id === 'sandbox' || id === 'kaggle-browser' || id === 'knowledge')
    return translate(`monitor.node.${id}` as DictKey)
  return fallback
}

export type ServiceIcon =
  | 'arch' // Gateway — cổng vòm
  | 'browser' // Web — cửa sổ trình duyệt
  | 'clock' // Temporal — đồng hồ
  | 'database' // Postgres — cơ sở dữ liệu
  | 'loop' // Worker Relay — vòng lặp
  | 'server' // Worker RunPod — máy chủ
  | 'chip' // Worker Kaggle — chip
  | 'box' // Sandbox Docker — hộp
  | 'k' // Trình duyệt Kaggle — chữ K
  | 'book' // Kho kiến thức — sách
  | 'bell' // ntfy — chuông

export type ServiceNode = {
  id: string
  label: string
  icon: ServiceIcon
  /** Vị trí trên mặt phẳng bản đồ (x: trái→phải, z: trên→dưới). */
  x: number
  z: number
  status: ServiceStatus
  /** Phản hồi ms — null khi BE chưa cung cấp (xem contract đầu file). */
  latencyMs: number | null
  /** Thời gian chạy (giây) — null khi BE chưa cung cấp. */
  uptimeSeconds: number | null
  /** Lỗi gần nhất (chuỗi thật từ doctor) hoặc null khi không có lỗi ghi nhận. */
  lastError: string | null
  /** Cách sửa (từ doctor) hoặc null. */
  fix: string | null
  /** Ghi chú nguồn số liệu — hiện khi trạng thái suy ra từ nguồn gián tiếp. */
  note: string | null
}

// 11 dịch vụ của bản đồ, vị trí giãn thoáng trên mặt phẳng ~13 x 11.
export const SERVICE_DEFS: { id: string; label: string; icon: ServiceIcon; x: number; z: number }[] = [
  { id: 'gateway', label: 'Gateway', icon: 'arch', x: 0, z: 0 },
  { id: 'web', label: 'Web', icon: 'browser', x: -4.6, z: -2.8 },
  { id: 'temporal', label: 'Temporal', icon: 'clock', x: 4.6, z: -2.8 },
  { id: 'postgres', label: 'Postgres', icon: 'database', x: -4.6, z: 2.8 },
  { id: 'relay', label: 'Worker Relay', icon: 'loop', x: -2.2, z: -4.8 },
  { id: 'runpod', label: 'Worker RunPod', icon: 'server', x: 2.2, z: -4.8 },
  { id: 'kaggle', label: 'Worker Kaggle', icon: 'chip', x: 0, z: 4.8 },
  { id: 'sandbox', label: 'Sandbox Docker', icon: 'box', x: 4.6, z: 2.8 },
  { id: 'kaggle-browser', label: 'Trình duyệt Kaggle', icon: 'k', x: -2.8, z: 5.8 },
  { id: 'knowledge', label: 'Kho kiến thức', icon: 'book', x: -6.2, z: 0 },
  { id: 'ntfy', label: 'ntfy', icon: 'bell', x: 6.2, z: 0 },
]

// ---------------------------------------------------------------------------
// Cạnh của bản đồ: danh sách cạnh CHUẨN là của BE (GET /api/monitor-page).
// FE GIỮ một danh sách cạnh dự phòng (FALLBACK_EDGES trong Monitor.tsx — bản
// sao 18 cạnh chuẩn của BE), CHỈ dùng khi BE không trả cạnh (endpoint chưa có /
// trả rỗng) để bản đồ luôn có cạnh nối; BE trả về thì dùng cạnh BE (xem
// fetchMonitorGraph). Danh sách dự phòng này không bịa thêm cạnh nào ngoài 18
// cạnh chuẩn của BE.
export type ServiceEdge = {
  /** id đã chuẩn hóa theo SERVICE_DEFS ('kaggle-browser', không gạch dưới). */
  from: string
  to: string
  label: string
  /** Code chứng minh quan hệ (BE kèm theo từng cạnh). */
  evidence: string
}

export type MonitorGraphData = {
  services: ServicesData
  /** null khi payload BE không kèm cạnh — khi đó Monitor.tsx dùng FALLBACK_EDGES. */
  edges: ServiceEdge[] | null
  /** Trần chi phí toàn hệ gộp trong payload monitor-page (đã chuẩn hóa
   *  qua normalizeLimits); undefined khi payload không kèm/hỏng hoặc đi
   *  nhánh dự phòng /api/monitor/services — bảng chi phí suy ngưỡng như
   *  khi fetch limits lỗi trước đây. */
  limits: FoldedSystemLimits | undefined
}

// ---------------------------------------------------------------------------
// Kiểu payload của 3 endpoint thật (chỉ các trường trang này dùng).
export type DoctorData = {
  fail?: number
  warn?: number
  problems?: { check: string; status: string; detail: string; fix?: string }[]
  ok?: string[]
  gpu_quota?: unknown
}

export type MonitorWorker = {
  id: string
  label: string | null
  type: string
  brand: string
  enabled: boolean
  alive: boolean
  spend: { today_usd: number; month_usd: number }
  relay: {
    price: { input: number; output: number }
    caps: { daily_usd: number | null; monthly_usd: number | null }
    cap_pct_day: number | null
    cap_pct_month: number | null
  } | null
  kaggle: {
    quota_gpu_seconds: number
    used_gpu_seconds: number
    remaining_gpu_seconds: number
    pct_used: number | null
    used_source: string
  } | null
  runpod: { price_hour: number; running_hours_month: number; cost_month_usd: number; running: boolean } | null
}

export type MonitorData = {
  workers: MonitorWorker[]
  gpu_quota: unknown
  totals: { today_usd: number; month_usd: number }
  alerts_active: number
}

export type AlertRule = {
  id: string
  worker_id: string
  metric: string
  threshold: number
  enabled: boolean
  created_at: string
}

export type AlertHistory = {
  at: string
  worker_id: string
  metric: string
  value: number
  threshold: number
  message: string
  notified: boolean
}

export type AlertsData = { rules: AlertRule[]; history: AlertHistory[]; ntfy_configured: boolean }

// Kiểu payload của GET /api/monitor/services (router monitor_api.py) — DẠNG ĐÃ
// CHUẨN HÓA (xem normalizeServices): status theo từ vựng FE, id 'kaggle-browser',
// last_error là chuỗi, uptime_seconds từ uptime_ms thô (Postgres có số thật từ
// pg_postmaster_start_time; dịch vụ chưa có nguồn thời gian khởi động thì null).
export type ServicesData = {
  services: {
    id: string
    status: 'healthy' | 'slow' | 'error' | 'off' | 'unknown'
    latency_ms: number | null
    uptime_seconds: number | null
    last_error: string | null
    detail: string | null
  }[]
}

// Payload của GET /api/monitor-page (monitor_api.py) — trạng thái chỉ có
// ok/down/unknown/not_configured; uptime_ms là số thật ở Postgres
// (now() - pg_postmaster_start_time() qua kết nối Postgres), null ở dịch vụ
// chưa có nguồn thời gian khởi động; id trình duyệt là "kaggle_browser"
// thay vì "kaggle-browser".
// GET /api/monitor/services trả CÙNG shape nhưng ĐÃ chuẩn hóa (xem
// monitor_api.normalize_service): status healthy/error/unknown, id
// 'kaggle-browser', last_error là chuỗi, uptime_seconds = uptime_ms / 1000.
// Cả hai dạng đều đi qua normalizeServices — hàm đó phải idempotent (xem dưới).
type MonitorPageData = {
  services: {
    id: string
    status: string
    latency_ms: number | null
    uptime_ms?: number | null
    uptime_seconds?: number | null
    uptime_note?: string | null
    last_error: { at?: string; message?: string } | string | null
    detail?: string | null
  }[]
  edges?: {
    from: string
    to: string
    label?: string | null
    evidence?: string | null
  }[]
  /** Trần chi phí toàn hệ gộp trong payload: {system, progress} cùng
   *  hình dạng endpoint limits của trang Cài đặt, hoặc null khi BE đọc
   *  limits lỗi (BE degrade, không 500). Kiểu unknown có chủ đích —
   *  normalizeLimits kiểm tra phòng thủ trước khi bảng chi phí dùng. */
  limits?: unknown
}


/** Chuẩn hóa danh sách cạnh BE: đổi id, chỉ giữ cạnh nối node đã biết, không
 *  tự bịa thêm. Trả null khi BE không kèm cạnh (caller dùng fallback). */
function normalizeEdges(edges: MonitorPageData['edges']): ServiceEdge[] | null {
  if (!edges) return null
  const known = new Set(SERVICE_DEFS.map((d) => d.id))
  return edges
    .map((e) => ({
      from: normalizeId(e.from),
      to: normalizeId(e.to),
      label: e.label ?? '',
      evidence: e.evidence ?? '',
    }))
    .filter((e) => known.has(e.from) && known.has(e.to))
}

function normalizeMonitorPage(data: MonitorPageData): MonitorGraphData {
  return {
    services: normalizeServices(data.services),
    // Chỉ render cạnh BE trả về, đúng đầu mút đã biết — không tự bịa thêm.
    edges: normalizeEdges(data.edges) ?? [],
    // Trần chi phí gộp trong cùng payload — chuẩn hóa phòng thủ, hỏng
    // thì undefined (bảng chi phí suy ngưỡng như khi fetch limits lỗi).
    limits: normalizeLimits(data.limits),
  }
}


/** Đồ thị giám sát từ BE: thử /api/monitor-page trước (dịch vụ + cạnh), rồi
 *  /api/monitor/services (dịch vụ ĐÃ chuẩn hóa + cạnh — xem normalizeServices,
 *  idempotent nên cùng hàm chuẩn hóa được cả hai dạng). null khi cả hai đều
 *  chưa có — trang vẫn chạy bằng deriveServices (fallback, ghi rõ ở
 *  Monitor.tsx). */
export async function fetchMonitorGraph(): Promise<MonitorGraphData | null> {
  try {
    const page = await get<MonitorPageData>('/api/monitor-page')
    if (page && Array.isArray(page.services)) return normalizeMonitorPage(page)
  } catch {
    /* chưa có endpoint này: thử contract riêng */
  }
  try {
    const services = await get<MonitorPageData>('/api/monitor/services')
    if (services && Array.isArray(services.services))
      return {
        services: normalizeServices(services.services),
        edges: normalizeEdges(services.edges),
        // Nhánh dự phòng không kèm limits (endpoint services chỉ trả
        // services + edges) → undefined, bảng chi phí suy ngưỡng như khi
        // fetch limits lỗi trước đây.
        limits: normalizeLimits(services.limits),
      }
  } catch {
    /* chưa có endpoint này: caller dùng fallback deriveServices */
  }
  return null
}

/** Chỉ phần dịch vụ của fetchMonitorGraph (giữ cho code cũ dùng được). */
export async function fetchServices(): Promise<ServicesData | null> {
  const graph = await fetchMonitorGraph()
  return graph?.services ?? null
}

// ---------------------------------------------------------------------------
// Suy trạng thái node từ dữ liệu thật hiện có.
function doctorStatus(
  doctor: DoctorData | undefined,
  checkName: string,
): { status: ServiceStatus; check: string; lastError: string | null; fix: string | null } {
  if (!doctor) return { status: 'unknown', check: checkName, lastError: null, fix: null }
  if ((doctor.ok ?? []).includes(checkName)) return { status: 'healthy', check: checkName, lastError: null, fix: null }
  const problem = (doctor.problems ?? []).find((p) => p.check === checkName)
  if (!problem) return { status: 'unknown', check: checkName, lastError: null, fix: null }
  return {
    status: problem.status === 'lỗi' ? 'error' : 'slow',
    check: checkName,
    // detail/fix là chữ BE (doctor.py) — dịch theo mẫu khi EN (Monitor.i18n.ts).
    lastError: translateBeText(problem.detail) || null,
    fix: translateBeText(problem.fix) || null,
  }
}

/** Ghi chú Chi tiết khi suy từ doctor: nêu đúng kiểm tra nào đạt/không đạt;
 *  nội dung lỗi cụ thể nằm ở cột Lỗi gần nhất (problem.detail). */
function doctorNote(s: { status: ServiceStatus; check: string }): string {
  const check = translateCheckName(s.check)
  if (s.status === 'healthy') return translate('monitor.note.doctor-ok', { check })
  if (s.status === 'error') return translate('monitor.note.doctor-error', { check })
  if (s.status === 'slow') return translate('monitor.note.doctor-warn', { check })
  return translate('monitor.note.doctor-none', { check })
}

/** Ghi chú Chi tiết cho nhóm worker khi suy từ /api/monitor. `groupEmpty`
 *  phân biệt hai nguyên nhân cùng badge Tắt: chưa cấu hình worker nào vs
 *  đã cấu hình nhưng tắt hết (V6-7 — cùng phân biệt với BE). */
function workerGroupNote(status: ServiceStatus, groupEmpty = false): string {
  switch (status) {
    case 'healthy':
      return translate('monitor.note.worker-alive')
    case 'slow':
      return translate('monitor.note.worker-slow')
    case 'off':
      return translate(groupEmpty ? 'monitor.note.worker-off-none' : 'monitor.note.worker-off-all')
    default:
      return translate('monitor.note.worker-off-none')
  }
}

/** Trạng thái gộp của một nhóm worker: tắt hết → off; có worker sống → healthy;
 *  chỉ còn worker tắt/bật lỗi → slow; không có worker loại đó → off khi dữ liệu
 *  monitor ĐÃ về (biết chắc là chưa cấu hình — khớp not_configured → off của
 *  đường BE, V6-7), unknown khi monitor chưa về (chưa biết, không đoán). */
function aggregateWorkers(workers: MonitorWorker[], types: string[], monitorLoaded: boolean): ServiceStatus {
  const group = workers.filter((w) => types.includes(w.type))
  if (!group.length) return monitorLoaded ? 'off' : 'unknown'
  if (group.every((w) => !w.enabled)) return 'off'
  if (group.some((w) => w.alive)) return 'healthy'
  return 'slow'
}

export function deriveServices(
  doctor: DoctorData | undefined,
  monitor: MonitorData | undefined,
  alerts: AlertsData | undefined,
  services: ServicesData | null,
): ServiceNode[] {
  const byId = new Map((services?.services ?? []).map((s) => [s.id, s]))
  const workers = monitor?.workers ?? []
  return SERVICE_DEFS.map((def) => {
    const direct = byId.get(def.id)
    if (direct) {
      return {
        ...def,
        label: nodeLabel(def.id, def.label),
        status: direct.status,
        latencyMs: direct.latency_ms,
        uptimeSeconds: direct.uptime_seconds,
        // Node đỏ mà probe không ghi last_error riêng (vd Trình duyệt Kaggle
        // thiếu Chromium: BE chỉ ghi nguyên nhân ở detail) thì Lỗi gần nhất
        // phải là nguyên nhân đó — hiện "Không có" cạnh badge Lỗi là sai.
        // detail/last_error là chữ BE (monitor_api.py) — dịch theo mẫu khi
        // EN (Monitor.i18n.ts, Pha 3 vòng 3 mảng B).
        lastError: translateBeText(direct.last_error ?? (direct.status === 'error' ? direct.detail : null)),
        fix: null,
        note: translateBeText(direct.detail),
      }
    }
    // Chưa có endpoint dịch vụ: suy từ doctor / monitor / alerts. Ghi chú
    // Chi tiết nêu đúng nguồn + nguyên nhân của từng node (kiểm tra doctor
    // nào, nhóm worker ra sao) thay vì một câu chung cho mọi node (V6-4).
    const base: ServiceNode = {
      ...def,
      label: nodeLabel(def.id, def.label),
      status: 'unknown',
      latencyMs: null,
      uptimeSeconds: null,
      lastError: null,
      fix: null,
      note: translate('monitor.note.unmeasured'),
    }
    switch (def.id) {
      case 'gateway': {
        const s = doctorStatus(doctor, 'gateway')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: doctorNote(s) }
      }
      case 'web': {
        const s = doctorStatus(doctor, 'giao diện web')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: doctorNote(s) }
      }
      case 'temporal': {
        const s = doctorStatus(doctor, 'temporal')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: doctorNote(s) }
      }
      case 'sandbox': {
        // doctor ghi 3 check: "docker", "sandbox image", "sandbox network".
        const names = ['docker', 'sandbox image', 'sandbox network']
        const found = names.map((n) => doctorStatus(doctor, n)).filter((s) => s.status !== 'unknown')
        if (!found.length) return { ...base, note: translate('monitor.note.sandbox-none') }
        const worst = found.find((s) => s.status === 'error') ?? found.find((s) => s.status === 'slow') ?? found[0]
        return { ...base, status: worst.status, lastError: worst.lastError, fix: worst.fix, note: doctorNote(worst) }
      }
      case 'kaggle-browser': {
        const s = doctorStatus(doctor, 'trình duyệt Kite')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: doctorNote(s) }
      }
      case 'relay': {
        const s = aggregateWorkers(workers, ['openai', 'anthropic'], monitor !== undefined)
        return { ...base, status: s, note: workerGroupNote(s, !workers.some((w) => w.type === 'openai' || w.type === 'anthropic')) }
      }
      case 'runpod': {
        const s = aggregateWorkers(workers, ['runpod'], monitor !== undefined)
        return { ...base, status: s, note: workerGroupNote(s, !workers.some((w) => w.type === 'runpod')) }
      }
      case 'kaggle': {
        const s = aggregateWorkers(workers, ['kaggle'], monitor !== undefined)
        const quotaDetail = quotaDetailFor(monitor?.gpu_quota, workers.find((w) => w.type === 'kaggle')?.id ?? '')
        const note = workerGroupNote(s, !workers.some((w) => w.type === 'kaggle'))
        return {
          ...base,
          status: s,
          note: quotaDetail
            ? `${note} ${translate('monitor.health.quota-gpu', { value: translateBeText(quotaDetail) ?? quotaDetail })}`
            : note,
        }
      }
      case 'ntfy': {
        if (alerts === undefined) return { ...base, note: translate('monitor.note.ntfy-no-data') }
        return {
          ...base,
          // Chưa cấu hình = Tắt (khớp not_configured → off của đường BE,
          // V6-7); hệ quả (cảnh báo không về điện thoại) nằm ở Lỗi gần nhất.
          status: alerts.ntfy_configured ? 'healthy' : 'off',
          lastError: alerts.ntfy_configured ? null : translate('monitor.alerts.ntfy-missing'),
          note: translate(alerts.ntfy_configured ? 'monitor.note.ntfy-on' : 'monitor.note.ntfy-off'),
        }
      }
      case 'postgres':
      case 'knowledge':
        return { ...base, note: translate('monitor.note.no-monitor-data') }
      default:
        return base
    }
  })
}

/** Chi tiết quota GPU của một worker (xem Monitor.tsx cũ): payload có 2 dạng. */
export function quotaDetailFor(quota: unknown, workerId: string): string | null {
  if (quota == null || typeof quota !== 'object' || !workerId) return null
  const v = (quota as Record<string, unknown>)[workerId]
  if (typeof v === 'string') return v || null
  if (v != null && typeof v === 'object') {
    const detail = (v as Record<string, unknown>).detail
    return typeof detail === 'string' && detail ? detail : null
  }
  return null
}

// ---------------------------------------------------------------------------
// Bảng duy nhất "Chi phí, ngưỡng & cảnh báo": 1 dòng / worker + Gateway + Toàn hệ thống.
export type ThresholdState = 'none' | 'below' | 'touched' | 'over'

export type CostRow = {
  id: string
  label: string
  kind: string
  /** Chi phí kèm cách tính / mức dùng (chuỗi thật từ /api/monitor). */
  cost: string
  /** Ngưỡng cảnh báo đã đặt (trần relay + rule) hoặc "—" khi chưa đặt. */
  threshold: string
  thresholdState: ThresholdState
  /** Cảnh báo gần nhất: "thời gian — nội dung" hoặc "—". */
  latestAlert: string
}

function metricLabel(metric: string): string {
  switch (metric) {
    case 'cost_day_pct':
      return translate('monitor.metric.cost-day-pct')
    case 'cost_month_pct':
      return translate('monitor.metric.cost-month-pct')
    case 'kaggle_quota_pct':
      return translate('monitor.metric.kaggle-quota-pct')
    case 'runpod_month_usd':
      return translate('monitor.metric.runpod-month-usd')
    default:
      return metric
  }
}

function metricValue(w: MonitorWorker, metric: string): number | null {
  switch (metric) {
    case 'cost_day_pct':
      return w.relay?.cap_pct_day ?? null
    case 'cost_month_pct':
      return w.relay?.cap_pct_month ?? null
    case 'kaggle_quota_pct':
      return w.kaggle?.pct_used ?? null
    case 'runpod_month_usd':
      return w.runpod?.cost_month_usd ?? null
    default:
      return null
  }
}

function formatMetricValue(metric: string, value: number): string {
  return metric === 'runpod_month_usd' ? `$${value.toFixed(2)}` : `${value.toFixed(1)}%`
}

/** So với ngưỡng: ≥ ngưỡng → Vượt; ≥ 80% ngưỡng → Đã chạm; dưới → Chưa chạm.
 *  Chưa đặt ngưỡng nào → 'none'. */
function thresholdStateFor(w: MonitorWorker, rules: AlertRule[]): ThresholdState {
  let state: ThresholdState = 'none'
  const consider = (value: number | null, threshold: number) => {
    if (value == null) return
    if (value >= threshold) state = 'over'
    else if (state !== 'over' && value >= threshold * 0.8) state = 'touched'
    else if (state === 'none') state = 'below'
  }
  if (w.relay?.caps.daily_usd != null) consider(w.relay.cap_pct_day, 100)
  if (w.relay?.caps.monthly_usd != null) consider(w.relay.cap_pct_month, 100)
  for (const r of rules) {
    if (!r.enabled || r.worker_id !== w.id) continue
    consider(metricValue(w, r.metric), r.threshold)
  }
  return state
}

function workerCostText(w: MonitorWorker): string {
  const parts: string[] = []
  if (w.relay) {
    parts.push(
      translate('monitor.cost.relay-line', {
        month: w.spend.month_usd.toFixed(2),
        pin: w.relay.price.input,
        pout: w.relay.price.output,
        today: w.spend.today_usd.toFixed(2),
      }),
    )
  }
  if (w.kaggle) {
    const usedH = (w.kaggle.used_gpu_seconds / 3600).toFixed(1)
    const quotaH = (w.kaggle.quota_gpu_seconds / 3600).toFixed(0)
    parts.push(
      translate('monitor.cost.kaggle-quota', {
        used: usedH,
        quota: quotaH,
        pct: w.kaggle.pct_used != null ? ` (${w.kaggle.pct_used}%)` : '',
      }),
    )
  }
  if (w.runpod) {
    parts.push(
      translate('monitor.cost.runpod-line', {
        cost: w.runpod.cost_month_usd.toFixed(2),
        hours: w.runpod.running_hours_month.toFixed(1),
        price: w.runpod.price_hour,
      }),
    )
  }
  if (!parts.length)
    parts.push(
      translate('monitor.cost.month-today', {
        month: w.spend.month_usd.toFixed(2),
        today: w.spend.today_usd.toFixed(2),
      }),
    )
  return parts.join('; ')
}

function workerThresholdText(w: MonitorWorker, rules: AlertRule[]): string {
  const parts: string[] = []
  if (w.relay?.caps.daily_usd != null) parts.push(translate('monitor.cost.cap-day-line', { value: w.relay.caps.daily_usd }))
  if (w.relay?.caps.monthly_usd != null)
    parts.push(translate('monitor.cost.cap-month-line', { value: w.relay.caps.monthly_usd }))
  for (const r of rules) {
    if (r.worker_id !== w.id) continue
    parts.push(
      `${metricLabel(r.metric)} ${formatMetricValue(r.metric, r.threshold)}${r.enabled ? '' : translate('monitor.cost.rule-off')}`,
    )
  }
  return parts.length ? parts.join('; ') : '—'
}

/** Giới hạn toàn hệ gộp trong payload monitor-page (trường `limits`: khối
 * system + progress cùng hình dạng endpoint limits của trang Cài đặt, đã
 * chuẩn hóa qua normalizeLimits ở monitorNormalize.ts) — hàng "Toàn hệ
 * thống" của bảng chi phí đọc ngưỡng ở đây như demo (catalog §9: "Chi
 * tháng đạt 80% trần $150 · chi ngày vượt $10"). Trước Pha 2 vòng 3 hàng
 * tổng luôn ghi ngưỡng "—" và trạng thái suy từ alerts_active nên đặt trần
 * hệ thống ở Cài đặt xong bảng Giám sát vẫn không thấy ngưỡng nào; từ
 * V4-8b trang không fetch endpoint limits riêng nữa mà đọc bản gộp này
 * (cùng poll 30s với đồ thị). */
export type SystemLimitsInput = FoldedSystemLimits

function systemThreshold(limits: SystemLimitsInput | undefined, monitor: MonitorData): { text: string; state: ThresholdState } {
  if (!limits || (limits.daily_usd == null && limits.monthly_usd == null)) {
    return { text: '—', state: monitor.alerts_active > 0 ? 'over' : 'none' }
  }
  const parts: string[] = []
  if (limits.monthly_usd != null)
    parts.push(translate('monitor.system.month-warn', { pct: limits.warn_pct, cap: limits.monthly_usd }))
  if (limits.daily_usd != null) parts.push(translate('monitor.system.day-over', { cap: limits.daily_usd }))
  let state: ThresholdState = 'below'
  if (limits.daily_usd != null && monitor.totals.today_usd > limits.daily_usd) state = 'over'
  else if (limits.spend_month_pct != null && limits.spend_month_pct >= 100) state = 'over'
  else if (limits.spend_month_pct != null && limits.spend_month_pct >= limits.warn_pct) state = 'touched'
  else if (monitor.alerts_active > 0) state = 'over'
  return { text: parts.join(' · '), state }
}

export function buildCostRows(
  monitor: MonitorData,
  alerts: AlertsData | undefined,
  limits?: SystemLimitsInput,
): CostRow[] {
  const rules = alerts?.rules ?? []
  const history = alerts?.history ?? []
  const latestFor = (workerId: string | null): string => {
    const entries = workerId == null ? history : history.filter((h) => h.worker_id === workerId)
    const last = entries[entries.length - 1]
    if (!last) return '—'
    const when = last.at ? new Date(last.at).toLocaleString(getLanguage() === 'en' ? 'en-US' : 'vi-VN') : ''
    // message là chữ BE (monitor_alerts.alert_message) — dịch theo mẫu khi EN.
    const message =
      translateBeText(last.message) ||
      translate('monitor.cost.alert-value', {
        metric: metricLabel(last.metric),
        value: formatMetricValue(last.metric, last.value),
        threshold: formatMetricValue(last.metric, last.threshold),
      })
    return `${when} — ${message}`
  }
  const rows: CostRow[] = monitor.workers.map((w) => ({
    id: w.id,
    label: w.label || w.id,
    kind: w.type,
    cost: workerCostText(w),
    threshold: workerThresholdText(w, rules),
    thresholdState: thresholdStateFor(w, rules),
    latestAlert: latestFor(w.id),
  }))
  rows.push({
    id: 'gateway',
    label: 'Gateway',
    kind: translate('monitor.cost.kind-service'),
    cost: '—',
    threshold: '—',
    thresholdState: 'none',
    latestAlert: latestFor(null),
  })
  const sys = systemThreshold(limits, monitor)
  rows.push({
    id: 'total',
    label: translate('monitor.cost.total-label'),
    kind: translate('monitor.cost.kind-total'),
    cost: translate('monitor.cost.month-today', {
      month: monitor.totals.month_usd.toFixed(2),
      today: monitor.totals.today_usd.toFixed(2),
    }),
    threshold: sys.text,
    thresholdState: sys.state,
    latestAlert: latestFor(null),
  })
  return rows
}

// Nhãn trạng thái ngưỡng theo ngôn ngữ: thresholdLabel() ở đầu file
// (khóa i18n `monitor.threshold.*`) — THRESHOLD_STATE_LABEL cứng cũ đã gỡ
// cùng STATUS_LABEL (Pha 3 vòng 3, mảng B).

export const THRESHOLD_STATE_COLOR: Record<ThresholdState, string> = {
  none: 'gray',
  below: 'teal',
  touched: 'yellow',
  over: 'red',
}

// Màu chip đúng demo (.sev — đo thật từ file demo, xem
// lanes/giam-sat-fix-map.md §2.2): nền TRONG SUỐT (không fill), viền 1px +
// chữ theo trạng thái. Ghi đè 3 biến của Mantine Badge qua prop `vars` của
// Badge — `vars` của user thắng varsResolver của Mantine (useStyles mergeVars),
// trong khi ghi đè bằng CSS thường KHÔNG thắng được vì Mantine đặt 3 biến này
// bằng inline style. `color` + `variant="light"` ở dưới chỉ còn là dự phòng
// khi `vars` không áp được.
//   Xanh (Khỏe / Chưa chạm): viền #2f5a3e, chữ #7ed6a8
//   Vàng (Chậm / Đã chạm):   viền #6b5420, chữ #f0c169
//   Đỏ (Lỗi / Vượt):         viền #5a2b2b, chữ #f08383
//   Mặc định (Tắt / Chưa rõ / Chưa đặt ngưỡng): viền #34345e, chữ #c9c9ff
const CHIP_OK = { '--badge-bg': 'transparent', '--badge-bd': '1px solid #2f5a3e', '--badge-color': '#7ed6a8' }
const CHIP_WARN = { '--badge-bg': 'transparent', '--badge-bd': '1px solid #6b5420', '--badge-color': '#f0c169' }
const CHIP_ERR = { '--badge-bg': 'transparent', '--badge-bd': '1px solid #5a2b2b', '--badge-color': '#f08383' }
const CHIP_DEFAULT = { '--badge-bg': 'transparent', '--badge-bd': '1px solid #34345e', '--badge-color': '#c9c9ff' }

export const STATUS_CHIP_VARS: Record<ServiceStatus, Record<string, string>> = {
  healthy: CHIP_OK,
  slow: CHIP_WARN,
  error: CHIP_ERR,
  off: CHIP_DEFAULT,
  unknown: CHIP_DEFAULT,
}

export const THRESHOLD_CHIP_VARS: Record<ThresholdState, Record<string, string>> = {
  none: CHIP_DEFAULT,
  below: CHIP_OK,
  touched: CHIP_WARN,
  over: CHIP_ERR,
}
