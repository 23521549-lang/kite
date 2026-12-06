// Shared state: who is signed in, and what Kite is doing now (the /api/ws events stream).
import { create } from 'zustand'
import { get, setCsrf, wsUrl, type Activity, type Me } from './api'
import { LOAD_ME_TIMEOUT_MS, loadMeWithRetryOutcome } from './authRetryLogic'

export { LOAD_ME_BACKOFF_MS, LOAD_ME_RETRIES, LOAD_ME_TIMEOUT_MS, loadMeWithRetry } from './authRetryLogic'

export type LiveEvent = { file: string; record: Record<string, any>; at: number }

type State = {
  me: Me | null | undefined // undefined: not known yet
  /** loadMe hết lượt thử lại vì máy chủ không trả lời được (5xx/rớt
   * kết nối/hết hạn chờ): phiên có thể vẫn còn, App hiện thẻ lỗi kết
   * nối + nút thử lại thay vì form đăng nhập (Pha 3 Việc 4). */
  meLoadFailed: boolean
  setMe: (me: Me | null) => void
  connected: boolean
  gatewayUp: boolean | null
  status: Record<string, any> | null
  activity: Activity[]
  events: LiveEvent[]
}

export const useKite = create<State>((set) => ({
  me: undefined,
  meLoadFailed: false,
  setMe: (me) => {
    setCsrf(me?.csrf ?? '')
    set({ me, meLoadFailed: false })
  },
  connected: false,
  gatewayUp: null,
  status: null,
  activity: [],
  events: [],
}))

let loadMeRun = 0

export async function loadMe(): Promise<void> {
  const run = ++loadMeRun
  const { me, retryableExhausted } = await loadMeWithRetryOutcome(
    () => get<Me>('/api/auth/me', AbortSignal.timeout(LOAD_ME_TIMEOUT_MS)),
    (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  )
  // A newer loadMe started while this one was retrying (e.g. the owner just
  // logged in): its result is fresher, so this stale one must not overwrite it.
  if (run !== loadMeRun) return
  useKite.getState().setMe(me)
  if (me === null && retryableExhausted) useKite.setState({ meLoadFailed: true })
}

/** Nút thử lại ở thẻ lỗi kết nối cổng đăng nhập: về trạng thái đang
 * kiểm tra (skeleton) rồi loadMe lại — không tải lại cả trang. */
export function retryLoadMe(): void {
  useKite.setState({ me: undefined, meLoadFailed: false })
  void loadMe()
}

let socket: WebSocket | null = null
let retry = 0
let stopped = true

export function startLive() {
  if (!stopped) return
  stopped = false
  open()
}

export function stopLive() {
  stopped = true
  socket?.close()
  socket = null
  useKite.setState({ connected: false })
}

function open() {
  if (stopped) return
  const ws = new WebSocket(wsUrl('/api/ws'))
  socket = ws
  ws.onopen = () => {
    retry = 0
    useKite.setState({ connected: true })
  }
  ws.onmessage = (e) => {
    let msg: any
    try {
      msg = JSON.parse(e.data)
    } catch {
      return
    }
    if (msg.t === 'status') useKite.setState({ gatewayUp: !!msg.gateway_up, status: msg.status ?? null })
    else if (msg.t === 'tasks') useKite.setState({ activity: msg.tasks ?? [] })
    else if (msg.t === 'event') {
      const item: LiveEvent = { file: msg.file, record: msg.record ?? {}, at: Date.now() }
      useKite.setState((s) => ({ events: [item, ...s.events].slice(0, 300) }))
    }
  }
  ws.onclose = (e) => {
    useKite.setState({ connected: false })
    if (socket === ws) socket = null
    if (stopped) return
    if (e.code === 4401) {
      loadMe()
      return
    }
    retry = Math.min(retry + 1, 6)
    setTimeout(open, 1000 * 2 ** (retry - 1))
  }
}
