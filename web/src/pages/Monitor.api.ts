// Trang Giám sát — dữ liệu + contract riêng của trang (không sửa web/src/api.ts).
//
// Endpoint thật đang dùng:
//   GET /api/monitor          — chi phí/quota từng worker, số cảnh báo đang vượt (Gói 8)
//   GET /api/system/doctor    — kiểm tra sức khỏe: {ok: string[], problems: [{check, status, detail, fix}], gpu_quota}
//   GET /api/monitor/alerts   — rule ngưỡng + lịch sử cảnh báo + ntfy_configured
//   GET /api/monitor-page     — 11 dịch vụ + 18 cạnh có hướng kèm evidence +
//     bảng gộp chi phí/ngưỡng/cảnh báo (poc/kaggle_worker/web/monitor_api.py;
//     router chưa mount vào app.py lúc viết file này — wave tích hợp mount)
//   GET /api/monitor/services — 11 dịch vụ như trên, không có cạnh (cùng router;
//     endpoint dự phòng để fetchServices() không rơi về deriveServices).
//
// Danh sách cạnh CHUẨN là của BE (/api/monitor-page, 18 cạnh có hướng, mỗi
// cạnh kèm evidence là code chứng minh quan hệ). FE KHÔNG tự định nghĩa danh
// sách cạnh: chỉ render đúng cạnh BE trả về (xem fetchMonitorGraph). Khi
// endpoint chưa có, bản đồ vẽ node không có đường nối + ghi rõ là fallback
// (xem Monitor.tsx) — không bịa thêm cạnh nào.
//   Cho tới khi có endpoint thật, FE suy trạng thái từ 3 endpoint trên (xem
//   deriveServices): phản hồi ms + thời gian chạy hiện "—" kèm ghi chú, KHÔNG bịa số.
import { get } from '../api'

// ---------------------------------------------------------------------------
// Trạng thái node: xanh Khỏe, vàng Chậm/cảnh báo, đỏ Lỗi/Dừng, xám Tắt.
// 'unknown' vẽ màu xám như Tắt nhưng khung chi tiết ghi rõ "chưa rõ" + lý do
// (BE chưa có nguồn trạng thái cho dịch vụ đó) — không gán bừa Khỏe hay Lỗi.
export type ServiceStatus = 'healthy' | 'slow' | 'error' | 'off' | 'unknown'

export const STATUS_COLOR: Record<ServiceStatus, string> = {
  healthy: '#20c997',
  slow: '#fab005',
  error: '#fa5252',
  off: '#868e96',
  unknown: '#868e96',
}

export const STATUS_LABEL: Record<ServiceStatus, string> = {
  healthy: 'Khỏe',
  slow: 'Chậm / cảnh báo',
  error: 'Lỗi / dừng',
  off: 'Tắt',
  unknown: 'Chưa rõ',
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
// FE không định nghĩa danh sách cạnh — chỉ render đúng cạnh BE trả về.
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
  /** null khi chỉ lấy được /api/monitor/services (endpoint này không trả cạnh). */
  edges: ServiceEdge[] | null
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
// last_error là chuỗi, uptime_seconds luôn null (BE chưa có dữ liệu thật).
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

// Payload của GET /api/monitor-page (monitor_api.py, router chưa mount lúc viết
// file này) — trạng thái chỉ có ok/down/unknown/not_configured; uptime_ms luôn
// null (BE cũng chưa có dữ liệu thật về thời gian chạy); id trình duyệt là
// "kaggle_browser" thay vì "kaggle-browser".
type MonitorPageData = {
  services: {
    id: string
    status: string
    latency_ms: number | null
    uptime_ms: number | null
    uptime_note?: string | null
    last_error: { at?: string; message?: string } | null
    detail?: string | null
  }[]
  edges?: {
    from: string
    to: string
    label?: string | null
    evidence?: string | null
  }[]
}

const normalizeId = (id: string) => (id === 'kaggle_browser' ? 'kaggle-browser' : id)

function normalizeMonitorPage(data: MonitorPageData): MonitorGraphData {
  const known = new Set(SERVICE_DEFS.map((d) => d.id))
  return {
    services: normalizeServices(data.services),
    // Chỉ render cạnh BE trả về, đúng đầu mút đã biết — không tự bịa thêm.
    edges: (data.edges ?? [])
      .map((e) => ({
        from: normalizeId(e.from),
        to: normalizeId(e.to),
        label: e.label ?? '',
        evidence: e.evidence ?? '',
      }))
      .filter((e) => known.has(e.from) && known.has(e.to)),
  }
}

/** Chuẩn hóa danh sách dịch vụ thô của BE (cả /api/monitor-page lẫn
 *  /api/monitor/services đều trả cùng dạng thô: status ok/down/unknown/
 *  not_configured, id 'kaggle_browser', last_error là object, uptime_ms luôn
 *  null). Trước đây chỉ nhánh /api/monitor-page chuẩn hóa, nhánh
 *  /api/monitor/services trả thẳng payload thô về deriveServices — status 'ok'
 *  không có trong STATUS_COLOR (màu node vỡ) và last_error object render thành
 *  "[object Object]" trong khung chi tiết. */
function normalizeServices(services: MonitorPageData['services']): ServicesData {
  const statusOf = (s: string): ServicesData['services'][number]['status'] =>
    s === 'ok' ? 'healthy' : s === 'down' ? 'error' : 'unknown'
  return {
    services: services.map((s) => ({
      id: normalizeId(s.id),
      status: statusOf(s.status),
      latency_ms: typeof s.latency_ms === 'number' ? s.latency_ms : null,
      uptime_seconds: null,
      last_error: s.last_error?.message ?? null,
      detail: s.uptime_note ?? s.detail ?? null,
    })),
  }
}

/** Đồ thị giám sát từ BE: thử /api/monitor-page trước (dịch vụ + cạnh), rồi
 *  /api/monitor/services (chỉ dịch vụ, cạnh null). null khi cả hai đều chưa có
 *  — trang vẫn chạy bằng deriveServices (fallback, ghi rõ ở Monitor.tsx). */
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
      return { services: normalizeServices(services.services), edges: null }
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
): { status: ServiceStatus; lastError: string | null; fix: string | null } {
  if (!doctor) return { status: 'unknown', lastError: null, fix: null }
  if ((doctor.ok ?? []).includes(checkName)) return { status: 'healthy', lastError: null, fix: null }
  const problem = (doctor.problems ?? []).find((p) => p.check === checkName)
  if (!problem) return { status: 'unknown', lastError: null, fix: null }
  return {
    status: problem.status === 'lỗi' ? 'error' : 'slow',
    lastError: problem.detail || null,
    fix: problem.fix || null,
  }
}

/** Trạng thái gộp của một nhóm worker: tắt hết → off; có worker sống → healthy;
 *  chỉ còn worker tắt/bật lỗi → slow; không có worker loại đó → unknown. */
function aggregateWorkers(workers: MonitorWorker[], types: string[]): ServiceStatus {
  const group = workers.filter((w) => types.includes(w.type))
  if (!group.length) return 'unknown'
  if (group.every((w) => !w.enabled)) return 'off'
  if (group.some((w) => w.alive)) return 'healthy'
  return 'slow'
}

const NO_SOURCE_NOTE = 'BE chưa có nguồn trạng thái cho dịch vụ này — cần GET /api/monitor/services.'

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
        status: direct.status,
        latencyMs: direct.latency_ms,
        uptimeSeconds: direct.uptime_seconds,
        lastError: direct.last_error,
        fix: null,
        note: direct.detail,
      }
    }
    // Chưa có endpoint dịch vụ: suy từ doctor / monitor / alerts.
    const base: ServiceNode = {
      ...def,
      status: 'unknown',
      latencyMs: null,
      uptimeSeconds: null,
      lastError: null,
      fix: null,
      note: 'Phản hồi + thời gian chạy: BE chưa cung cấp (cần GET /api/monitor/services).',
    }
    switch (def.id) {
      case 'gateway': {
        const s = doctorStatus(doctor, 'gateway')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: s.status === 'unknown' ? NO_SOURCE_NOTE : base.note }
      }
      case 'web': {
        const s = doctorStatus(doctor, 'giao diện web')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: s.status === 'unknown' ? NO_SOURCE_NOTE : base.note }
      }
      case 'temporal': {
        const s = doctorStatus(doctor, 'temporal')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: s.status === 'unknown' ? NO_SOURCE_NOTE : base.note }
      }
      case 'sandbox': {
        // doctor ghi 3 check: "docker", "sandbox image", "sandbox network".
        const names = ['docker', 'sandbox image', 'sandbox network']
        const found = names.map((n) => doctorStatus(doctor, n)).filter((s) => s.status !== 'unknown')
        if (!found.length) return { ...base, note: NO_SOURCE_NOTE }
        const worst = found.find((s) => s.status === 'error') ?? found.find((s) => s.status === 'slow') ?? found[0]
        return { ...base, status: worst.status, lastError: worst.lastError, fix: worst.fix }
      }
      case 'kaggle-browser': {
        const s = doctorStatus(doctor, 'trình duyệt Kite')
        return { ...base, status: s.status, lastError: s.lastError, fix: s.fix, note: s.status === 'unknown' ? NO_SOURCE_NOTE : base.note }
      }
      case 'relay':
        return { ...base, status: aggregateWorkers(workers, ['openai', 'anthropic']) }
      case 'runpod':
        return { ...base, status: aggregateWorkers(workers, ['runpod']) }
      case 'kaggle': {
        const s = aggregateWorkers(workers, ['kaggle'])
        const quotaDetail = quotaDetailFor(monitor?.gpu_quota, workers.find((w) => w.type === 'kaggle')?.id ?? '')
        return { ...base, status: s, note: quotaDetail ? `${base.note} Quota GPU: ${quotaDetail}` : base.note }
      }
      case 'ntfy': {
        if (alerts === undefined) return base
        return {
          ...base,
          status: alerts.ntfy_configured ? 'healthy' : 'slow',
          lastError: alerts.ntfy_configured ? null : 'Chưa cài ntfy: cảnh báo chỉ lưu vào lịch sử, không gửi về điện thoại.',
        }
      }
      case 'postgres':
      case 'knowledge':
        return { ...base, note: NO_SOURCE_NOTE }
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
      return 'chi phí ngày'
    case 'cost_month_pct':
      return 'chi phí tháng'
    case 'kaggle_quota_pct':
      return 'quota Kaggle'
    case 'runpod_month_usd':
      return 'tiền thuê RunPod tháng'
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
      `$${w.spend.month_usd.toFixed(2)}/tháng (giá relay $${w.relay.price.input}/$${w.relay.price.output}, hôm nay $${w.spend.today_usd.toFixed(2)})`,
    )
  }
  if (w.kaggle) {
    const usedH = (w.kaggle.used_gpu_seconds / 3600).toFixed(1)
    const quotaH = (w.kaggle.quota_gpu_seconds / 3600).toFixed(0)
    parts.push(`quota GPU ${usedH}/${quotaH} giờ${w.kaggle.pct_used != null ? ` (${w.kaggle.pct_used}%)` : ''}, 7 ngày qua`)
  }
  if (w.runpod) {
    parts.push(
      `$${w.runpod.cost_month_usd.toFixed(2)}/tháng (${w.runpod.running_hours_month.toFixed(1)} giờ thuê × $${w.runpod.price_hour}/giờ)`,
    )
  }
  if (!parts.length) parts.push(`$${w.spend.month_usd.toFixed(2)}/tháng (hôm nay $${w.spend.today_usd.toFixed(2)})`)
  return parts.join('; ')
}

function workerThresholdText(w: MonitorWorker, rules: AlertRule[]): string {
  const parts: string[] = []
  if (w.relay?.caps.daily_usd != null) parts.push(`trần ngày $${w.relay.caps.daily_usd}`)
  if (w.relay?.caps.monthly_usd != null) parts.push(`trần tháng $${w.relay.caps.monthly_usd}`)
  for (const r of rules) {
    if (r.worker_id !== w.id) continue
    parts.push(`${metricLabel(r.metric)} ${formatMetricValue(r.metric, r.threshold)}${r.enabled ? '' : ' (tắt)'}`)
  }
  return parts.length ? parts.join('; ') : '—'
}

export function buildCostRows(monitor: MonitorData, alerts: AlertsData | undefined): CostRow[] {
  const rules = alerts?.rules ?? []
  const history = alerts?.history ?? []
  const latestFor = (workerId: string | null): string => {
    const entries = workerId == null ? history : history.filter((h) => h.worker_id === workerId)
    const last = entries[entries.length - 1]
    if (!last) return '—'
    const when = last.at ? new Date(last.at).toLocaleString('vi-VN') : ''
    return `${when} — ${last.message || `${metricLabel(last.metric)} ${formatMetricValue(last.metric, last.value)} / ngưỡng ${formatMetricValue(last.metric, last.threshold)}`}`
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
    kind: 'dịch vụ',
    cost: '—',
    threshold: '—',
    thresholdState: 'none',
    latestAlert: latestFor(null),
  })
  rows.push({
    id: 'total',
    label: 'Toàn hệ thống',
    kind: 'tổng',
    cost: `$${monitor.totals.month_usd.toFixed(2)}/tháng (hôm nay $${monitor.totals.today_usd.toFixed(2)})`,
    threshold: '—',
    thresholdState: monitor.alerts_active > 0 ? 'over' : 'below',
    latestAlert: latestFor(null),
  })
  return rows
}

export const THRESHOLD_STATE_LABEL: Record<ThresholdState, string> = {
  none: 'Chưa đặt ngưỡng',
  below: 'Chưa chạm',
  touched: 'Đã chạm',
  over: 'Vượt',
}

export const THRESHOLD_STATE_COLOR: Record<ThresholdState, string> = {
  none: 'gray',
  below: 'teal',
  touched: 'yellow',
  over: 'red',
}
