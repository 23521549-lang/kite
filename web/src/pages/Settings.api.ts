// Trang Cài đặt — gọi API thật của Kite, không sửa web/src/api.ts.
//
// Endpoint THẬT (đã đọc từ poc/kaggle_worker/web/app.py, workers.py,
// monitor.py, monitor_alerts.py ở base b488932, cộng router mới
// poc/kaggle_worker/web/settings_api.py — mount vào app.py ở lane tích hợp):
//   GET  /api/settings            {ntfy, gateway, version, state_dir, confirm_codes_on_web}
//   POST /api/settings/ntfy/test
//   POST /api/auth/password       {current, new, code} — code là mã 2FA 6 số, mật khẩu >= 12 ký tự
//   POST /api/auth/totp/begin    {password, code} -> {secret, uri} — reauth
//     (check_second_factor); chỉ ghi totp_pending, khóa cũ vẫn hiệu lực
//     tới khi confirm. Dùng cả cho setup lần đầu lẫn đổi app khi đang bật.
//   POST /api/auth/totp/confirm  {code} -> {ok, recovery_codes, other_sessions_closed} — 10 mã
//     (security.RECOVERY_COUNT = 10); phiên khác bị đá, UI báo khi > 0
//   POST /api/auth/totp/cancel   -> {ok, cancelled} — xóa totp_pending, khóa
//     vừa hiện không xác nhận được nữa; khóa cũ không bị đụng tới
//   GET  /api/settings/security  {totp_enabled, totp_rotation_pending, recovery_codes_left}
//     — totp_rotation_pending là bool thuần (có lần đổi app đang chờ xác
//     nhận hay không) để trang khôi phục khối chờ sau reload; khóa chờ
//     không bao giờ trả về ở đây (chỉ hiện 1 lần ở begin)
//   POST /api/settings/recovery-codes {password, code} -> {recovery_codes, count, other_sessions_closed} — 10 mã
//     (settings_api.RECOVERY_CODE_COUNT = security.RECOVERY_COUNT). Thống
//     nhất 10 mã cả cấp lần đầu lẫn tạo lại (quyết Thuận 02/12). UI hiển
//     thị đúng số lượng API trả về, KHÔNG hard-code số lượng.
//   GET/PUT /api/settings/notifications {enabled, near_cap_pct, url?}
//     — near_cap_pct 0..100, url là topic ntfy (ghi vào secret file 0600,
//     KHÔNG bao giờ trả về client); tắt giữ lại secret file.
//   GET  /api/settings/backup    config đã redact, tải về dạng file JSON
//   GET/PUT /api/settings/limits {providers: [{id, daily_usd, monthly_usd,
//     kaggle_quota_hours}], system: {daily_usd, monthly_usd,
//     kaggle_quota_hours, warn_pct, corrupt}, progress: {spend_month_usd,
//     monthly_cap_usd, spend_month_pct, kaggle_used_hours,
//     kaggle_quota_hours, kaggle_pct_used, warn_pct, at_warn}} — trần USD chỉ
//     worker relay, quota GPU giờ (0..168) chỉ worker Kaggle; áp dụng sau khi
//     khởi động lại gateway. Khối system là giới hạn toàn hệ (lưu riêng trong
//     settings-limits.json, merge theo trường, null = xóa trần / warn về 80%);
//     gateway CHƯA áp dụng trần toàn hệ — trần theo worker vẫn bắt buộc.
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

import { del, get, invalidateApiCache, patch, post, put, qs, ApiError, type WorkerRow } from '../api'
import { requireArrayField, requireBooleanField, requireNumberField, requireRecordField } from '../responseShapeLogic'
import { translate } from '../i18n'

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
export const getSettings = async (): Promise<SettingsInfo> => {
  const data = await get<SettingsInfo>('/api/settings')
  // Sai định dạng là lỗi tải + thử lại, không phải bảng hệ thống toàn
  // "—" lặng lẽ; payload hỏng rời cache GET để thử lại gọi mạng thật
  // (Pha 3 Việc 4).
  try {
    requireRecordField(data, 'gateway')
  } catch (e) {
    invalidateApiCache('/api/settings')
    throw e
  }
  return data
}

export type SecurityStatus = { totp_enabled: boolean; totp_rotation_pending: boolean; recovery_codes_left: number }

/** Trạng thái 2FA thật — GET /api/settings/security (settings_api.py):
 *  TOTP bật/tắt + có lần đổi app đang chờ xác nhận hay không
 *  (totp_rotation_pending, bool thuần — khóa chờ không bao giờ trả về,
 *  chỉ hiện 1 lần ở begin) + số mã khôi phục còn lại (chỉ số lượng,
 *  mã không liệt kê lại). */
export const getSecurity = async (): Promise<SecurityStatus> => {
  const data = await get<SecurityStatus>('/api/settings/security')
  // Thiếu trường 2FA không được thành "2FA đang tắt" giả.
  try {
    requireBooleanField(data, 'totp_enabled')
    requireNumberField(data, 'recovery_codes_left')
  } catch (e) {
    invalidateApiCache('/api/settings/security')
    throw e
  }
  return data
}

/** Trạng thái gateway thật — GET /api/workers trả {gateway_up, workers}. */
export const getWorkersStatus = () => get<{ gateway_up: boolean; workers: WorkerRow[] }>('/api/workers')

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
  return post<{ ok: boolean; recovery_codes?: string[]; other_sessions_closed?: number }>('/api/auth/totp/confirm', { code })
}

/** Hủy đổi app 2FA đang chờ — POST /api/auth/totp/cancel: xóa khóa chờ ở
 *  BE để khóa vừa hiện không còn xác nhận được; khóa đang dùng không đổi. */
export function totpCancel() {
  return post<{ ok: boolean; cancelled: boolean }>('/api/auth/totp/cancel')
}

/** Tái sinh mã khôi phục — POST /api/settings/recovery-codes. Trả 10 mã
 *  (RECOVERY_CODE_COUNT = security.RECOVERY_COUNT), thống nhất 10 mã với
 *  totp/confirm lần đầu (quyết Thuận 02/12); UI hiển thị đúng
 *  `recovery_codes` trả về, không hard-code số lượng. */
export function regenerateRecoveryCodes(body: { password: string; code: string }) {
  return post<{ ok: boolean; recovery_codes: string[]; count: number; other_sessions_closed?: number }>('/api/settings/recovery-codes', body)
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

export const getNotifications = async (): Promise<NotificationSettings> => {
  const data = await get<NotificationSettings>('/api/settings/notifications')
  try {
    requireBooleanField(data, 'enabled')
  } catch (e) {
    invalidateApiCache('/api/settings/notifications')
    throw e
  }
  return data
}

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

/** BE cache kết quả 600s (kể cả lỗi no_upstream); refresh=true ép kiểm tra
 *  mới (?refresh=1) — dùng cho nút Kiểm tra bấm tay, lần mở trang dùng cache. */
export const getUpdatePlan = (refresh = false) =>
  get<UpdatePlan>(refresh ? '/api/system/update?refresh=1' : '/api/system/update')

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

export type SystemLimits = {
  daily_usd: number | null
  monthly_usd: number | null
  kaggle_quota_hours: number | null
  warn_pct: number
  corrupt?: boolean
}

export type SystemProgress = {
  spend_month_usd: number | null
  monthly_cap_usd: number | null
  spend_month_pct: number | null
  kaggle_used_hours: number | null
  kaggle_quota_hours: number | null
  kaggle_pct_used: number | null
  warn_pct: number
  at_warn: boolean
}

export const getLimits = async (): Promise<{ providers: LimitProvider[]; system: SystemLimits; progress: SystemProgress }> => {
  const data = await get<{ providers: LimitProvider[]; system: SystemLimits; progress: SystemProgress }>('/api/settings/limits')
  try {
    requireArrayField(data, 'providers')
  } catch (e) {
    invalidateApiCache('/api/settings/limits')
    throw e
  }
  return data
}

/** Lưu trần qua router settings: trần USD chỉ worker relay, quota GPU giờ
 *  (0..168) chỉ worker Kaggle; mỗi entry chỉ gồm các trường muốn đổi.
 *  Gateway áp dụng sau khi khởi động lại. */
export function updateLimits(providers: Array<{ id: string; daily_usd?: number | null; monthly_usd?: number | null; kaggle_quota_hours?: number }>) {
  return put<{ updated: Array<Record<string, unknown>>; backup?: string; note?: string }>('/api/settings/limits', { providers })
}

/** Lưu giới hạn toàn hệ — PUT /api/settings/limits {system: {...}} (merge:
 *  chỉ trường có mặt mới đổi; null xóa trần, null warn_pct về mặc định 80%).
 *  Lưu trong settings-limits.json; gateway CHƯA áp dụng trần toàn hệ (trần
 *  theo worker vẫn là trần đang bắt buộc) — xem ghi chú trong settings_api.py. */
export function updateSystemLimits(system: {
  daily_usd?: number | null
  monthly_usd?: number | null
  kaggle_quota_hours?: number | null
  warn_pct?: number | null
}) {
  return put<{ updated: Array<Record<string, unknown>>; backup?: string | null; note?: string; system: SystemLimits }>(
    '/api/settings/limits',
    { system },
  )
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
    why: 'app.py only has totp/begin + totp/confirm + totp/cancel (rotate 2FA app); no disable-2FA route yet.',
  },
] as const

export type MissingBackendId = (typeof MISSING_BACKEND)[number]['id']

export function missingBackendError(id: MissingBackendId): Error {
  const item = MISSING_BACKEND.find((m) => m.id === id)
  return new Error(translate('settings.backend-missing', { need: item?.need ?? id }))
}

/** Tắt 2FA — contract, BE chưa có (xem MISSING_BACKEND['totp-disable']). */
export async function disableTotp(_body: { password: string; code: string }): Promise<never> {
  throw missingBackendError('totp-disable')
}
