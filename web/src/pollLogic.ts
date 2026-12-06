// Pure poll/concurrency logic behind the page polls and busy buttons
// (Việc 4 vòng 3, lane UNIT U6). Nothing here imports React or the DOM at
// runtime: timers and clocks are injected, so web/tests can drive every
// race deterministically with node --test. util.ts (useLoad), Overview.tsx
// (cards coalescing) and the busy buttons wire these primitives in; the
// behaviour contracts live here and are locked by
// web/tests/loading-poll-busy.test.ts.

/**
 * Chữ ký của trạng thái gateway qua WS (/api/ws, store.status): chỉ gồm các
 * trường quyết định thẻ worker / cảnh văn phòng (worker nào đang nạp, sống,
 * bận, đang chạy mấy việc, đang dừng, model đang nạp, số khe, yêu cầu dừng)
 * cộng cờ gateway lên/xuống. Cố ý bỏ `seconds_since_heartbeat` — gateway tính
 * lại mỗi lần gọi /status nên payload WS đổi mỗi ~2 giây dù không có gì thật
 * sự đổi; so nguyên payload sẽ tải lại trang liên tục. Trang Worker và Tổng
 * quan so chữ ký này để tải lại dữ liệu REST ngay khi trạng thái thật đổi,
 * thay vì poll dày; poll chậm còn lại chỉ là lưới an toàn cho số liệu không
 * nằm trong status (chi tiêu sổ cái, cấu hình sửa ngoài giao diện).
 */
export function gatewayStatusSignature(status: Record<string, any> | null | undefined, gatewayUp: boolean | null): string {
  if (!status) return gatewayUp ? 'up' : 'down'
  const workers = Array.isArray(status.workers) ? status.workers : []
  const parts = workers
    .map((w: Record<string, any>) =>
      [
        String(w?.worker_id ?? ''),
        w?.alive ? 1 : 0,
        w?.busy ? 1 : 0,
        w?.running ?? '',
        w?.draining ? 1 : 0,
        String(w?.loaded_model ?? ''),
        w?.slots ?? '',
        w?.stop_requested ? 1 : 0,
      ].join(':'),
    )
    .sort()
  return `${gatewayUp ? 1 : 0}#${parts.join('|')}`
}

/**
 * Single-flight runner for poll reloads (UNIT U6).
 *
 * `run()` while a run is in flight does NOT start a parallel call: it marks
 * one trailing rerun and returns the in-flight promise, which settles only
 * after the trailing rerun finishes. So a WS event landing mid-fetch (or a
 * poll tick overlapping a slow fetch) produces exactly one extra sequential
 * request — never two concurrent ones, and never a stale slow response
 * overwriting fresher data (responses apply in start order because runs
 * never overlap). A burst of calls during one flight collapses into the
 * single trailing rerun. If `fn` rejects, the rejection reaches every
 * waiter, the trailing rerun is dropped, and the next `run()` starts fresh
 * (the guard never wedges shut). useLoad's fetch step catches its own
 * errors, so in practice the trailing rerun always happens.
 */
export function createSingleFlight(fn: () => Promise<void>): { run: () => Promise<void>; inFlight: () => boolean } {
  let inflight: Promise<void> | null = null
  let queued = false
  const run = (): Promise<void> => {
    if (inflight) {
      queued = true
      return inflight
    }
    inflight = (async () => {
      try {
        do {
          queued = false
          await fn()
        } while (queued)
      } finally {
        inflight = null
        queued = false
      }
    })()
    return inflight
  }
  return { run, inFlight: () => inflight !== null }
}

/**
 * Minimum-gap coalescer for the Overview cards fetch (V4-10, UNIT U6).
 *
 * `request()` (WS-driven refresh) fetches immediately when the last fetch
 * started at least `minGapMs` ago; otherwise it schedules ONE catch-up
 * fetch at the min-gap mark — further requests while that catch-up is
 * pending collapse into it. `fetchNow()` (the poll tick) fetches at once
 * and cancels any pending catch-up, because this fetch already satisfies
 * it; without the cancel, the catch-up would fire <minGap after the tick.
 * Creation counts as a fetch start: Overview's initial cards load fires at
 * mount, so a WS event 100ms later waits for the 3s mark instead of
 * duplicating the load that just started. `dispose()` cancels the pending
 * catch-up (unmount). Together with useLoad's single-flight, two cards
 * requests can neither start <minGap apart nor overlap in flight.
 */
export function createMinGapCoalescer(opts: {
  minGapMs: number
  onFetch: () => void
  now?: () => number
  setTimer?: (cb: () => void, ms: number) => unknown
  clearTimer?: (id: unknown) => void
}): { request: () => void; fetchNow: () => void; dispose: () => void; lastFetchAt: () => number } {
  const now = opts.now ?? Date.now
  const setTimer = opts.setTimer ?? ((cb: () => void, ms: number) => setTimeout(cb, ms))
  const clearTimer = opts.clearTimer ?? ((id: unknown) => clearTimeout(id as ReturnType<typeof setTimeout>))
  let lastFetchAt = now()
  let timer: unknown = null
  const cancelPending = () => {
    if (timer !== null) {
      clearTimer(timer)
      timer = null
    }
  }
  const fetchNow = () => {
    cancelPending()
    lastFetchAt = now()
    opts.onFetch()
  }
  const request = () => {
    const wait = opts.minGapMs - (now() - lastFetchAt)
    if (wait <= 0) {
      fetchNow()
      return
    }
    if (timer !== null) return
    timer = setTimer(() => {
      timer = null
      fetchNow()
    }, wait)
  }
  return { request, fetchNow, dispose: cancelPending, lastFetchAt: () => lastFetchAt }
}

/**
 * Busy guard for submit/confirm actions (chuẩn nút busy V4-10, UNIT U6).
 *
 * `tryRun(fn)` runs `fn` only when no action is already running: a fast
 * second activation (double-click, double-Enter, a form's implicit
 * submission racing the button) returns `false` synchronously without
 * running anything, instead of relying on the disabled attribute landing
 * after a re-render. The busy flag clears in a `finally`, so a failed
 * action always re-enables the button; the error itself propagates to the
 * caller (which surfaces it via attempt()/toast). Components mirror the
 * flag into React state for the disabled + busy-label + aria-busy render;
 * this guard is the synchronous source of truth behind it.
 */
export function createBusyGuard(): { tryRun: (fn: () => Promise<unknown> | unknown) => Promise<boolean>; isBusy: () => boolean } {
  let busy = false
  const tryRun = async (fn: () => Promise<unknown> | unknown): Promise<boolean> => {
    if (busy) return false
    busy = true
    try {
      await fn()
      return true
    } finally {
      busy = false
    }
  }
  return { tryRun, isBusy: () => busy }
}
