// Trang Cài đặt — gọi API thật của Kite, không sửa web/src/api.ts.
//
// Endpoint THẬT (đã đọc từ poc/kaggle_worker/web/app.py, workers.py,
// monitor.py, monitor_alerts.py ở base b488932, cộng router mới
// poc/kaggle_worker/web/settings_api.py — mount vào app.py ở lane tích hợp):
//   GET  /api/settings            {ntfy, gateway, version, state_dir, confirm_codes_on_web}
//   POST /api/settings/ntfy/test
//   POST /api/auth/password       {current, new, code} — code là mã 2FA 6 số, mật khẩu >= 12 ký tự
//   POST /api/auth/totp/begin    {password, code} -> {secret, uri}
//   POST /api/auth/totp/confirm  {code} -> {ok, recovery_codes} — 8 mã
//     (security.RECOVERY_COUNT = 8)
//   POST /api/settings/recovery-codes {password, code} -> {recovery_codes, count} — 10 mã
//     (settings_api.RECOVERY_CODE_COUNT = 10). 10 vs 8 là khác biệt cố tình
//     (quyết định của parent 30/11): tái sinh mã trả 10, xác nhận TOTP lần
//     đầu trả 8. UI hiển thị đúng số lượng API trả về, KHÔNG hard-code 8 hay 10.
//   GET/PUT /api/settings/notifications {enabled, near_cap_pct, url?}
//     — near_cap_pct 0..100, url là topic ntfy (ghi vào secret file 0600,
//     KHÔNG bao giờ trả về client); tắt giữ lại secret file.
//   GET  /api/settings/backup    config đã redact, tải về dạng file JSON
//   GET/PUT /api/settings/limits {providers: [{id, daily_usd, monthly_usd,
//     kaggle_quota_hours}]} — trần USD chỉ worker relay, quota GPU giờ
//     (0..168) chỉ worker Kaggle; áp dụng sau khi khởi động lại gateway.
//   GET  /api/monitor            workers[]: spend + relay.caps + kaggle.quota
//   GET  /api/workers            {gateway_up, workers: WorkerRow[]}
//   PATCH /api/workers/{id}      {daily_cap, monthly_cap} — chỉ worker relay; null = gỡ trần
//   GET/POST/DELETE /api/monitor/alerts, POST /api/monitor/alerts/check
//   POST /api/system/restart     {services, force} — 409 khi có task LEASED mà force=false
//   POST /api/auth/logout-others -> {dropped} — đăng xuất mọi phiên khác, giữ phiên này
//   GET  /api/auth/me            {username, csrf, sessions: [{id, created_at, last_seen, ip, agent}]}
//   GET  /api/system/update      kế hoạch cập nhật {behind, commits, head, target, dirty}
//     (deploy compose: {deploy: 'compose', stack: {state, auto, current, last}})
//   POST /api/system/update      chạy cập nhật -> {started, queued} / {updated, tests} / lỗi
//   GET  /api/system/cleanup?days=7 -> {folders, size, biggest[], removed: false}
//   POST /api/system/cleanup     {days} -> {removed: true, freed, errors}
//   (4 mục đưa lại 30/11 theo quyết định 5b: đăng xuất nơi khác, cập nhật,
//   dọn dẹp, restart kite-workflow-worker — đều là endpoint cũ trong app.py,
//   không qua settings_api.py.)
//
// Endpoint CHƯA CÓ — xem MISSING_BACKEND cuối file: chỉ còn tắt 2FA.
// UI chỉ hiện trạng thái thật, không giả vờ lưu được.

import { del, get, patch, post, put, qs, ApiError, type WorkerRow } from '../api'

export type { WorkerRow }

export type SettingsInfo = {
  ntfy: boolean
  gateway: { host: string; port: number; public_url?: string | null }
  version?: { commit?: string | null; subject?: string | null; date?: string | null }
  state_dir?: string
  confirm_codes_on_web?: boolean
}

export type AlertMetric = 'cost_day_pct' | 'cost_month_pct' | 'kaggle_quota_pct' | 'runpod_month_usd'

export type AlertRule = {
  id: string
  worker_id: string
  metric: string
  threshold: number
  enabled: boolean
  created_at?: string | null
}

export type MonitorWorker = {
  id: string
  label?: string | null
  type: string
  spend: { today_usd: number; month_usd: number }
  relay?: { caps: { daily_usd?: number | null; monthly_usd?: number | null }; cap_pct_day?: number | null; cap_pct_month?: number | null } | null
  kaggle?: { quota_gpu_seconds: number; used_gpu_seconds: number; remaining_gpu_seconds: number; pct_used?: number | null } | null
  runpod?: { price_hour?: number | null; cost_month_usd?: number | null } | null
}

export type MonitorData = {
  workers: MonitorWorker[]
  totals?: { today_usd: number; month_usd: number }
  alerts_active?: number
}

// ---------------------------------------------------------------- tài khoản
export const getSettings = () => get<SettingsInfo>('/api/settings')

export const testNtfy = () => post<{ sent: boolean }>('/api/settings/ntfy/test')

export function changePassword(body: { current: string; next: string; code: string }) {
  return post<{ ok: boolean; other_sessions_closed?: number }>('/api/auth/password', {
    current: body.current,
    new: body.next,
    code: body.code,
  })
}

export function totpBegin(body: { password: string; code: string }) {
  return post<{ secret: string; uri: string }>('/api/auth/totp/begin', body)
}

export function totpConfirm(code: string) {
  return post<{ ok: boolean; recovery_codes?: string[] }>('/api/auth/totp/confirm', { code })
}

/** Tái sinh mã khôi phục — POST /api/settings/recovery-codes. Trả 10 mã
 *  (RECOVERY_CODE_COUNT), khác 8 mã của totp/confirm lần đầu; UI hiển thị
 *  đúng `recovery_codes` trả về, không hard-code số lượng. */
export function regenerateRecoveryCodes(body: { password: string; code: string }) {
  return post<{ ok: boolean; recovery_codes: string[]; count: number }>('/api/settings/recovery-codes', body)
}

/** Đăng xuất mọi phiên khác, giữ phiên đang dùng — POST /api/auth/logout-others
 *  (app.py:641). Trả {dropped} là số phiên đã đóng. */
export function logoutOthers() {
  return post<{ dropped: number }>('/api/auth/logout-others')
}

// ---------------------------------------------------------------- thông báo
export type NotificationSettings = {
  enabled: boolean
  near_cap_pct: number
}

export const getNotifications = () => get<NotificationSettings>('/api/settings/notifications')

/** Lưu cài đặt ntfy: `enabled: false` chỉ tắt (giữ secret file để bật lại
 *  không cần gõ lại URL); `enabled: true` bắt buộc kèm `url` topic ntfy. */
export function updateNotifications(body: { enabled: boolean; url?: string; near_cap_pct?: number }) {
  return put<{ enabled: boolean; near_cap_pct?: number; backup?: string }>('/api/settings/notifications', body)
}
export async function listAlertRules() {
  const data = await get<{ rules: AlertRule[]; history?: unknown[]; ntfy_configured?: boolean }>('/api/monitor/alerts')
  return { rules: data.rules ?? [], ntfyConfigured: data.ntfy_configured ?? false }
}

export function createAlertRule(body: { worker_id: string; metric: AlertMetric; threshold: number }) {
  return post<AlertRule>('/api/monitor/alerts', body)
}

export function deleteAlertRule(ruleId: string) {
  return del(`/api/monitor/alerts/${encodeURIComponent(ruleId)}`)
}

export function checkAlerts() {
  return post<{ fired: unknown[]; active?: number }>('/api/monitor/alerts/check')
}

export const getMonitor = () => get<MonitorData>('/api/monitor')

// ---------------------------------------------------------------- hệ thống
export type RestartReport = { ok?: boolean; queued?: boolean; services?: string[]; error?: string | null }

/** Khởi động lại một hoặc nhiều dịch vụ — POST /api/system/restart (app.py:1578).
 *  Chỉ nhận 'kite-gateway' / 'kite-workflow-worker' (sai tên -> 400); BE trả 409
 *  khi có task đang chạy (state LEASED) mà force=false; lỗi đó được ném ra
 *  nguyên vẹn để UI hiện nút "bất chấp". */
export function restartServices(services: string[], force = false) {
  return post<RestartReport>('/api/system/restart', { services, force })
}

export function restartGateway(force = false) {
  return restartServices(['kite-gateway'], force)
}

/** Kế hoạch cập nhật Kite — GET /api/system/update (app.py:1550): update.plan()
 *  {behind, commits, head, target, dirty, notebook_changed} hoặc {error,
 *  error_code: 'no_upstream'}; deploy compose thì {deploy: 'compose', stack}. */
export type UpdatePlan = {
  deploy?: string
  head?: string
  target?: string
  commits?: string[]
  behind?: number
  dirty?: string[]
  notebook_changed?: boolean
  error?: string
  error_code?: string
  stack?: Record<string, any>
}

export const getUpdatePlan = () => get<UpdatePlan>('/api/system/update')

/** Chạy cập nhật — POST /api/system/update (app.py:1555): {started, queued, log,
 *  note} khi bắt đầu; deploy thường trả {updated, tests} sau khi xong. BE chặn
 *  khi có task đang chạy (KiteToolError -> lỗi hiện toast). */
export function runUpdate() {
  return post<Record<string, any>>('/api/system/update')
}

/** Xem trước dọn ổ đĩa — GET /api/system/cleanup?days=7 (app.py:1567):
 *  {folders, size, biggest[], removed: false}; chưa xóa gì. */
export type CleanupPlan = {
  folders: number
  size: string
  biggest?: string[]
  removed: boolean
  freed?: string | null
  errors?: string[]
}

export function getCleanupPlan(days: number) {
  return get<CleanupPlan>(`/api/system/cleanup${qs({ days })}`)
}

/** Dọn ổ đĩa thật — POST /api/system/cleanup {days} (app.py:1571):
 *  {removed: true, freed, errors}; kết quả và nhật ký giữ lại. */
export function runCleanup(days: number) {
  return post<CleanupPlan>('/api/system/cleanup', { days })
}

export function isConflict(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 409
}

/** Sao lưu cấu hình: GET /api/settings/backup trả toàn bộ config đã redact
 *  (không secret nào) kèm Content-Disposition; tải về dạng file JSON. */
export async function downloadConfigBackup() {
  const payload = await get<Record<string, unknown>>('/api/settings/backup')
  const date = new Date().toISOString().slice(0, 10)
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `kite-config-redacted-${date}.json`
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  const providers = Array.isArray(payload.providers) ? payload.providers.length : 0
  return { workers: providers, rules: 0 }
}

// ---------------------------------------------------------------- giới hạn
export type LimitProvider = {
  id: string
  adapter: string
  label: string | null
  relay: boolean
  kaggle: boolean
  daily_usd: number | null
  monthly_usd: number | null
  kaggle_quota_hours: number | null
}

export const getLimits = () => get<{ providers: LimitProvider[] }>('/api/settings/limits')

/** Lưu trần qua router settings: trần USD chỉ worker relay, quota GPU giờ
 *  (0..168) chỉ worker Kaggle; mỗi entry chỉ gồm các trường muốn đổi.
 *  Gateway áp dụng sau khi khởi động lại. */
export function updateLimits(providers: Array<{ id: string; daily_usd?: number | null; monthly_usd?: number | null; kaggle_quota_hours?: number }>) {
  return put<{ updated: Array<Record<string, unknown>>; backup?: string; note?: string }>('/api/settings/limits', { providers })
}

export function saveWorkerCaps(workerId: string, caps: { daily_cap: number | null; monthly_cap: number | null }) {
  return patch<{ updated: string; fields: string[]; backup?: string; restart_needed?: boolean }>(
    `/api/workers/${encodeURIComponent(workerId)}`,
    caps,
  )
}

// ---------------------------------------------------------------- BE chưa có
// Mỗi mục: endpoint UI cần, vì sao chưa dùng được, contract đề xuất cho lane
// BE. Các hàm stub ném lỗi rõ ràng thay vì gọi endpoint không tồn tại.
// Đã thay bằng route thật của settings_api (xem đầu file): near-cap-pct +
// ntfy topic (GET/PUT /api/settings/notifications), quota Kaggle
// (GET/PUT /api/settings/limits), xuất config đầy đủ (GET /api/settings/backup).
// Chỉ còn tắt 2FA chưa có endpoint — bị chặn bởi app.py (login bắt buộc
// verify TOTP với totp_secret; xóa secret làm đăng nhập lỗi), cần thay đổi
// riêng ở app.py + duyệt riêng.
export const MISSING_BACKEND = [
  {
    id: 'totp-disable',
    need: 'POST /api/auth/totp/disable {password, code} -> {ok: true}',
    why: 'app.py chỉ có totp/begin + totp/confirm (đổi app 2FA), không có đường tắt 2FA. Hiện chỉ tắt được bằng CLI trên máy Kite.',
  },
] as const

export type MissingBackendId = (typeof MISSING_BACKEND)[number]['id']

export function missingBackendError(id: MissingBackendId): Error {
  const item = MISSING_BACKEND.find((m) => m.id === id)
  return new Error(`BE chưa cung cấp: ${item?.need ?? id}`)
}

/** Tắt 2FA — contract, BE chưa có (xem MISSING_BACKEND['totp-disable']). */
export async function disableTotp(_body: { password: string; code: string }): Promise<never> {
  throw missingBackendError('totp-disable')
}
