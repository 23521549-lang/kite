// Chuẩn hóa trạng thái dịch vụ Giám sát — module thuần (không import runtime
// nào) để test node khóa được (mẫu chatReady.ts, U5 Pha 4 vòng 3). Monitor.api.ts
// dùng lại các hàm này; hành vi trích nguyên từ bản cũ trong Monitor.api.ts.

// Trạng thái node: mã màu đúng demo (demo-catalog.md §0.1/§9 — đo từ pixel
// hàng legend ảnh demo, xem lanes/giam-sat-diff.md §3.3):
// Khỏe #3fb97c, Chậm #e0a63e, Lỗi #e05252. 'Tắt': catalog không cho mã
// (lấy mẫu pixel không tách được); dùng --faint #6d6d7c của demo thay cho
// xám Mantine #868e96 cũ.
// 'unknown' vẽ màu xám như Tắt nhưng khung chi tiết ghi rõ "chưa rõ" + lý do
// (BE chưa có nguồn trạng thái cho dịch vụ đó) — không gán bừa Khỏe hay Lỗi.
export type ServiceStatus = 'healthy' | 'slow' | 'error' | 'off' | 'unknown'

export const STATUS_COLOR: Record<ServiceStatus, string> = {
  healthy: '#3fb97c',
  slow: '#e0a63e',
  error: '#e05252',
  off: '#6d6d7c',
  unknown: '#6d6d7c',
}

export type RawService = {
  id: string
  status: string
  latency_ms: number | null
  uptime_ms?: number | null
  uptime_seconds?: number | null
  uptime_note?: string | null
  last_error: { at?: string; message?: string } | string | null
  detail?: string | null
}

export type NormalizedService = {
  id: string
  status: ServiceStatus
  latency_ms: number | null
  uptime_seconds: number | null
  last_error: string | null
  detail: string | null
}

export const normalizeId = (id: string) => (id === 'kaggle_browser' ? 'kaggle-browser' : id)

/** Trần chi phí toàn hệ mà hàng "Toàn hệ thống" của bảng chi phí tiêu thụ:
 *  trần ngày/tháng + % cảnh báo (khối system) và % chi tháng đã dùng (khối
 *  progress). Nguồn: trường `limits` gộp trong payload /api/monitor-page
 *  (BE trả đúng hai khối system + progress của endpoint limits trang Cài
 *  đặt — trang Giám sát không fetch endpoint đó riêng nữa). */
export type FoldedSystemLimits = {
  daily_usd: number | null
  monthly_usd: number | null
  warn_pct: number
  spend_month_pct: number | null
}

/** Chuẩn hóa trường `limits` của payload monitor-page về đúng 4 số bảng
 *  chi phí dùng. Payload hỏng không được sập render (cùng luật
 *  normalizeServices): limits null/không phải object/thiếu system/warn_pct
 *  không phải số hữu hạn → undefined (Monitor.api.ts suy ngưỡng như khi
 *  fetch limits lỗi trước đây: "—"/chưa đặt ngưỡng); trần/% sai kiểu hoặc
 *  không hữu hạn → null (không hiện số hỏng). Thiếu progress → % chi
 *  tháng null, trần vẫn hiện. */
export function normalizeLimits(raw: unknown): FoldedSystemLimits | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const system = (raw as { system?: unknown }).system
  if (!system || typeof system !== 'object') return undefined
  const s = system as Record<string, unknown>
  const finite = (value: unknown): number | null =>
    typeof value === 'number' && Number.isFinite(value) ? value : null
  const warn = finite(s.warn_pct)
  if (warn === null) return undefined
  const progress = (raw as { progress?: unknown }).progress
  const spendMonthPct =
    progress && typeof progress === 'object'
      ? finite((progress as Record<string, unknown>).spend_month_pct)
      : null
  return {
    daily_usd: finite(s.daily_usd),
    monthly_usd: finite(s.monthly_usd),
    warn_pct: warn,
    spend_month_pct: spendMonthPct,
  }
}

/** Một mã trạng thái của BE → trạng thái FE. Hai từ vựng cùng đi qua đây:
 *  thô (/api/monitor-page: ok/down/not_configured/unknown) và đã chuẩn hóa
 *  (/api/monitor/services: healthy/error/off/unknown — pass-through để hàm
 *  idempotent). 'slow' chỉ do deriveServices suy ra phía FE. Mã lạ →
 *  'unknown' ("Chưa rõ"), không gán bừa Khỏe/Lỗi. */
export function statusOf(s: string): ServiceStatus {
  if (s === 'ok') return 'healthy'
  if (s === 'down') return 'error'
  // not_configured là trạng thái ĐÃ BIẾT nguyên nhân (chưa cấu hình worker/
  // ntfy, trình duyệt chưa được dùng) → 'off' ("Tắt"), không phải 'unknown'
  // ("Chưa rõ") — badge Chưa rõ cạnh Chi tiết nêu đúng nguyên nhân là nói
  // sai mức chắc chắn của hệ thống (V6-7; BE normalize_service_status cùng
  // ánh xạ này).
  if (s === 'not_configured') return 'off'
  if (s === 'healthy' || s === 'slow' || s === 'error' || s === 'off' || s === 'unknown') return s
  return 'unknown'
}

/** Chuẩn hóa danh sách dịch vụ của BE — IDEMPOTENT (pass-through giá trị đã
 *  chuẩn hóa). Hai endpoint trả HAI dạng khác nhau:
 *  - /api/monitor-page (dạng thô): status ok/down/unknown/not_configured, id
 *    'kaggle_browser', last_error là object {at, message}, uptime_ms (số thật
 *    ở Postgres, null ở dịch vụ chưa có nguồn).
 *  - /api/monitor/services (ĐÃ chuẩn hóa, xem monitor_api.normalize_service):
 *    status healthy/error/unknown, id 'kaggle-browser', last_error là chuỗi,
 *    uptime_seconds (= uptime_ms / 1000).
 *  Cả hai dạng đều phải ra cùng ServicesData. Trước đây hàm này chỉ nhận dạng
 *  thô (statusOf chỉ map 'ok'/'down', last_error chỉ đọc .message) nên nhánh
 *  fallback /api/monitor/services map mọi status đã chuẩn hóa thành 'unknown'
 *  và làm mất last_error chuỗi — cả bản đồ xám hết dù BE báo khỏe.
 *  Trước đây chỉ nhánh /api/monitor-page chuẩn hóa, nhánh
 *  /api/monitor/services trả thẳng payload thô về deriveServices — status 'ok'
 *  không có trong STATUS_COLOR (màu node vỡ) và last_error object render thành
 *  "[object Object]" trong khung chi tiết. */
export function normalizeServices(services: RawService[]): { services: NormalizedService[] } {
  // Payload hỏng không được sập render (U5 Pha 4): mục không phải object
  // hoặc không có id chuỗi dùng được bị bỏ qua (không node nào khớp id đó);
  // số không hữu hạn thành null; last_error chỉ nhận chuỗi thật — một
  // message object lọt xuống render là "[object Object]"/sập React.
  const finite = (value: unknown): number | null =>
    typeof value === 'number' && Number.isFinite(value) ? value : null
  const usable = (services as unknown[]).filter(
    (s): s is RawService =>
      typeof s === 'object' && s !== null && typeof (s as RawService).id === 'string' && (s as RawService).id !== '',
  )
  return {
    services: usable.map((s) => {
      const rawMessage =
        typeof s.last_error === 'string'
          ? s.last_error
          : s.last_error && typeof s.last_error === 'object' && typeof s.last_error.message === 'string'
            ? s.last_error.message
            : null
      return {
      id: normalizeId(s.id),
      status: typeof s.status === 'string' ? statusOf(s.status) : 'unknown',
      latency_ms: finite(s.latency_ms),
      uptime_seconds: finite(s.uptime_seconds) ?? (finite(s.uptime_ms) !== null ? (s.uptime_ms as number) / 1000 : null),
      last_error: rawMessage && rawMessage.trim() ? rawMessage : null,
      // Chi tiết node = nguyên nhân/trạng thái probe đo được (`detail` của
      // BE: "không chạy được docker version", "thiếu Chromium…", "chưa cấu
      // hình ntfy…"). `uptime_note` chỉ giải thích vì sao thiếu số thời gian
      // chạy ("chưa có dữ liệu thật: …") — nó không phải chi tiết node, nên
      // không dùng làm dự phòng ở đây: BE giữ nó ở trường riêng và tự suy
      // nguyên nhân từ last_error/trạng thái khi probe không ghi detail
      // (monitor_api.normalize_service, V6-9b). Trước đây FE né bằng
      // uptime_note khi detail rỗng, làm node Lỗi hiện câu uptime chung
      // chung ở cả Chi tiết lẫn Lỗi gần nhất (V6-4 gỡ ưu tiên uptime_note,
      // V6-9b gỡ nốt dự phòng này).
      detail: typeof s.detail === 'string' && s.detail.trim() ? s.detail : null,
      }
    }),
  }
}
