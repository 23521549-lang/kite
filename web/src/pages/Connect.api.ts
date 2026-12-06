// Connect page API (trang Connect, UI rebuild).
//
// Endpoint thật Gói 5 (đã có trong BE `poc/kaggle_worker/web/connect.py`,
// mount ở app.py):
//   GET  /api/connect/inventory
//   POST /api/connect/mcp | /api/connect/skills            (tạo, mặc định tắt)
//   POST /api/connect/{mcp|skills}/{id}/scan               (quét, trả ScanReport)
//   GET  /api/connect/{mcp|skills}/{id}/scan               (báo cáo quét gần nhất)
//   POST /api/connect/{mcp|skills}/{id}/test               (MCP: liệt kê tools)
//   POST /api/connect/{mcp|skills}/{id}/enable|disable
//   DELETE /api/connect/{mcp|skills}/{id}
//   GET  /api/connect/platforms                            (chỉ đọc, 4 mục cố định)
//
// Endpoint mở rộng (`poc/kaggle_worker/web/connect_api.py`, đã mount vào
// app.py ở wave tích hợp, trước route catch-all):
//   PUT  /api/connect/mcp/{id}          {name?, kind?, config?, auth_secret?}
//        (config GỘP với config cũ; đổi mã chạy thì BE tự vô hiệu lần quét
//        cũ: last_scan=None, enabled=False; `kind` đổi loại tại chỗ theo
//        cùng cơ chế đặt lại quét đó)
//   PUT  /api/connect/skills/{id}       {name?, path?, scanner?} (như trên)
//   GET  /api/connect/mcp/{id} | /skills/{id}
//   POST /api/connect/skills/upload     multipart, chỉ field `file` (.md/.zip);
//        BE tự trích tên/mô tả/phiên bản từ nội dung, lưu file, QUÉT NGAY rồi
//        trả {tool, scan}
//   POST /api/connect/platforms         {name, api_url, api_key?} (https bắt buộc;
//        api_key tùy chọn: BE niêm phong vào file riêng 0600, không bao giờ
//        trả về; không có key thì platform ở trạng thái not_configured)
//   GET  /api/connect/platforms/custom   (danh sách platform tự thêm)
//   GET / PUT / DELETE /api/connect/platforms/{id}
//        (PUT/DELETE chỉ cho platform tự thêm; catalogue 400; PUT không nhận
//        api_key — muốn đổi key thì xóa rồi tạo lại)
//   POST /api/connect/platforms/{id}/enable|disable   (cả catalogue lẫn tự thêm;
//        platform là địa chỉ API, không phải mã chạy, nên không qua cổng quét)
//   POST /api/connect/platforms/{id}/test   (không body; GET tới địa chỉ API,
//        mọi mã HTTP đều tính là tới được; KHÔNG gửi secret theo request)
//   Inventory Gói 5 nay gộp cả platform tự thêm (BE nối store vào inventory)
//   nên `getConnectPlatformsView` phải phân biệt catalogue/tự thêm theo id và
//   gộp dữ liệu custom theo id thay vì đẩy trùng mục.
//
// Router mở rộng đã mount vào app.py (wave tích hợp), nhưng mọi hàm
// PUT/upload/platform-mới vẫn giữ fallback khi BE trả 404/405 (phòng khi
// router chưa có ở bản triển khai cũ): sửa MCP/skill thì tạo mới -> quét
// mới -> xóa cũ (tạo mới thất bại thì mục cũ còn nguyên); platform thì báo
// rõ BE chưa có endpoint thay vì im lặng thất bại.
import {
  ApiError,
  createConnectMcp,
  createConnectSkill,
  defaultMcpServerCommand,
  del,
  deleteConnectMcp,
  deleteConnectSkill,
  disableConnectMcp,
  disableConnectSkill,
  enableConnectMcp,
  enableConnectSkill,
  get,
  getConnectInventory,
  getConnectMcpScan,
  getConnectPlatforms,
  getConnectSkillScan,
  invalidateApiCache,
  mcpCreatePayload,
  post,
  put,
  scanConnectMcp,
  scanConnectSkill,
  testConnectMcp,
  type ConnectInventory,
  type ConnectMcpItem,
  type ConnectPlatformItem,
  type ConnectSkillItem,
  type ConnectStatus,
  type McpCreateBody,
  type McpTestResult,
  type ScanReport,
  type SkillCreateBody,
} from '../api'

export {
  createConnectMcp,
  createConnectSkill,
  deleteConnectMcp,
  deleteConnectSkill,
  disableConnectMcp,
  disableConnectSkill,
  enableConnectMcp,
  enableConnectSkill,
  getConnectInventory,
  getConnectMcpScan,
  getConnectPlatforms,
  getConnectSkillScan,
  scanConnectMcp,
  scanConnectSkill,
  testConnectMcp,
}
export type {
  ConnectInventory,
  ConnectMcpItem,
  ConnectPlatformItem,
  ConnectSkillItem,
  ConnectStatus,
  McpCreateBody,
  McpTestResult,
  ScanReport,
  SkillCreateBody,
}

/** `true` khi lỗi là "endpoint chưa tồn tại" (404/405) - tức BE chưa bổ sung
 * contract, không phải dữ liệu người dùng sai. */
export function isMissingEndpointError(e: unknown): boolean {
  return e instanceof ApiError && (e.status === 404 || e.status === 405)
}

// ------------------------------------------------------------------ scan steps
// Quét ở BE là MỘT lần gọi POST /scan trả về báo cáo đầy đủ; BE không có
// endpoint tiến độ từng bước. 3 bước dưới đây là tiến độ hiển thị phía client
// trong lúc chờ POST /scan trả về - không phải 3 lần quét riêng.
export type ScanStepId = 'read' | 'vuln' | 'lock'
// Nhãn bước nằm ở từ điển i18n (connect.scan.step.*) — file này chỉ giữ id.
export const SCAN_STEPS: { id: ScanStepId }[] = [{ id: 'read' }, { id: 'vuln' }, { id: 'lock' }]

// ------------------------------------------------------------------ skill file
export type SkillFileMeta = { name: string; description: string; version: string }

/** Tự điền tên + mô tả + phiên bản từ nội dung file skill (.md):
 * frontmatter `name/description/version` ưu tiên trước, rồi tới tiêu đề `# ...`
 * đầu file, rồi đoạn văn đầu tiên làm mô tả. Người dùng sửa tay lại được. */
export function parseSkillFile(text: string, filename: string): SkillFileMeta {
  const fallbackName = filename.replace(/\.(md|markdown)$/i, '').replace(/[-_]+/g, ' ').trim() || 'skill-moi'
  let name = ''
  let description = ''
  let version = ''
  let body = text
  const fm = text.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/)
  if (fm) {
    body = text.slice(fm[0].length)
    for (const line of fm[1].split(/\r?\n/)) {
      const m = line.match(/^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.+)$/)
      if (!m) continue
      const value = m[2].trim().replace(/^["']|["']$/g, '')
      if (m[1].toLowerCase() === 'name') name = value
      if (m[1].toLowerCase() === 'description') description = value
      if (m[1].toLowerCase() === 'version') version = value
    }
  }
  if (!name) {
    const h1 = body.match(/^#\s+(.+)$/m)
    if (h1) name = h1[1].trim()
  }
  if (!description) {
    const para = body
      .split(/\r?\n\r?\n/)
      .map((p) => p.replace(/^#+\s+.*$/m, '').trim())
      .find((p) => p && !p.startsWith('#') && !p.startsWith('---'))
    if (para) description = para.replace(/\s+/g, ' ').slice(0, 300)
  }
  return { name: name || fallbackName, description, version }
}

/** Dòng `KEY=VALUE` (mỗi dòng một biến) thành object biến môi trường. */
export function parseEnvVars(text: string): Record<string, string> {
  const env: Record<string, string> = {}
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eq = trimmed.indexOf('=')
    if (eq > 0) env[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim()
  }
  return env
}

export function formatEnvVars(env: Record<string, string> | undefined): string {
  if (!env) return ''
  return Object.entries(env)
    .map(([k, v]) => `${k}=${v}`)
    .join('\n')
}

/** F1: tên key env thành các dòng `KEY=` (giá trị để trống) cho modal Sửa —
 * giá trị env là secret niêm phong, BE không bao giờ trả về nên FE không
 * điền sẵn giá trị được; ô trống = giữ nguyên (xem `updateConnectMcp`). */
export function formatEnvKeys(keys: readonly string[] | undefined | null): string {
  if (!keys) return ''
  return keys.map((k) => `${k}=`).join('\n')
}

// ------------------------------------------------------- MCP create with env
// BE lưu nguyên `config` gửi lên (chỉ kiểm tra `config.command` là danh sách
// lệnh); `config.env` được lưu theo cùng config đó nhưng runtime stdio hiện
// tại chưa export env này khi chạy MCP - cần BE hỗ trợ mới có tác dụng thật.
export type McpCreateFullBody = McpCreateBody & { env?: Record<string, string> }

export function createConnectMcpFull(body: McpCreateFullBody): Promise<ConnectMcpItem> {
  const payload = mcpCreatePayload(body)
  if (body.env && Object.keys(body.env).length > 0) payload.config.env = body.env
  return post<ConnectMcpItem>('/api/connect/mcp', payload)
}

// ------------------------------------------------------------- skill upload
// BE lane (`connect_api.py`): POST /api/connect/skills/upload, multipart chỉ
// field `file` (.md/.zip). BE tự trích tên/mô tả/phiên bản từ nội dung, lưu
// file, QUÉT NGAY rồi trả {tool, scan} - không quét lại ở FE nữa.
// CSRF lấy lại từ /api/auth/me (token này `store.ts` cũng lấy từ đó).
export type SkillUploadResult = { tool: ConnectSkillItem; scan: ScanReport }

export async function uploadConnectSkill(file: File): Promise<SkillUploadResult> {
  const me = await get<{ csrf: string }>('/api/auth/me')
  const form = new FormData()
  form.append('file', file)
  const res = await fetch('/api/connect/skills/upload', {
    method: 'POST',
    headers: { 'X-CSRF-Token': me.csrf },
    body: form,
    credentials: 'same-origin',
  })
  const type = res.headers.get('content-type') ?? ''
  const data: unknown =
    res.status === 204 ? null : type.includes('json') ? await res.json().catch(() => null) : await res.text()
  if (!res.ok) {
    const msg =
      data && typeof data === 'object'
        ? String((data as Record<string, unknown>).detail ?? (data as Record<string, unknown>).message ?? `HTTP ${res.status}`)
        : `HTTP ${res.status}`
    throw new ApiError(res.status, msg, data)
  }
  // Tải lên đi qua fetch thô (ngoài api()) nên tự vô hiệu cache Connect để
  // lần reload() ngay sau đó thấy skill mới.
  invalidateApiCache('/api/connect/')
  return data as SkillUploadResult
}

// ------------------------------------------------------------------- update
// BE lane: PUT /api/connect/mcp/{id} {name?, config?, auth_secret?} và
// PUT /api/connect/skills/{id} {name?, path?, scanner?}. Config MCP được GỘP
// với config cũ nên FE gửi đủ config (kể cả env; path mã nguồn gửi tường
// minh kể cả "" để gỡ — xem mcpUpdateConfig). Đổi mã chạy thì BE tự vô
// hiệu lần quét cũ (last_scan=None, enabled=False) nên FE quyết định quét
// lại từ last_scan trả về.
// F1 — env là secret niêm phong như auth header: BE chỉ trả tên key
// (`env_keys`), không bao giờ trả giá trị; modal Sửa vì thế chỉ hiện `KEY=`
// với ô giá trị trống. PUT gộp `config.env` lên env cũ: dòng có giá trị mới
// thì thay, dòng để trống hoặc key không có trong dict thì GIỮ NGUYÊN giá
// trị cũ (xóa dòng không gỡ biến). Muốn gỡ hẳn một biến thì xóa MCP rồi
// tạo lại. Sửa env riêng không vô hiệu lần quét cũ.
// Fallback khi BE trả 404/405 (router mở rộng chưa có ở bản triển khai cũ):
// tạo mới -> quét mới -> xóa cũ.
export type McpUpdateBody = McpCreateFullBody & {
  /** Kind gửi tường minh trong PUT để đổi loại tại chỗ (BE đặt lại quét
   * + tắt mục khi kind đổi). Mục `local` cũ giữ nguyên 'local' — gửi
   * 'source' thay nó cũng tính là đổi kind và bắt quét lại oan. Vắng mặt
   * = không gửi kind, BE giữ kind cũ. */
  put_kind?: 'local' | 'source' | 'package' | 'remote'
}
export type SkillUpdateBody = SkillCreateBody

// ------------------------------------------------- nhận diện lệnh npx/uvx
// MCP chạy bằng `npx`/`uvx` là gói tải từ registry, không phải mã nguồn
// trên đĩa: khai dạng Local thì quét luôn fail `source-missing` vì không
// có thư mục mã nguồn. Form dùng các hàm dưới để gợi ý chuyển sang loại
// Package và điền sẵn gói/phiên bản/tham số tách được từ lệnh. Luật tên
// gói + phiên bản ghim tuyệt đối khớp `validate_package_spec` phía BE;
// lệnh không ghim version thì version để trống — chủ tự điền, gợi ý
// không tự bịa version.
export type ParsedPackageCommand = {
  ecosystem: 'npm' | 'pypi'
  runner: 'npx' | 'uvx'
  packageName: string
  /** Phiên bản ghim tuyệt đối tách được từ lệnh; '' khi lệnh không ghim. */
  version: string
  /** Tham số còn lại sau tên gói (vd thư mục cho phép). */
  args: string[]
}

const EXACT_VERSION_RE = /^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/
const NPM_NAME_RE = /^(?:@[a-z0-9-~][a-z0-9-._~]*\/)?[a-z0-9-~][a-z0-9-._~]*$/
const PYPI_NAME_RE = /^([A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])$/

export function isExactPackageVersion(version: string): boolean {
  return EXACT_VERSION_RE.test(version)
}

export function isValidPackageName(ecosystem: 'npm' | 'pypi', name: string): boolean {
  return ecosystem === 'npm' ? NPM_NAME_RE.test(name) : PYPI_NAME_RE.test(name)
}

function parseNpmSpec(spec: string): { name: string; version: string } {
  const at = spec.startsWith('@') ? spec.indexOf('@', 1) : spec.indexOf('@')
  if (at <= 0) return { name: spec, version: '' }
  const version = spec.slice(at + 1)
  return { name: spec.slice(0, at), version: isExactPackageVersion(version) ? version : '' }
}

function parsePypiSpec(spec: string): { name: string; version: string } {
  const eq = spec.indexOf('==')
  const namePart = (eq >= 0 ? spec.slice(0, eq) : spec.split(/[<>=!~]/)[0] ?? '').split('[')[0] ?? ''
  const version = eq >= 0 ? spec.slice(eq + 2).trim() : ''
  return { name: namePart, version: isExactPackageVersion(version) ? version : '' }
}

/** Tách một lệnh chạy thành gói npm/PyPI khi lệnh bắt đầu bằng npx/uvx.
 * `tokens` là toàn bộ token của lệnh (lệnh chạy + tham số đã tách dòng ở
 * form gộp lại). Trả null khi không phải lệnh gói hoặc tên gói không hợp
 * lệ — form khi đó không hiện gợi ý. */
export function parsePackageCommand(tokens: string[]): ParsedPackageCommand | null {
  const parts = tokens.map((t) => t.trim()).filter(Boolean)
  if (parts.length < 2) return null
  const runner = (parts[0]?.split(/[\\/]/).pop() ?? '').replace(/\.cmd$/i, '').toLowerCase()
  if (runner !== 'npx' && runner !== 'uvx') return null
  const rest = parts.slice(1)
  let spec: string | null = null
  // Spec đến qua cờ gói (--from/-p/--package): token không-cờ ngay sau
  // spec là lệnh entry chạy từ gói, không phải tham số của server.
  let specViaFlag = false
  const tail: string[] = []
  for (let i = 0; i < rest.length; i += 1) {
    const tok = rest[i] as string
    if (spec !== null) {
      tail.push(tok)
      continue
    }
    if (runner === 'npx') {
      if (tok === '-c' || tok === '--call') return null
      if (tok === '-p' || tok === '--package') {
        spec = rest[i + 1] ?? null
        if (spec === null) return null
        specViaFlag = true
        i += 1
        continue
      }
      if (tok.startsWith('--package=')) {
        spec = tok.slice('--package='.length)
        specViaFlag = true
        continue
      }
    } else {
      if (tok === '--from') {
        spec = rest[i + 1] ?? null
        if (spec === null) return null
        specViaFlag = true
        i += 1
        continue
      }
      if (tok.startsWith('--from=')) {
        spec = tok.slice('--from='.length)
        specViaFlag = true
        continue
      }
      // Cờ uvx có giá trị đi kèm: bỏ qua cả giá trị để không đọc nhầm
      // thành tên gói.
      if (['--with', '--python', '-p', '--index', '--index-url', '--extra-index-url', '--find-links', '--constraint', '--requirements'].includes(tok)) {
        i += 1
        continue
      }
    }
    if (tok.startsWith('-')) continue
    spec = tok
  }
  if (!spec) return null
  const ecosystem = runner === 'npx' ? 'npm' : 'pypi'
  // Extras PyPI (pkg[extra]==ver) không mang sang được form Package —
  // gợi ý sẽ lặng lẽ rơi extras nên không gợi ý (chủ điền tay).
  if (ecosystem === 'pypi' && spec.includes('[')) return null
  const { name, version } = ecosystem === 'npm' ? parseNpmSpec(spec) : parsePypiSpec(spec)
  if (!isValidPackageName(ecosystem, name)) return null
  let args = tail
  if (specViaFlag && tail.length > 0 && !(tail[0] as string).startsWith('-')) {
    // Tách token entry khỏi args: lệnh mặc định của form Package
    // (uvx <gói>==<ver> / npx -y <gói>@<ver>) đã chạy entry mặc định của
    // gói, nên entry trùng entry mặc định thì bỏ khỏi args. Entry khác
    // entry mặc định thì form không biểu diễn được — không gợi ý sai,
    // chủ chuyển tay (cùng stance với lệnh nhiều cờ phức tạp).
    const entry = tail[0] as string
    const isDefaultEntry = ecosystem === 'pypi'
      ? entry.toLowerCase().replace(/[-_.]+/g, '-') === name.toLowerCase().replace(/[-_.]+/g, '-')
      : entry === name || entry === (name.startsWith('@') ? name.split('/')[1] : name)
    if (!isDefaultEntry) return null
    args = tail.slice(1)
  }
  return { ecosystem, runner, packageName: name, version, args }
}

/** Tham số của server đã lưu trong `config.server_command` (lệnh mặc
 * định + tham số): cắt bỏ phần lệnh chạy gói ở đầu, phần còn lại là
 * tham số để điền sẵn form Sửa. */
export function packageArgsFromServerCommand(
  ecosystem: 'npm' | 'pypi',
  packageName: string,
  version: string,
  serverCommand: string[] | null | undefined,
): string[] {
  if (!serverCommand || serverCommand.length === 0) return []
  // Parse trước: dạng --from/-p có token entry sau spec mà cắt theo
  // specToken sẽ để entry lọt vào args của form Sửa.
  const parsed = parsePackageCommand(serverCommand)
  if (parsed && parsed.packageName === packageName) return parsed.args
  const specToken = ecosystem === 'npm' ? `${packageName}@${version}` : `${packageName}==${version}`
  const at = serverCommand.indexOf(specToken)
  if (at >= 0) return serverCommand.slice(at + 1)
  return parsed?.args ?? []
}

function missingEndpoint(e: unknown): boolean {
  return isMissingEndpointError(e)
}

function mcpUpdateConfig(body: McpUpdateBody): Record<string, unknown> {
  const config = { ...mcpCreatePayload(body).config }
  if (body.kind === 'source' || body.kind === 'package') config.env = body.env ?? {}
  // F2: PUT gộp config với config cũ nên vắng key `path` là BE giữ path cũ
  // (và kiểm lại is_dir). Caller khai tường minh thì gửi nguyên văn, kể cả
  // "" để gỡ path; không khai (undefined) thì không đụng.
  if (body.kind === 'source' && body.source_path !== undefined) config.path = body.source_path
  if (body.kind === 'package') {
    // PUT gộp config: `server_command` cũ (gói/version cũ) còn dính nếu
    // không ghi đè. Luôn gửi lệnh mặc định + tham số hiện tại để lần quét
    // sau chạy đúng gói/version/tham số mới, kể cả khi tham số đã xóa hết.
    config.server_command = [
      ...defaultMcpServerCommand(body.ecosystem ?? 'npm', body.package_name ?? '', body.version ?? ''),
      ...(body.args ?? []),
    ]
  }
  return config
}

export async function updateConnectMcp(
  id: string,
  body: McpUpdateBody,
): Promise<{ item: ConnectMcpItem; recreated: boolean }> {
  try {
    const payload = mcpCreatePayload(body)
    const item = await put<ConnectMcpItem>(`/api/connect/mcp/${encodeURIComponent(id)}`, {
      name: body.name,
      // Đổi loại tại chỗ: BE validate theo kind đích, đặt lại quét và tắt
      // mục cho tới khi quét đạt. Vắng `put_kind` thì không gửi kind.
      ...(body.put_kind ? { kind: body.put_kind } : {}),
      config: mcpUpdateConfig(body),
      ...(payload.auth_secret ? { auth_secret: payload.auth_secret } : {}),
    })
    return { item, recreated: false }
  } catch (e) {
    if (!missingEndpoint(e)) throw e
    const created = await createConnectMcpFull(body)
    try {
      await scanConnectMcp(created.id)
    } catch {
      // Quét mới lỗi thì mục mới vẫn ở trạng thái chưa quét, tắt - mục cũ
      // chỉ bị xóa sau khi đã tạo xong mục mới, nên không mất dữ liệu.
    }
    await deleteConnectMcp(id)
    return { item: created, recreated: true }
  }
}

export async function updateConnectSkill(
  id: string,
  body: SkillUpdateBody,
): Promise<{ item: ConnectSkillItem; recreated: boolean }> {
  try {
    const item = await put<ConnectSkillItem>(`/api/connect/skills/${encodeURIComponent(id)}`, body)
    return { item, recreated: false }
  } catch (e) {
    if (!missingEndpoint(e)) throw e
    const created = await createConnectSkill(body)
    try {
      await scanConnectSkill(created.id)
    } catch {
      // Như MCP: quét lỗi thì mục mới vẫn ở trạng thái chưa quét, tắt.
    }
    await deleteConnectSkill(id)
    return { item: created, recreated: true }
  }
}

// ------------------------------------------------------------- platforms
// BE lane (`connect_api.py`): platform tự thêm CRUD + bật/tắt + thử kết nối.
// Inventory Gói 5 nay gộp cả platform tự thêm nên `getConnectPlatformsView`
// phân biệt catalogue/tự thêm theo id (xem CATALOGUE_PLATFORM_IDS).
export type PlatformCheck = {
  ok: boolean
  status?: number | null
  ms?: number | null
  url?: string
  checked_at?: string | null
  note?: string
  error?: string
}

export type ConnectPlatformCustom = {
  id: string
  name: string
  kind?: string | null
  enabled: boolean
  config?: { api_url?: string | null } | null
  last_check?: PlatformCheck | null
}

export type ConnectPlatformView = {
  id: string
  name: string
  kind: string | null
  source: 'catalogue' | 'custom'
  status: 'configured' | 'not_configured'
  enabled: boolean
  apiUrl?: string | null
  lastCheck?: PlatformCheck | null
  detail?: string | null
}

export function createConnectPlatform(body: {
  name: string
  api_url: string
  api_key?: string
}): Promise<ConnectPlatformCustom> {
  return post<ConnectPlatformCustom>('/api/connect/platforms', body)
}

export function getConnectPlatformsCustom(): Promise<ConnectPlatformCustom[]> {
  return get<ConnectPlatformCustom[]>('/api/connect/platforms/custom')
}

export function getConnectPlatform(id: string): Promise<ConnectPlatformCustom & ConnectPlatformItem> {
  return get<ConnectPlatformCustom & ConnectPlatformItem>(`/api/connect/platforms/${encodeURIComponent(id)}`)
}

export function updateConnectPlatform(
  id: string,
  body: { name?: string; api_url?: string },
): Promise<ConnectPlatformCustom> {
  return put<ConnectPlatformCustom>(`/api/connect/platforms/${encodeURIComponent(id)}`, body)
}

export function deleteConnectPlatform(id: string): Promise<{ deleted: string }> {
  return del<{ deleted: string }>(`/api/connect/platforms/${encodeURIComponent(id)}`)
}

export function enableConnectPlatform(id: string): Promise<ConnectPlatformCustom> {
  return post<ConnectPlatformCustom>(`/api/connect/platforms/${encodeURIComponent(id)}/enable`)
}

export function disableConnectPlatform(id: string): Promise<ConnectPlatformCustom> {
  return post<ConnectPlatformCustom>(`/api/connect/platforms/${encodeURIComponent(id)}/disable`)
}

export function testConnectPlatform(id: string): Promise<PlatformCheck> {
  return post<PlatformCheck>(`/api/connect/platforms/${encodeURIComponent(id)}/test`)
}

const CATALOGUE_PLATFORM_IDS = new Set(['github', 'ntfy', 'drive', 'docs'])

/** Gộp platform catalogue + tự thêm thành một danh sách hiển thị. Inventory
 * nay đã gộp cả platform tự thêm nên mục custom có thể đã có trong inventory:
 * khi đó chỉ gộp thêm cờ bật/tắt + lần kiểm + địa chỉ API từ
 * GET /platforms/custom theo đúng id, không đẩy trùng mục. Khi router mở
 * rộng chưa có ở bản triển khai cũ, danh sách custom 404 nên chỉ trả
 * catalogue; cờ bật/tắt và lần kiểm gần nhất cũng chỉ có khi router mới đã
 * mount (GET /platforms/{id} gộp phần đã lưu).
 *
 * Song song hóa (Việc 8, lane perf-fe): inventory + danh sách custom gọi
 * cùng lúc, chi tiết các platform catalogue gọi song song — trước đây là
 * chuỗi 5 hop nối tiếp (inventory -> custom -> 4 lần GET từng platform).
 * `inventory` truyền vào từ trang để một lượt mở trang chỉ gọi inventory
 * đúng một lần. */
export async function getConnectPlatformsView(inventory?: ConnectInventory): Promise<ConnectPlatformView[]> {
  const [inv, customs] = await Promise.all([
    inventory ? Promise.resolve(inventory) : getConnectInventory(),
    getConnectPlatformsCustom().catch((e: unknown) => {
      if (isMissingEndpointError(e)) return null
      throw e
    }),
  ])
  const views: ConnectPlatformView[] = inv.platforms.map((p) => ({
    id: p.id,
    name: p.name,
    kind: p.kind ?? null,
    source: CATALOGUE_PLATFORM_IDS.has(p.id) ? 'catalogue' : 'custom',
    status: p.status,
    enabled: false,
    detail: p.detail ?? null,
  }))
  if (customs) {
    for (const c of customs) {
      const existing = views.find((v) => v.id === c.id)
      if (existing) {
        // Đã có trong inventory: chỉ gộp thêm dữ liệu mà inventory không có.
        existing.enabled = c.enabled
        existing.apiUrl = c.config?.api_url ?? null
        existing.lastCheck = c.last_check ?? null
        continue
      }
      views.push({
        id: c.id,
        name: c.name,
        kind: 'platform',
        source: 'custom',
        status: 'configured',
        enabled: c.enabled,
        apiUrl: c.config?.api_url ?? null,
        lastCheck: c.last_check ?? null,
      })
    }
    await Promise.all(
      views
        .filter((v) => v.source === 'catalogue')
        .map(async (v) => {
          try {
            const full = await getConnectPlatform(v.id)
            v.enabled = (full as ConnectPlatformCustom).enabled ?? false
            v.lastCheck = (full as ConnectPlatformCustom).last_check ?? null
            v.apiUrl = (full as ConnectPlatformCustom).config?.api_url ?? null
          } catch {
            // Router mới chưa có ở bản triển khai cũ: giữ cờ tắt + không có lần kiểm.
          }
        }),
    )
  }
  return views
}
