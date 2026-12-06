// Logic thuần của chuỗi sau đăng nhập Meta (Muse) — không React, không
// fetch trực tiếp, để kiểm bằng `node --test web/tests/meta-post-login.test.ts`
// (cùng mẫu metaLoginLogic.ts của V3-4). WorkerForm.tsx bọc logic này với
// state + lệnh gọi mạng thật (Workers.api.ts). Lỗi trả về dạng mã
// (MuseFlowErrorCode / MuseKeyNoteCode); chữ hiện cho người dùng nằm ở
// i18n (workers.muse.*) và form ánh xạ mã sang khóa lúc render, đúng mẫu
// workerFormValidation.ts — luật kiểm trường chi tiết (định dạng URL
// gateway…) ở workerFormValidation, các mã ở đây chỉ để flow dừng đúng
// bước trước khi gọi mạng.
//
// Chuỗi phải đúng (contract V3-2, workers_api.py + workers.py):
//   1. Đăng nhập Meta xong → lấy lại GET /api/workers/muse/sidecar/key và
//      điền key sidecar thật vào ô API key. Lần đăng nhập đầu tiên trên
//      máy trống tự bootstrap (mint key + ghi config + khởi động sidecar),
//      nên key chỉ tồn tại SAU khi bấm Đăng nhập — form mở ra lấy key một
//      lần lúc đầu là chưa đủ: lúc đó configured:false, ô key trống, rồi
//      Thử kết nối fail vì thiếu key dù đã đăng nhập.
//   2. Thử kết nối (POST /api/providers/test) gửi đúng base sidecar
//      http://127.0.0.1:8317/v1 + key đó + model đang chọn. BE nhánh muse
//      không tự ép base sidecar khi thử (nó probe đúng base được gửi), nên
//      FE phải chặn gateway sai trước khi gọi.
//   3. Tạo worker (POST /api/workers, type muse) gửi key/base/model đó:
//      key gửi kèm trở thành key của worker (sidecar đã chấp nhận sẵn);
//      bỏ trống thì BE tự sinh key khác và bước 4 phải căn lại.
//   4. Sau tạo: POST /api/workers/muse/sidecar/start {worker_id} căn
//      config sidecar về key của worker vừa tạo + khởi động sidecar.
//      Thiếu bước này gateway trình key worker và bị sidecar từ chối 401
//      khi config còn giữ key độc lập. Start lỗi không làm mất worker đã
//      tạo — form hiện cảnh báo căn khóa kèm bước tiếp theo.
//   5. Sửa worker Muse có sẵn: key/gateway do Kite quản lý qua sidecar,
//      form hiện read-only và PATCH không bao giờ gửi api_key/base_url
//      (BE từ chối hai trường đó cho worker Muse) — key giữ nguyên theo
//      đúng nghĩa bỏ trống = giữ cũ. Thử kết nối khi sửa dùng key riêng
//      của worker (GET key?worker_id=), thiếu thì đọc lại rồi mới thử.

export type MuseSidecarKeyLike = {
  api_key: string | null
  base_url: string
  configured: boolean
}

/** Ghi chú dưới ô API key của form tạo Meta, dạng mã để form hiện theo
 * ngôn ngữ (workers.muse.key.*): key Kite tự sinh cho sidecar / sidecar
 * chưa có key / chưa đọc được key / key đang nhập khác key sidecar. */
export type MuseKeyNoteCode = 'generated' | 'none' | 'unread' | 'differs'

/** Trạng thái ô API key sau một lần đọc key sidecar: giá trị điền vào ô,
 * mã ghi chú dưới ô, và giá trị nào là key Kite tự điền (để lần đọc sau
 * biết key đang hiện là tự điền — được cập nhật khi sidecar xoay key —
 * hay người dùng tự gõ — phải giữ nguyên). */
export type MuseKeyState = {
  apiKey: string
  noteCode: MuseKeyNoteCode
  autoFilled: string | null
}

/** Mã lỗi của các flow sau đăng nhập; form ánh xạ sang lỗi tại trường
 * (modelError/gatewayError/apiKeyError của workerFormValidation) lúc
 * render: model-* → trường Model, gateway-* → trường gateway,
 * key-* → trường API key. */
export type MuseFlowErrorCode =
  | 'model-required'
  | 'model-standard'
  | 'gateway-required'
  | 'gateway-sidecar'
  | 'key-too-short'
  | 'key-unread-test'

/** Áp dụng kết quả một lần GET key vào ô API key của form tạo Meta.
 * - Sidecar đã có key: ô trống hoặc đang giữ key tự điền cũ → điền key
 *   mới nhất (đây là bước lấy lại key sau đăng nhập: key được mint lúc
 *   login bootstrap, sau thời điểm form mở). Người dùng đã tự gõ key
 *   khác → giữ nguyên key của họ và cảnh báo lệch key sidecar.
 * - Sidecar chưa có key (chưa login lần nào): giữ nguyên ô, ghi rõ Kite
 *   tự sinh key khi bấm Đăng nhập Meta lần đầu (login bootstrap mint key).
 * - Đọc key lỗi: giữ nguyên ô, ghi rõ chưa đọc được. */
export function museKeyAfterFetch(
  currentApiKey: string,
  autoFilled: string | null,
  fetched: MuseSidecarKeyLike | null,
  fetchFailed: boolean,
): MuseKeyState {
  const current = currentApiKey ?? ''
  if (fetchFailed || !fetched) {
    return { apiKey: current, noteCode: 'unread', autoFilled }
  }
  const fetchedKey = typeof fetched.api_key === 'string' ? fetched.api_key.trim() : ''
  if (!fetched.configured || !fetchedKey) {
    return { apiKey: current, noteCode: 'none', autoFilled }
  }
  if (!current.trim() || current === autoFilled || current === fetchedKey) {
    return { apiKey: fetchedKey, noteCode: 'generated', autoFilled: fetchedKey }
  }
  return { apiKey: current, noteCode: 'differs', autoFilled }
}

/** Đọc key sidecar rồi áp dụng vào ô key. Luôn đọc thật (không tin giá trị
 * cũ): dùng ở lúc mở form, lúc đăng nhập vừa xong, và ngay trước Thử kết
 * nối/Tạo worker — lần đọc cuối này đóng cả khoảng đua "nút vừa mở khóa
 * theo logged_in nhưng lần lấy key sau login chưa về". Đọc lỗi không ném
 * ra ngoài: trả trạng thái giữ nguyên ô kèm ghi chú, để luồng gọi quyết
 * định tiếp (Thử kết nối dừng, Tạo worker đi tiếp đường BE tự sinh key). */
export async function ensureMuseKey(
  currentApiKey: string,
  autoFilled: string | null,
  fetchKey: () => Promise<MuseSidecarKeyLike>,
): Promise<MuseKeyState & { fetched: MuseSidecarKeyLike | null; fetchFailed: boolean }> {
  try {
    const fetched = await fetchKey()
    return { ...museKeyAfterFetch(currentApiKey, autoFilled, fetched, false), fetched, fetchFailed: false }
  } catch {
    return { ...museKeyAfterFetch(currentApiKey, autoFilled, null, true), fetched: null, fetchFailed: true }
  }
}

/** Địa chỉ gateway chuẩn hóa để so sánh/gửi: bỏ khoảng trắng và dấu /
 * cuối (BE cũng rstrip("/") trước khi so với địa chỉ sidecar). */
export function normalizeMuseGateway(gateway: string): string {
  return String(gateway ?? '').trim().replace(/\/+$/, '')
}

/** Gateway của worker Muse phải là đúng địa chỉ sidecar trên máy này —
 * worker Muse gắn với sidecar theo định nghĩa, BE từ chối địa chỉ khác
 * lúc tạo; FE chặn ngay từ Thử kết nối để không probe nhầm địa chỉ.
 * (Phân biệt "không đúng định dạng URL" là việc của lỗi tại trường ở
 * workerFormValidation; flow chỉ cần biết gateway có dùng được không.) */
export function museGatewayErrorCode(gateway: string, sidecarBaseUrl: string): MuseFlowErrorCode | null {
  if (!String(gateway ?? '').trim()) return 'gateway-required'
  if (normalizeMuseGateway(gateway) === normalizeMuseGateway(sidecarBaseUrl)) return null
  return 'gateway-sidecar'
}

/** Model Muse chỉ nhận bản Standard (bản -contributor để Meta dùng code
 * huấn luyện, BE từ chối 400). Trống → cần một model. */
export function museModelErrorCode(model: string, allowedModels: readonly string[]): MuseFlowErrorCode | null {
  const trimmed = String(model ?? '').trim()
  if (!trimmed) return 'model-required'
  if (!allowedModels.includes(trimmed)) return 'model-standard'
  return null
}

/** Key sidecar gửi kèm (nếu có) phải dài ít nhất 24 ký tự (BE từ chối
 * ngắn hơn); trống là hợp lệ — BE tự sinh key worker. */
export function museKeyLengthErrorCode(apiKey: string): MuseFlowErrorCode | null {
  const trimmed = String(apiKey ?? '').trim()
  if (trimmed && trimmed.length < 24) return 'key-too-short'
  return null
}

/** Body POST /api/workers cho worker Muse: type muse + key/base/model
 * đang có trong form. api_key chỉ gửi khi có key thật (key sidecar đã
 * lấy lại sau login) — gửi kèm thì worker nhận đúng key sidecar đang
 * chấp nhận; trống thì bỏ trường để BE tự sinh. monthly_cap chỉ gửi khi
 * chủ đặt trần (khớp luật gửi trần của các hãng khác trong form). */
export function buildMuseCreateBody(args: {
  label: string
  slug: string
  model: string
  gateway: string
  apiKey: string
  cap?: unknown
}): Record<string, unknown> {
  const out: Record<string, unknown> = {
    label: String(args.label ?? '').trim(),
    id: args.slug,
    type: 'muse',
    models: [String(args.model ?? '').trim()],
    base_url: normalizeMuseGateway(args.gateway),
  }
  const key = String(args.apiKey ?? '').trim()
  if (key) out.api_key = key
  if (args.cap !== undefined && args.cap !== null && args.cap !== '') out.monthly_cap = args.cap
  return out
}

/** Body POST /api/providers/test cho Muse: đúng contract V3-2 — type,
 * base sidecar, key, models; không kèm trường thừa của body tạo worker. */
export function buildMuseTestBody(args: { model: string; gateway: string; apiKey: string }): Record<string, unknown> {
  return {
    type: 'muse',
    base_url: normalizeMuseGateway(args.gateway),
    api_key: String(args.apiKey ?? '').trim(),
    models: [String(args.model ?? '').trim()],
  }
}

/** Thay đổi PATCH cho worker Muse có sẵn: chỉ tên hiển thị, model
 * (Standard) và trần chi tiêu. api_key/base_url/giá không bao giờ xuất
 * hiện ở đây — key của worker giữ nguyên vì không gửi gì về key (BE từ
 * chối sửa key/gateway của worker Muse). Model để trống = giữ model cũ. */
export function buildMuseEditChanges(args: {
  label: string
  currentLabel: string
  model: string
  currentModel: string
  cap: unknown
  initialCap: unknown
  capPeriod: 'monthly' | 'daily'
  allowedModels: readonly string[]
}): { changes: Record<string, unknown> } | { errorCode: MuseFlowErrorCode } {
  const changes: Record<string, unknown> = {}
  const name = String(args.label ?? '').trim()
  if (name !== args.currentLabel) changes.label = name
  const model = String(args.model ?? '').trim()
  if (model && model !== args.currentModel) {
    const modelError = museModelErrorCode(model, args.allowedModels)
    if (modelError) return { errorCode: modelError }
    changes.models = [model]
  }
  const capVal = args.cap ?? null
  if (capVal !== args.initialCap) {
    changes[args.capPeriod === 'monthly' ? 'monthly_cap' : 'daily_cap'] = capVal
  }
  return { changes }
}

function thrownMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error ?? '')
}

export type MuseTestFlowResult =
  | { ok: true; result: Record<string, any>; keyState: MuseKeyState }
  | { ok: false; errorCode: MuseFlowErrorCode; keyState: MuseKeyState | null }

/** Luồng Thử kết nối của form tạo Meta: kiểm model/gateway trước khi gọi
 * mạng (gateway sai là lỗi ngay, không probe nhầm địa chỉ), lấy lại key
 * sidecar, rồi thử đúng base + key + model. Không có key nào dùng được
 * (đọc key hỏng và ô trống) thì dừng với mã key-unread-test thay vì gọi
 * BE để nhận câu thiếu key đã cũ. Lỗi mạng của chính lần thử thì ném ra
 * ngoài cho form hiện như các hãng khác. */
export async function runMuseTestFlow(
  deps: {
    fetchKey: () => Promise<MuseSidecarKeyLike>
    test: (body: Record<string, unknown>) => Promise<Record<string, any>>
  },
  args: {
    model: string
    gateway: string
    apiKey: string
    autoFilled: string | null
    sidecarBaseUrl: string
    allowedModels: readonly string[]
  },
): Promise<MuseTestFlowResult> {
  const modelError = museModelErrorCode(args.model, args.allowedModels)
  if (modelError) return { ok: false, errorCode: modelError, keyState: null }
  const gatewayError = museGatewayErrorCode(args.gateway, args.sidecarBaseUrl)
  if (gatewayError) return { ok: false, errorCode: gatewayError, keyState: null }
  const keyState = await ensureMuseKey(args.apiKey, args.autoFilled, deps.fetchKey)
  if (!keyState.apiKey.trim()) {
    return { ok: false, errorCode: 'key-unread-test', keyState }
  }
  const keyError = museKeyLengthErrorCode(keyState.apiKey)
  if (keyError) return { ok: false, errorCode: keyError, keyState }
  const result = await deps.test(buildMuseTestBody({ model: args.model, gateway: args.gateway, apiKey: keyState.apiKey }))
  return { ok: true, result, keyState }
}

export type MuseCreateFlowResult = {
  res: Record<string, any>
  workerId: string
  startError: string | null
  keyState: MuseKeyState
}

/** Luồng Tạo worker Muse: lấy lại key sidecar → tạo worker kèm key đó →
 * POST sidecar/start căn config về key của worker vừa tạo. Đọc key hỏng
 * không chặn tạo (BE tự sinh key worker, start căn lại — vẫn đúng chuỗi);
 * tạo worker hỏng thì lỗi ném ra ngoài và không gọi start; start hỏng
 * thì worker vẫn đã tạo, trả startError (lý do gốc của máy chủ) để form
 * hiện cảnh báo căn khóa thay vì báo thành công trơn. */
export async function runMuseCreateFlow(
  deps: {
    fetchKey: () => Promise<MuseSidecarKeyLike>
    create: (body: Record<string, unknown>) => Promise<Record<string, any>>
    startSidecar: (workerId: string) => Promise<unknown>
  },
  args: {
    label: string
    slug: string
    model: string
    gateway: string
    apiKey: string
    autoFilled: string | null
    cap?: unknown
    sidecarBaseUrl: string
    allowedModels: readonly string[]
    // Câu dự phòng khi start hỏng mà lỗi ném ra không có message — form
    // đưa vào bản đã dịch theo ngôn ngữ giao diện (logic thuần không tự
    // giữ chữ hiển thị).
    startFailedText: string
  },
): Promise<MuseCreateFlowResult> {
  const keyState = await ensureMuseKey(args.apiKey, args.autoFilled, deps.fetchKey)
  const body = buildMuseCreateBody({
    label: args.label,
    slug: args.slug,
    model: args.model,
    gateway: args.gateway,
    apiKey: keyState.apiKey,
    cap: args.cap,
  })
  const res = await deps.create(body)
  const workerId =
    typeof res?.added === 'string' && res.added ? res.added : typeof res?.id === 'string' && res.id ? res.id : args.slug
  let startError: string | null = null
  try {
    await deps.startSidecar(workerId)
  } catch (e) {
    startError = thrownMessage(e) || args.startFailedText
  }
  return { res, workerId, startError, keyState }
}

export type MuseEditTestFlowResult =
  | { ok: true; result: Record<string, any>; editKey: string }
  | { ok: false; errorCode: MuseFlowErrorCode; editKey: string | null }

/** Luồng Thử kết nối của form sửa Muse: thử bằng key riêng của worker
 * đó (đọc từ GET key?worker_id=, hiện read-only trong form). Chưa đọc
 * được key thì đọc lại một lần ngay lúc bấm thử; vẫn không có key thì
 * báo key-unread-test thay vì thử bằng key trống. Gateway luôn là địa
 * chỉ sidecar. */
export async function runMuseEditTestFlow(
  deps: {
    fetchWorkerKey: () => Promise<MuseSidecarKeyLike>
    test: (body: Record<string, unknown>) => Promise<Record<string, any>>
  },
  args: {
    model: string
    editKey: string | null
    sidecarBaseUrl: string
    allowedModels: readonly string[]
  },
): Promise<MuseEditTestFlowResult> {
  const modelError = museModelErrorCode(args.model, args.allowedModels)
  if (modelError) return { ok: false, errorCode: modelError, editKey: args.editKey }
  let key = typeof args.editKey === 'string' ? args.editKey.trim() : ''
  if (!key) {
    try {
      const fetched = await deps.fetchWorkerKey()
      key = typeof fetched.api_key === 'string' ? fetched.api_key.trim() : ''
    } catch {
      key = ''
    }
  }
  if (!key) {
    return { ok: false, errorCode: 'key-unread-test', editKey: null }
  }
  const result = await deps.test(buildMuseTestBody({ model: args.model, gateway: args.sidecarBaseUrl, apiKey: key }))
  return { ok: true, result, editKey: key }
}
