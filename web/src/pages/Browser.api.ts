// Helpers riêng của trang Trình duyệt (không sửa web/src/api.ts).
//
// Hợp đồng với back end — các endpoint này ĐÃ CÓ, FE chỉ dùng lại:
//   POST /api/workers/{id}/browser — mở notebook của worker Kaggle (mở Chromium
//     phía gateway rồi đi tới trang sửa notebook); xem poc/kaggle_worker/web/app.py.
//   WebSocket /api/browser/ws — khung hình JPEG + trạng thái của trình duyệt Kite,
//     nhận lại chuột/bàn phím/điều hướng; xem poc/kaggle_worker/browser.py.
//
// Hai chỗ BE chưa theo đúng spec trang này — FE đã code theo spec, BE cần
// lane riêng bổ sung (FE không tự sửa BE):
//   1. Tìm kiếm Google: resolveAddress() dưới đây biến từ khóa thành trang kết
//      quả Google (site:kaggle.com …), nhưng allowed_url() trong
//      poc/kaggle_worker/browser.py CHỈ cho kaggle.com và accounts.google.com —
//      www.google.com vẫn bị chặn (BE trả status.blocked và FE hiện đúng câu
//      "Đã chặn trang ngoài kaggle.com: …"). Đây là QUYẾT ĐỊNH GIỮ HẸP của
//      parent (wave 2): KHÔNG mở google.com; tìm kiếm Google trong demo chỉ là
//      mô phỏng — FE giữ đúng câu chặn, không giả vờ tìm được thật.
//   2. Nhiều tab: BE chỉ có MỘT trang Chromium duy nhất (popup cũng gộp vào
//      trang đó). FE giả lập nhiều tab bằng cách giữ url/history riêng từng tab
//      và gửi {t:'goto'} mỗi lần đổi tab; chung một phiên đăng nhập vì cùng một
//      Chromium/context phía BE. Nút Lùi/Tiến của FE cũng đi bằng goto tới url
//      trong history riêng của tab, không dùng nav back/forward của BE (history
//      chung của BE không khớp history từng tab).
//   3. Chạy liên tục nền: BE đã có cơ chế ẩn: WS {t:'hide'} / gateway hide()
//      dừng screencast nhưng giữ Chromium + phiên, idle timer không đóng nữa;
//      chỉ {t:'close'}/{t:'stop'} mới đóng Chromium thật. FE gửi {t:'hide'}
//      khi listener cuối cùng gỡ đăng ký (đóng cửa sổ), rồi đóng socket để lần
//      mở sau tạo viewer mới và BE bật lại screencast. Router POST
//      /api/browser/hide|stop|forget đã mount trong create_app (app.py, wave
//      tích hợp) — FE vẫn dùng đường WS cho hide vì socket đã mở sẵn lúc
//      unmount; "Quên đăng nhập" dùng POST /api/browser/forget.
//      "Quên đăng nhập" có nút trong trang này (wave 2): ở khu vực trạng thái
//      "Chưa kết nối" của KaggleScreen, gọi forgetBrowserLogin() dưới đây —
//      POST /api/browser/forget với body {"confirm": true} (trang hỏi trước
//      bằng confirm); nếu gọi lỗi thì trang báo lỗi, không giả vờ đã xóa.

import { post, wsUrl } from '../api'

export const KAGGLE_HOME = 'https://www.kaggle.com/'
export const GOOGLE_SEARCH = 'https://www.google.com/search'
/** Chiều rộng cơ sở trang web render bên trong (khung Chromium của BE). */
export const BASE_VIEWPORT_WIDTH = 1280
/** Chiều cao khung Chromium của BE (khung hình JPEG gửi về). */
export const BASE_VIEWPORT_HEIGHT = 800

export type BrowserWorker = { id: string; kernel: string; auto: boolean }

export type BrowserStatus = {
  open: boolean
  background?: boolean
  url?: string
  title?: string
  blocked?: string
  busy?: boolean
  error?: string
  workers: BrowserWorker[]
}

export type BrowserMessage =
  | { t: 'frame'; w: number; h: number; d: string }
  | { t: 'note'; s: string }
  | { t: 'status'; status: BrowserStatus }
  | { t: 'connected' }
  | { t: 'disconnected'; code: number }

// ---------------------------------------------------------------- địa chỉ
const ALLOWED_HOSTS = ['kaggle.com', 'google.com']

export function isAllowedHost(host: string): boolean {
  const h = host.toLowerCase()
  return ALLOWED_HOSTS.some((allowed) => h === allowed || h.endsWith(`.${allowed}`))
}

export type ResolvedAddress =
  | { kind: 'goto'; url: string }
  | { kind: 'blocked'; blocked: string }
  | { kind: 'empty' }

/**
 * Biến những gì người dùng gõ vào thanh địa chỉ thành hành động:
 * - URL kaggle.com/google.com đầy đủ (có hoặc không có scheme) thì đi thẳng.
 * - Từ khóa (có khoảng trắng, hoặc không phân tích được thành URL) thì tới
 *   trang kết quả Google, giới hạn trong kaggle.com để kết quả Kaggle lên đầu.
 * - Host ngoài kaggle.com/google.com thì chặn ngay ở FE (BE cũng chặn và
 *   báo lại qua status.blocked); không gửi gì lên BE.
 */
export function resolveAddress(raw: string): ResolvedAddress {
  const input = raw.trim()
  if (!input) return { kind: 'empty' }
  if (/\s/.test(input)) return { kind: 'goto', url: googleSearchUrl(input) }
  let parsed: URL | null = null
  try {
    parsed = new URL(input)
  } catch {
    try {
      parsed = new URL(`https://${input}`)
    } catch {
      parsed = null
    }
  }
  if (!parsed || (parsed.protocol !== 'https:' && parsed.protocol !== 'http:')) {
    return { kind: 'goto', url: googleSearchUrl(input) }
  }
  // Một từ không dấu chấm ("kaggle") không phải địa chỉ mà là từ khóa: URL
  // tự thêm scheme vẫn phân tích được ("https://kaggle") nên phải loại riêng.
  if (!input.includes('://') && !parsed.hostname.includes('.')) {
    return { kind: 'goto', url: googleSearchUrl(input) }
  }
  if (!isAllowedHost(parsed.hostname)) return { kind: 'blocked', blocked: input.slice(0, 200) }
  parsed.protocol = 'https:'
  return { kind: 'goto', url: parsed.toString() }
}

export function googleSearchUrl(keywords: string): string {
  return `${GOOGLE_SEARCH}?q=${encodeURIComponent(`site:kaggle.com ${keywords.trim()}`)}`
}

/** Tiêu đề tab từ url: host + path rút gọn, để tab không hiện chuỗi dài. */
export function tabTitleFromUrl(url: string, fallback: string): string {
  try {
    const parsed = new URL(url)
    const path = parsed.pathname.replace(/\/+$/, '') || '/'
    return `${parsed.hostname.replace(/^www\./, '')}${path === '/' ? '' : path}`
  } catch {
    return fallback
  }
}

// ---------------------------------------------------------------- kết nối dùng chung
type Listener = (message: BrowserMessage) => void

const listeners = new Set<Listener>()
let socket: WebSocket | null = null
let pending: string[] = []
let connected = false
let retry = 0
let retryTimer: ReturnType<typeof setTimeout> | null = null
let lastStatus: BrowserStatus | null = null
let lastNote = ''

function emit(message: BrowserMessage) {
  for (const listener of [...listeners]) listener(message)
}

/**
 * Đóng cửa sổ (listener cuối cùng vừa gỡ): báo BE ẩn trình duyệt — screencast
 * dừng, Chromium và phiên đăng nhập Kaggle vẫn chạy nền — rồi đóng socket để
 * lần mở sau tạo viewer mới và BE bật lại screencast. Gửi qua WS vì socket đã
 * mở sẵn lúc unmount (router POST /api/browser/hide cũng đã mount, dùng cho
 * lệnh dừng/ẩn từ phía khác); với gateway cũ chưa có hide thì đây là no-op và
 * đóng socket chỉ còn nghĩa là hết viewer. Đóng socket chậm 150ms để lệnh hide
 * kịp lên đường.
 */
function hideAndClose() {
  if (socket && socket.readyState === WebSocket.OPEN && lastStatus?.open) {
    try {
      socket.send(JSON.stringify({ t: 'hide' }))
    } catch {
      /* socket vừa đóng: không còn gì để ẩn */
    }
  }
  const ws = socket
  if (!ws) return
  setTimeout(() => {
    if (socket === ws && listeners.size === 0) {
      try {
        ws.close()
      } catch {
        /* socket đã đóng */
      }
      socket = null
    }
  }, 150)
}

function flushPending() {
  if (!socket || socket.readyState !== WebSocket.OPEN) return
  for (const text of pending) socket.send(text)
  pending = []
}

export function ensureBrowserConnection() {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return
  if (retryTimer !== null) return
  const ws = new WebSocket(wsUrl('/api/browser/ws'))
  socket = ws
  ws.onopen = () => {
    retry = 0
    connected = true
    emit({ t: 'connected' })
    flushPending()
    if (listeners.size === 0) hideAndClose()
  }
  ws.onclose = (e) => {
    connected = false
    if (socket === ws) socket = null
    emit({ t: 'disconnected', code: e.code })
    // 4401 là hết phiên đăng nhập Kite: không tự nối lại.
    if (e.code === 4401 || listeners.size === 0) return
    retry = Math.min(retry + 1, 6)
    retryTimer = setTimeout(() => {
      retryTimer = null
      ensureBrowserConnection()
    }, 1000 * 2 ** (retry - 1))
  }
  ws.onmessage = (e) => {
    let m: { t?: string; [key: string]: unknown }
    try {
      m = JSON.parse(e.data)
    } catch {
      return
    }
    if (m.t === 'frame') {
      emit({ t: 'frame', w: Number(m.w) || BASE_VIEWPORT_WIDTH, h: Number(m.h) || BASE_VIEWPORT_HEIGHT, d: String(m.d ?? '') })
    } else if (m.t === 'note') {
      lastNote = String(m.s ?? '')
      emit({ t: 'note', s: lastNote })
    } else if (m.t === 'status') {
      lastStatus = m as unknown as BrowserStatus
      emit({ t: 'status', status: lastStatus })
    }
  }
}

/**
 * Đăng ký nhận tin từ trình duyệt Kite. Gỡ đăng ký (unmount) cũng là đóng cửa
 * sổ: khi không còn listener nào, FE gửi {t:'hide'} để BE ẩn trình duyệt đi
 * (Chromium + phiên còn chạy nền) rồi đóng socket; lần mở sau nối lại và BE
 * bật lại screencast. Trạng thái + ghi chú gần nhất được phát lại ngay cho
 * listener mới để mở lại trang là thấy đúng màn hình.
 */
export function subscribeBrowser(listener: Listener): () => void {
  listeners.add(listener)
  ensureBrowserConnection()
  if (lastStatus) listener({ t: 'status', status: lastStatus })
  if (lastNote) listener({ t: 'note', s: lastNote })
  if (connected) listener({ t: 'connected' })
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) hideAndClose()
  }
}

export function browserConnected(): boolean {
  return connected
}

/** Gửi một lệnh lên BE; đang nối thì xếp hàng chờ socket mở rồi gửi. */
export function sendBrowser(message: Record<string, unknown>): boolean {
  const text = JSON.stringify(message)
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(text)
    return true
  }
  ensureBrowserConnection()
  pending.push(text)
  return false
}

/** Mở notebook của worker Kaggle (POST đã có từ trước; dùng cho nút "Mở notebook"). */
export async function openWorkerBrowser(workerId: string): Promise<unknown> {
  return post(`/api/workers/${encodeURIComponent(workerId)}/browser`, {})
}

/**
 * "Quên đăng nhập": dừng Chromium và xóa phiên đăng nhập Kaggle đã lưu trên máy
 * Kite (POST /api/browser/forget, body {"confirm": true} — router yêu cầu xác
 * nhận, thiếu/sai thì 400; router đã mount trong create_app). Trang gọi sau
 * khi hỏi bằng confirm (xem KaggleScreen). Gọi lỗi thì trang báo lỗi, không
 * giả vờ đã xóa.
 */
export async function forgetBrowserLogin(): Promise<unknown> {
  return post('/api/browser/forget', { confirm: true })
}
