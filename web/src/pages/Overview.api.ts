// Data for the Overview page only: the polls it owns, plus the pure
// shaping of the numbers it shows. It reuses `get` from api.ts (that file
// stays untouched). Nothing here invents a number: a quota bar only exists
// when the back end returns a real used/max pair.
//
// The Kaggle bar used to parse the `gpu_quota` detail string
// ("còn 10.00h / 30.00h") with a regex — that never matched, because the
// "h" suffix sits between the number and the "/", so the bar never showed.
// The bar now uses the numbers the back end already parsed:
// GET /api/overview/gpu-quota returns used/total SECONDS per Kaggle worker
// (measured from gateway.jsonl over the rolling 7 days, against
// quota.gpu_seconds) — no string parsing on this side at all.
import { get, type Overview, type WorkerRow } from '../api'
import { requireArrayField, requireRecordField } from '../responseShapeLogic'

/** Nhịp poll của trang Tổng quan (Việc 4): chỉ thẻ số liệu (cards — rẻ,
 * trạng thái dùng chung SWR phía BE) giữ 10s. Dữ liệu chính (/api/overview)
 * poll 30s vì thay đổi trạng thái worker/gateway đã được WS đẩy và trang
 * tải lại theo chữ ký status (gatewayStatusSignature). Từ V4-10 cả hai
 * nhịp do một bộ hẹn giờ 10s duy nhất trong Overview.tsx lái (cards mỗi
 * tick, chính mỗi 3 tick; làm mới theo WS gộp cards theo mốc 3s và đặt
 * lại hẹn giờ) — không còn hai chu kỳ độc lập tải trùng /overview/cards.
 * Phần phụ đổi chậm
 * poll thưa hơn và chỉ bắt đầu tải sau khi dữ liệu chính về (trì hoãn ở
 * Overview.tsx): chi theo hãng 30s (số tháng), quota GPU 60s (cửa sổ 7
 * ngày), sự kiện gần đây 60s (WS là nguồn chính, poll chỉ gieo hạt + bù
 * khoảng đứt WS). Trước đây cả năm endpoint cùng poll 10s + bắn đồng thời
 * lúc vào trang. */
export const OVERVIEW_POLL_MS = 10000
export const OVERVIEW_MAIN_POLL_MS = 30000
export const BRAND_SPEND_POLL_MS = 30000
export const GPU_QUOTA_POLL_MS = 60000
export const RECENT_EVENTS_POLL_MS = 60000
export const CHAT_INFO_POLL_MS = 15000

export const getOverview = async (): Promise<Overview> => {
  const data = await get<Overview>('/api/overview')
  requireArrayField(data, 'workers')
  requireRecordField(data, 'spend')
  return data
}
export const getChatInfo = () => get<{ busy?: number }>('/api/chat/info')

/** One Kaggle worker's GPU quota, in seconds — computed by the back end. */
export type GpuQuotaWorker = {
  worker_id: string
  quota_gpu_seconds: number
  used_gpu_seconds: number
  remaining_gpu_seconds: number
  pct_used: number | null
}

/** GET /api/overview/gpu-quota: journal-measured use vs configured total. */
export type GpuQuota = {
  used_seconds: number | null
  total_seconds: number | null
  remaining_seconds: number | null
  window_seconds: number
  workers: GpuQuotaWorker[]
  kaggle_cli: Record<string, { status: string; detail: string }> | null
  note: string | null
}

/** The back end's parsed GPU quota (404 until the overview router is
 *  mounted — the caller then simply has no quota data, no bar is drawn). */
export const getGpuQuota = () => get<GpuQuota>('/api/overview/gpu-quota')

/** One journal event as GET /api/overview/recent-events returns it
 * (newest first, at most 14): the store's `recent_events` over
 * gateway.jsonl. `ts` is epoch seconds; `at` is the ISO timestamp. The
 * record carries no `tool`/`event`/`detail`/`task_id` — only the fields
 * the hub block shows. */
export type RecentEventRecord = {
  ts: number | null
  at: string | null
  worker: string | null
  model: string | null
  tag: string | null
  outcome: string | null
  run_s: number | null
  queue_s: number | null
  error: string | null
}

/** GET /api/overview/recent-events: the journal's newest events, so the
 * block is filled on load instead of waiting for a live WS event. */
export const getRecentEvents = () =>
  get<{ events: RecentEventRecord[] }>('/api/overview/recent-events')

/** One brand row of GET /api/overview/spend-by-brand: this month's spend
 * grouped by brand from the ledger itself (not from the worker rows) —
 * spend of a worker deleted from config is grouped under "Đã xóa" there
 * instead of silently disappearing from the brand block (FIX-2, syn). */
export type SpendByBrandRow = {
  brand: string
  today_usd: number
  month_usd: number
  workers: string[]
}

/** GET /api/overview/spend-by-brand: the ledger's own brand grouping. */
export const getSpendByBrand = () =>
  get<{ brands: SpendByBrandRow[]; note: string | null }>('/api/overview/spend-by-brand')

/** Spend by brand this month, highest first (from the workers' real spend). */
export function brandSpendTotals(workers: WorkerRow[]): [string, number][] {
  const totals = new Map<string, number>()
  for (const w of workers) totals.set(w.brand, (totals.get(w.brand) ?? 0) + w.spend.month_usd)
  return [...totals.entries()].sort((a, b) => b[1] - a[1])
}

export type QuotaUnit = 'gpu-hours-week' | 'usd-month' | 'usd-day'

export type QuotaBar = { used: number; max: number; unit: QuotaUnit }

/** A number with no trailing zeros: 30, 12.5, 0.0001. */
export function trimNum(n: number): string {
  const fixed = Math.abs(n) < 1 ? n.toFixed(4) : n.toFixed(2)
  return fixed.replace(/\.?0+$/, '') || '0'
}

/** The real quota behind one worker's info-box bar, or null when the back
 *  end gives no used/max pair. A Kaggle worker takes its bar from the
 *  back end's per-worker GPU seconds (seconds → hours, the bar's unit is
 *  still GPU-hours/week); an API worker uses its USD caps against real
 *  spend; a RunPod pod has no pair. The box then shows no bar rather than
 *  a made-up one. The lead agent has no quota source at all, so it never
 *  gets a bar either. */
export function workerQuota(w: WorkerRow, gpuQuota: GpuQuota | null | undefined): QuotaBar | null {
  if (gpuQuota) {
    const entry = gpuQuota.workers?.find((x) => x.worker_id === w.id)
    if (entry && entry.quota_gpu_seconds > 0) {
      return { used: entry.used_gpu_seconds / 3600, max: entry.quota_gpu_seconds / 3600, unit: 'gpu-hours-week' }
    }
  }
  const caps = w.api?.caps
  const monthly = caps?.monthly_usd
  if (monthly != null && monthly > 0) return { used: w.spend.month_usd, max: monthly, unit: 'usd-month' }
  const daily = caps?.daily_usd
  if (daily != null && daily > 0) return { used: w.spend.today_usd, max: daily, unit: 'usd-day' }
  return null
}
