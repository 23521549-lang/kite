// Logic thuần của luồng đăng nhập Meta (Muse) — không React, không fetch,
// để kiểm bằng `node --test web/tests/meta-login.test.ts` (cùng mẫu với
// KnowledgePending.ts). Hook useMetaLogin.ts bọc logic này với fetch +
// hẹn giờ; MetaGuideBox trong WorkerForm.tsx chỉ hiển thị.
//
// Contract máy chủ (poc/kaggle_worker/web/workers_api.py + muse_sidecar.py):
//   POST /api/workers/muse/login        → 202 {state, login_url, user_code, detail?}
//                                          (lũy đẳng: lượt đang chạy thì trả lượt đó)
//   GET  /api/workers/muse/login        → {state, login_url, user_code, detail?}
//                                          state: unknown|waiting|code_ready|done|failed
//   GET  /api/workers/muse/health       → {ok, logged_in, reachable, email?, detail?, models?}
//   POST /api/workers/muse/sidecar/start→ khởi động sidecar (409 kèm lý do thật khi không được)
// Máy chủ xoay mã thiết bị mỗi 60 giây (CODE_ROTATE_SECONDS trong
// muse_sidecar.py) và một phiên đăng nhập tối đa 300 giây
// (LOGIN_TIMEOUT_SECONDS) rồi ghi state=failed; mỗi mã code_ready máy chủ
// trả kèm mốc xoay (code_expires_at, epoch giây) và FE đếm ngược từ mốc
// đó — đóng/mở lại form hay reload trang vẫn đúng cửa sổ còn lại. Thiếu
// mốc (máy chủ cũ) thì FE đếm ngược từ lúc mã lần đầu xuất hiện.

export type MetaLoginPhase =
  | 'idle' // chưa bấm đăng nhập, không có lượt nào đang chạy
  | 'checking' // đang kiểm tra/khởi động (health → sidecar → login)
  | 'waiting_code' // đã gọi login, chờ sidecar in mã
  | 'code_ready' // có mã còn trong cửa sổ 60 giây
  | 'code_expired' // mã quá cửa sổ 60 giây, đang chờ máy chủ cấp mã mới
  | 'logged_in' // health xác nhận đã đăng nhập — form mở khóa
  | 'error' // lỗi cần người dùng bấm thử lại/lấy mã mới (lý do thật ở `error`)

export type MetaErrorKind =
  | 'no_config' // sidecar chưa có cấu hình trên máy này
  | 'no_worker' // chưa có worker Muse nên máy chủ chưa khởi động được sidecar
  | 'not_installed' // chưa cài binary sidecar
  | 'key_refused' // sidecar từ chối khóa (khóa không khớp cấu hình)
  | 'sidecar_down' // không nối được sidecar (chưa chạy)
  | 'port_busy' // cổng 8317 bị tiến trình khác giữ
  | 'route_missing' // máy chủ chưa có route đăng nhập Meta (404)
  | 'network' // không nối được máy chủ Kite / lỗi mạng tạm thời
  | 'login_failed' // lượt đăng nhập hỏng (state=failed, detail của máy chủ)
  | 'unknown'

export type MetaLoginError = {
  kind: MetaErrorKind
  /** Câu hiển thị cho người dùng: lý do thật + bước tiếp theo làm được. */
  message: string
  /** Lý do gốc máy chủ trả về, giữ nguyên để đối chiếu (có thể trùng message). */
  detail: string
}

export type MetaLoginView = {
  phase: MetaLoginPhase
  code: string | null
  loginUrl: string
  email: string | null
  loggedIn: boolean
  /** Giây còn lại của mã hiện tại; null khi chưa có mã. 0 = đã hết cửa sổ. */
  secondsLeft: number | null
  error: MetaLoginError | null
  /** Ghi chú không phải lỗi (vd mã còn hạn, đang lấy mã mới). */
  notice: string | null
  /** Đang gọi mạng cho một hành động bấm nút (khóa nút, hiện loading). */
  busy: boolean
}

/** Cửa sổ xoay mã của máy chủ (muse_sidecar.py CODE_ROTATE_SECONDS). */
export const META_CODE_WINDOW_SECONDS = 60
/** Trần một phiên đăng nhập phía máy chủ (LOGIN_TIMEOUT_SECONDS). */
export const META_LOGIN_TIMEOUT_SECONDS = 300
/** Nhịp poll khi luồng đang chạy. */
export const META_POLL_MS = 3_000
/** Số lần tự lấy mã mới liên tiếp khi lượt đăng nhập hỏng; hết ngân sách thì dừng và chờ người dùng bấm. */
export const META_AUTO_RESTART_BUDGET = 3

export const META_DEVICE_URL = 'https://auth.meta.com/device'

type LoginStateLike = {
  state?: string | null
  login_url?: string | null
  user_code?: string | null
  detail?: string | null
  // Mốc hết hạn máy chủ có thể trả thêm sau này (chưa có trong contract hiện tại).
  code_expires_at?: number | string | null
  expires_at?: number | string | null
  expires_in?: number | null
}

type HealthLike = {
  ok?: boolean
  logged_in?: boolean
  reachable?: boolean
  email?: string | null
  detail?: string | null
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

/** Phân loại một lý do lỗi máy chủ trả về (detail của health/login hoặc
 * message của ApiError) thành nhóm có bước tiếp theo rõ ràng. */
export function classifyMetaError(detail: string, status?: number): MetaErrorKind {
  const d = detail.toLowerCase()
  if (status === 404) return 'route_missing'
  if (d.includes('chưa có worker muse')) return 'no_worker'
  if (d.includes('chưa có cấu hình sidecar')) return 'no_config'
  if (d.includes('chưa cài sidecar')) return 'not_installed'
  if (d.includes('từ chối khóa') || d.includes('khóa không khớp')) return 'key_refused'
  if (d.includes('cổng') && (d.includes('đang bị') || d.includes('không mở'))) return 'port_busy'
  if (d.includes('không nối được sidecar')) return 'sidecar_down'
  if (d.includes('quá thời gian chờ')) return 'login_failed'
  if (
    d.includes('failed to fetch') ||
    d.includes('networkerror') ||
    d.includes('load failed') ||
    d.includes('không nối được máy chủ') ||
    // AbortSignal.timeout của Workers.api: fetch treo quá hạn bị hủy —
    // cùng nhóm lỗi mạng tạm thời (poll giãn nhịp, tự hồi phục).
    d.includes('timed out') ||
    d.includes('timeout') ||
    d.includes('aborted') ||
    d.includes('aborterror')
  )
    return 'network'
  return 'unknown'
}

/** Câu hiển thị: luôn gồm lý do thật của máy chủ và bước tiếp theo làm
 * được — không bao giờ để người dùng kẹt ở một câu cụt kiểu "chưa có cấu
 * hình sidecar" mà không biết phải làm gì. */
export function metaErrorMessage(kind: MetaErrorKind, detail: string): string {
  const reason = detail.trim()
  const withReason = (action: string) => (reason ? `${action} (máy chủ báo: ${reason})` : action)
  switch (kind) {
    case 'no_config':
      return withReason(
        'Sidecar CLIProxyAPI trên máy này chưa có cấu hình nên chưa đăng nhập Meta được. Bấm Thử lại để Kite khởi động sidecar; nếu vẫn lỗi, máy chủ cần được cấu hình sidecar trước.',
      )
    case 'no_worker':
      return withReason(
        'Máy này chưa có worker Muse và sidecar chưa có cấu hình, nên Kite chưa khởi động được sidecar để đăng nhập. Cần cấu hình sidecar trên máy chủ trước, rồi bấm Thử lại.',
      )
    case 'not_installed':
      return withReason(
        'Sidecar CLIProxyAPI chưa được cài trên máy chủ nên chưa đăng nhập Meta được. Cài sidecar trên máy chủ rồi bấm Thử lại.',
      )
    case 'key_refused':
      return withReason(
        'Sidecar từ chối khóa vì khóa không khớp cấu hình sidecar. Bấm Thử lại để Kite căn lại cấu hình sidecar rồi đăng nhập.',
      )
    case 'sidecar_down':
      return withReason('Chưa nối được sidecar trên máy này (có thể chưa chạy). Bấm Thử lại để Kite khởi động sidecar rồi đăng nhập.')
    case 'port_busy':
      return withReason(
        'Cổng của sidecar đang bị một tiến trình khác giữ nên sidecar chưa khởi động được. Dừng tiến trình đó trên máy chủ rồi bấm Thử lại.',
      )
    case 'route_missing':
      return withReason(
        'Máy chủ Kite chưa có chức năng đăng nhập Meta (bản máy chủ cũ). Cập nhật máy chủ rồi thử lại.',
      )
    case 'network':
      return withReason('Chưa nối được máy chủ Kite. Kiểm tra kết nối rồi bấm Thử lại — mã đang hiện (nếu có) vẫn giữ nguyên.')
    case 'login_failed':
      return withReason('Lượt đăng nhập Meta vừa hỏng. Bấm Lấy mã mới để thử lại.')
    default:
      return reason || 'Đăng nhập Meta chưa thực hiện được. Bấm Thử lại.'
  }
}

export function makeMetaError(detail: string, status?: number): MetaLoginError {
  const kind = classifyMetaError(detail, status)
  return { kind, detail: detail.trim(), message: metaErrorMessage(kind, detail) }
}

/** Lỗi từ một lần gọi mạng (ApiError của web/src/api.ts hoặc lỗi fetch). */
export function metaErrorFromThrown(error: unknown): MetaLoginError {
  const status =
    error && typeof error === 'object' && 'status' in error && typeof (error as { status: unknown }).status === 'number'
      ? (error as { status: number }).status
      : undefined
  const message = error instanceof Error ? error.message : String(error ?? '')
  if (status === 404) return makeMetaError(message || 'HTTP 404', 404)
  if (status !== undefined && status >= 500) return makeMetaError(message || `HTTP ${status}`)
  return makeMetaError(message, status)
}

/** Mốc hết hạn của mã (epoch ms) nếu máy chủ trả; null khi máy chủ không trả
 * (contract hiện tại) — lúc đó FE tự đếm từ lúc mã xuất hiện. */
export function codeExpiryFromState(state: LoginStateLike, nowMs: number): number | null {
  const raw = state.code_expires_at ?? state.expires_at
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
    // Epoch giây (< 10^12) hay epoch mili-giây: cả hai đều đọc được.
    return raw < 1e12 ? raw * 1000 : raw
  }
  if (typeof raw === 'string' && raw.trim()) {
    const parsed = Date.parse(raw)
    if (Number.isFinite(parsed)) return parsed
  }
  if (typeof state.expires_in === 'number' && Number.isFinite(state.expires_in) && state.expires_in > 0) {
    return nowMs + state.expires_in * 1000
  }
  return null
}

/** Giây còn lại của mã: ưu tiên mốc máy chủ trả, không có thì đếm cửa sổ
 * xoay 60 giây từ lúc mã lần đầu xuất hiện phía FE. */
export function codeSecondsLeft(
  codeIssuedAtMs: number | null,
  serverExpiryMs: number | null,
  nowMs: number,
): number | null {
  if (serverExpiryMs !== null) return Math.max(0, Math.ceil((serverExpiryMs - nowMs) / 1000))
  if (codeIssuedAtMs === null) return null
  const elapsed = Math.floor((nowMs - codeIssuedAtMs) / 1000)
  return Math.max(0, META_CODE_WINDOW_SECONDS - elapsed)
}

/** Nhịp poll tiếp theo: nhịp thường khi mọi thứ ổn; lỗi mạng liên tiếp thì
 * giãn dần (3s → 6s → 12s → tối đa 15s) nhưng không bao giờ dừng poll vì
 * một lần lỗi — form đang mở phải tự hồi phục khi mạng/máy chủ trở lại. */
export function nextPollDelayMs(consecutiveErrors: number): number {
  if (consecutiveErrors <= 0) return META_POLL_MS
  return Math.min(15_000, META_POLL_MS * 2 ** consecutiveErrors)
}

/** Quyết định khi một lượt đăng nhập hỏng (state=failed): còn ngân sách thì
 * tự lấy mã mới, hết ngân sách thì dừng ở trạng thái lỗi chờ người dùng.
 * Ngân sách đặt lại mỗi khi một mã mới xuất hiện (code_ready) nên phiên
 * 300 giây hết hạn bình thường vẫn tự nối tiếp được vô hạn. */
export function failedLoginAction(autoRestartsUsed: number): 'auto_restart' | 'wait_user' {
  return autoRestartsUsed < META_AUTO_RESTART_BUDGET ? 'auto_restart' : 'wait_user'
}

/** Health có đang ở trạng thái cần sidecar được khởi động/căn lại không:
 * sidecar chưa nối được, chưa có cấu hình, hoặc khóa không khớp (khởi
 * động lại sẽ căn cấu hình theo khóa worker khi đã có worker). Chỉ dùng
 * để quyết định lần thử start best-effort trong lúc poll — KHÔNG dùng làm
 * cổng chặn login: POST login tự bootstrap key+config+start ở lần đầu
 * (contract V3-2), còn start trước login ăn 409 "chưa có worker" trên
 * máy trống. */
export function healthNeedsSidecarStart(health: HealthLike): boolean {
  if (health.logged_in) return false
  if (health.reachable === false) return true
  const kind = classifyMetaError(asText(health.detail))
  return kind === 'no_config' || kind === 'key_refused' || kind === 'sidecar_down'
}

/** Trong lúc poll sau khi POST login đã chạy: health vẫn chưa nối được
 * (vd sidecar chết giữa lượt) thì thử POST sidecar/start một lần cho mỗi
 * đợt chưa-nối-được — best-effort, lỗi start không chặn poll/login. Đợt
 * mới tính từ lúc health nối lại được (hook đặt lại cờ khi reachable). */
export function pollSidecarStartAction(
  health: HealthLike | null,
  attemptedSinceReachable: boolean,
): 'attempt' | 'skip' {
  if (!health || attemptedSinceReachable) return 'skip'
  return healthNeedsSidecarStart(health) ? 'attempt' : 'skip'
}

/** Pha suy từ một cặp (login state, health) mới nhất + đồng hồ đếm ngược.
 * Health là nguồn sự thật cho "đã đăng nhập"; login state cho mã. */
export function phaseFromSnapshot(args: {
  login: LoginStateLike | null
  health: HealthLike | null
  code: string | null
  secondsLeft: number | null
  active: boolean // người dùng đã bấm đăng nhập hoặc đang nối tiếp một lượt chạy sẵn
}): MetaLoginPhase {
  if (args.health?.logged_in) return 'logged_in'
  const state = asText(args.login?.state)
  if (state === 'failed') return 'error'
  if (args.code) return args.secondsLeft !== null && args.secondsLeft <= 0 ? 'code_expired' : 'code_ready'
  if (state === 'waiting' || state === 'code_ready' || args.active) return 'waiting_code'
  return 'idle'
}

/** Mã hiển thị sau một snapshot: lượt hỏng thì mã cũ chết theo — không giữ
 * mã chết trên màn hình; các trạng thái khác giữ mã mới nhất máy chủ trả,
 * máy chủ chưa trả mã mới thì giữ mã đang hiện (mã xoay: mã cũ ở lại tới
 * khi mã mới được in, đúng cách máy chủ vận hành). */
export function codeFromSnapshot(login: LoginStateLike | null, currentCode: string | null): string | null {
  if (asText(login?.state) === 'failed') return null
  const fresh = asText(login?.user_code)
  return fresh || currentCode
}

/** Ghi chú khi bấm Lấy mã mới mà máy chủ trả lại đúng mã đang hiện (POST
 * login lũy đẳng khi lượt đang chạy — máy chủ tự xoay mã mỗi 60 giây, FE
 * không ép xoay sớm được qua contract hiện tại). Câu canonical không lặp
 * số giây: dòng đếm ngược ngay phía trên đã hiện số giây còn lại, ghi chú
 * chỉ thêm sự thật mới (sidecar tự cấp mã mới khi mã hiện tại hết hạn). */
export function sameCodeNotice(secondsLeft: number | null): string {
  if (secondsLeft !== null && secondsLeft > 0)
    return 'Sidecar sẽ tự cấp mã mới khi mã này hết hạn.'
  return 'Sidecar đang cấp mã mới — mã sẽ tự đổi trên màn hình trong ít giây.'
}

/** Mã mới đã về thì ghi chú của mã cũ hết giá trị: xóa notice để không
 * còn dòng "mã hiện tại…" của mã trước chồng lên đếm ngược của mã mới. */
export function shouldClearNoticeOnCodeChange(prevCode: string | null, nextCode: string | null): boolean {
  return nextCode !== null && nextCode !== prevCode
}
