import { useEffect, useState } from 'react'
import { scheduleIdle, type IdleEnv } from './loadingLogic'

function windowIdleEnv(): IdleEnv {
  const w = window as Window & {
    requestIdleCallback?: (cb: () => void, opts: { timeout: number }) => number
    cancelIdleCallback?: (id: number) => void
  }
  return {
    requestIdleCallback: w.requestIdleCallback?.bind(w),
    cancelIdleCallback: w.cancelIdleCallback?.bind(w),
    setTimeout: (cb, ms) => window.setTimeout(cb, ms),
    clearTimeout: (id) => window.clearTimeout(id),
  }
}

/**
 * Run `cb` when the browser is idle (bounded by `timeoutMs`), returning a
 * cancel function for effect cleanup. The scheduling contract — fires at
 * most once, cancel before firing means never, timer fallback without
 * requestIdleCallback — lives in loadingLogic.scheduleIdle and is locked
 * by web/tests/loading-poll-busy.test.ts.
 */
export function afterIdle(cb: () => void, timeoutMs = 1200): () => void {
  return scheduleIdle(cb, timeoutMs, windowIdleEnv())
}

/**
 * True once the browser is idle after mount (V4-6).
 *
 * Heavy 3D scenes mount only then: page text and data paint first, and the
 * three.js chunk (~140KB gzip) stays off the critical path instead of
 * competing with the page's own chunk and API calls on a slow link. The
 * timeout caps the wait so the scene still appears promptly on a busy
 * page; browsers without requestIdleCallback fall back to a short timer.
 * Unmounting before idle cancels the callback, so the scene never mounts
 * into a dead tree.
 */
export function useIdleReady(timeoutMs = 1200): boolean {
  const [ready, setReady] = useState(false)
  useEffect(() => afterIdle(() => setReady(true), timeoutMs), [timeoutMs])
  return ready
}
