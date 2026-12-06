// Logic thuần của trang Connect (lane U9, Pha 4 vòng 3): máy trạng thái
// quét hiển thị, cổng Bật phía client, tìm kiếm/đếm từng tab và quyết định
// quét-lại-tự-động sau khi sửa. Tách khỏi Connect.tsx để test đơn vị chạy
// bằng node --test (không import runtime nào — cùng mẫu chatReady.ts).
// BE vẫn là nguồn sự thật của cổng Bật (engine.can_enable); các hàm ở đây
// chỉ quyết định giao diện hiện/khóa gì cho khớp cổng đó.

export type ScanVerdictLike = 'pass' | 'fail' | 'wait'

export type ConnectItemLike = {
  id: string
  name: string
  enabled: boolean
  status?: string
  lock_mismatch?: boolean
  last_scan?: { verdict: ScanVerdictLike } | null
}

/** Trạng thái bật hiệu lực để hiện công tắc/chấm: BE dẫn xuất `status`
 * từ cờ bật + lần quét + mã đã đổi, nên một mục cờ còn bật mà mã nguồn
 * vừa đổi ngoài API (status `pending_scan`) KHÔNG hiện đang bật — nó
 * không chạy trong chat nữa. Thiếu `status` (dữ liệu cũ) thì theo cờ. */
export function effectiveOn(item: ConnectItemLike): boolean {
  return item.status ? item.status === 'enabled' : item.enabled
}

/** Gợi ý quét lại trên thẻ: BE nói Chờ quét trong khi lần quét gần nhất
 * vẫn An toàn ⇒ mã đã đổi sau lần quét đó (fingerprint/code-hash) —
 * lần quét cũ không còn bao mã hiện tại. */
export function showRescanHint(item: ConnectItemLike): boolean {
  return item.status === 'pending_scan' && item.last_scan?.verdict === 'pass'
}

// --------------------------------------------------------------- cổng Bật FE

export type EnableBlockReason = 'connect.enable.blocked-lock' | 'connect.enable.blocked-scan'

/** Cổng Bật phía client: chỉ mở khi lần quét gần nhất An toàn (`pass`) và
 * lock không lệch. Mã đã đổi sau quét thì BE đã vô hiệu lần quét
 * (`last_scan=null`) nên cổng này đóng theo; BE kiểm lại đầy đủ
 * (fingerprint + code-hash + lock sống) ở POST /enable. */
export function canEnableConnect(item: ConnectItemLike): { ok: boolean; reason?: EnableBlockReason } {
  if (item.lock_mismatch) return { ok: false, reason: 'connect.enable.blocked-lock' }
  if (item.last_scan?.verdict !== 'pass') return { ok: false, reason: 'connect.enable.blocked-scan' }
  return { ok: true }
}

/** Công tắc Bật/Tắt bị khóa khi nào: đang gọi bật/tắt, đang quét mục này
 * (kết quả quét sắp tới mới quyết định được bật hay không — bật chen vào
 * giữa lúc quét là chuyển trạng thái bất hợp lệ), hoặc mục đang tắt mà
 * cổng Bật đóng. Mục đang bật thì không bao giờ khóa vì cổng: chủ luôn
 * tắt tay được. */
export function enableSwitchDisabled(state: {
  enabled: boolean
  gateOk: boolean
  enableBusy: boolean
  scanBusy: boolean
}): boolean {
  if (state.enableBusy || state.scanBusy) return true
  return !state.enabled && !state.gateOk
}

// ------------------------------------------------------- nhãn quét trên thẻ

export type ScanLabelState = 'scanning' | 'unscanned' | 'safe' | 'warning' | 'waiting'

/** Máy trạng thái nhãn quét: Đang quét… thắng mọi kết quả cũ trong lúc
 * quét chạy; chưa có báo cáo → Chưa quét; `pass` → An toàn; `fail` →
 * Cảnh báo; `wait` → Chờ duyệt. */
export function scanLabelState(item: ConnectItemLike, scanning: boolean): ScanLabelState {
  if (scanning) return 'scanning'
  const scan = item.last_scan
  if (!scan) return 'unscanned'
  if (scan.verdict === 'pass') return 'safe'
  if (scan.verdict === 'fail') return 'warning'
  return 'waiting'
}

// ------------------------------------------------------------ tìm kiếm + đếm

/** Gấp chữ để tìm kiếm tiếng Việt: bỏ dấu (kể cả đ→d, vốn không tách
 * được bằng NFD), hạ hoa thường. "cong cu" khớp "Công cụ", "QUET" khớp
 * "quét", "dang" khớp "Đang". */
export function foldSearchText(text: string): string {
  return text
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/đ/g, 'd')
    .replace(/Đ/g, 'D')
    .toLowerCase()
}

export function connectSearchMatch(query: string, haystack: string): boolean {
  const q = foldSearchText(query.trim())
  if (!q) return true
  return foldSearchText(haystack).includes(q)
}

export type McpSearchLike = {
  name: string
  id: string
  kind: string
  command?: string | null
  url?: string | null
  package_name?: string | null
  version?: string | null
  path?: string | null
}

export type SkillSearchLike = {
  name: string
  id: string
  path?: string | null
}

export type PlatformSearchLike = {
  name: string
  id: string
  kind?: string | null
  apiUrl?: string | null
}

export function mcpHaystack(item: McpSearchLike): string {
  return `${item.name} ${item.id} ${item.kind} ${item.command ?? ''} ${item.url ?? ''} ${item.package_name ?? ''} ${item.version ?? ''} ${item.path ?? ''}`
}

export function skillHaystack(item: SkillSearchLike): string {
  return `${item.name} ${item.id} ${item.path ?? ''}`
}

export function platformHaystack(item: PlatformSearchLike): string {
  return `${item.name} ${item.id} ${item.kind ?? ''} ${item.apiUrl ?? ''}`
}

export function filterBySearch<T>(items: readonly T[], query: string, haystack: (item: T) => string): T[] {
  return items.filter((item) => connectSearchMatch(query, haystack(item)))
}

/** Đếm "X mục · Y đang bật" trên CÙNG một tập đang hiển thị (sau lọc):
 * Y không bao giờ vượt X, và bật/tắt/xóa một mục trong tập là số đổi
 * theo ngay lần đếm kế tiếp. */
export function tabCounts<T extends { enabled: boolean }>(visible: readonly T[]): { total: number; on: number } {
  return { total: visible.length, on: visible.filter((item) => item.enabled).length }
}

// ------------------------------------------------- quét lại tự động sau sửa

/** Sau PUT sửa: quét lại tự động khi BE đã vô hiệu lần quét cũ (mục từng
 * có báo cáo, nay `last_scan=null` — gồm cả trường hợp mã nguồn stale do
 * sửa ngoài API mà form không đổi trường mã nào) hoặc khi chính lần sửa
 * này đổi mã chạy mà mục chưa có báo cáo nào. Đổi tên hiển thị riêng
 * không kích hoạt quét lại; mục chưa từng quét mà chỉ đổi tên cũng
 * không (nó vẫn Chưa quét như trước khi sửa). */
export function shouldAutoRescan(
  before: { last_scan?: unknown },
  saved: { last_scan?: unknown },
  codeChanged: boolean,
): boolean {
  if (saved.last_scan) return false
  return Boolean(before.last_scan) || codeChanged
}
