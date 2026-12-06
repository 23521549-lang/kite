// Hook polling đăng nhập Meta (Muse) cho hộp hướng dẫn trong form Meta.
//
// Luồng: bấm "Đăng nhập Meta" → kiểm health (đã đăng nhập thì dừng) →
// POST login ngay (máy chủ tự bootstrap key+config+khởi động sidecar ở
// lần đầu — contract V3-2; FE không gọi sidecar/start trước login vì
// trên máy trống start ăn 409 "chưa có worker") → poll gộp GET login +
// GET health mỗi 3 giây tới khi health xác nhận đã đăng nhập (mở khóa
// Thử kết nối/Tạo worker qua onLoggedInChange). Trong lúc poll, health
// vẫn chưa nối được thì thử sidecar/start một lần mỗi đợt (best-effort).
//
// Mã thiết bị: máy chủ xoay mã mỗi 60 giây và một phiên tối đa 300 giây
// (muse_sidecar.py) nhưng không trả mốc hết hạn — hook đếm ngược từ lúc mã
// lần đầu xuất hiện; hết cửa sổ thì pha code_expired và poll tiếp tới khi
// mã mới về. Lượt hỏng (state=failed): tự lấy mã mới trong ngân sách
// META_AUTO_RESTART_BUDGET lần liên tiếp (ngân sách đặt lại khi có mã mới),
// hết ngân sách thì dừng ở lỗi kèm lý do thật chờ người dùng bấm Lấy mã mới.
//
// Lỗi mạng/máy chủ trong lúc poll không giết vòng poll: giãn nhịp dần
// (3s→15s), hiện lý do thật, giữ mã đang có, tự hồi phục khi máy chủ trả
// lời lại. Mọi quyết định thuần nằm ở metaLoginLogic.ts (có test riêng).
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  META_DEVICE_URL,
  getMetaHealth,
  getMetaLoginState,
  startMetaLogin,
  startMetaSidecar,
  type MuseHealth,
  type MuseLoginState,
} from './Workers.api'
import {
  codeExpiryFromState,
  codeFromSnapshot,
  codeSecondsLeft,
  failedLoginAction,
  makeMetaError,
  metaErrorFromThrown,
  metaErrorMessage,
  nextPollDelayMs,
  phaseFromSnapshot,
  pollSidecarStartAction,
  sameCodeNotice,
  shouldClearNoticeOnCodeChange,
  type MetaLoginError,
  type MetaLoginPhase,
  type MetaLoginView,
} from './metaLoginLogic'

export type { MetaLoginPhase, MetaLoginView }

export type UseMetaLogin = MetaLoginView & {
  /** Bấm "Đăng nhập Meta" / "Thử lại": health → login (máy chủ tự khởi động sidecar) → poll. */
  startLogin: () => void
  /** Bấm "Lấy mã mới": chạy lại login; máy chủ trả lại đúng mã đang hiện thì giải thích mã tự xoay. */
  refreshCode: () => void
}

type Snapshot = {
  login: MuseLoginState | null
  health: MuseHealth | null
  code: string | null
  codeIssuedAt: number | null
  serverExpiry: number | null
  email: string | null
  active: boolean
}

/** Lỗi của một lượt đăng nhập hỏng: detail máy chủ là đuôi log của sidecar
 * (có thể không phân loại được) — vẫn hiện nguyên văn sau câu dẫn hành động. */
function failedLoginError(detail: string): MetaLoginError {
  const classified = makeMetaError(detail)
  if (classified.kind !== 'unknown') return classified
  return { kind: 'login_failed', detail: classified.detail, message: metaErrorMessage('login_failed', detail) }
}

const INITIAL: Snapshot = {
  login: null,
  health: null,
  code: null,
  codeIssuedAt: null,
  serverExpiry: null,
  email: null,
  active: false,
}

export function useMetaLogin(onLoggedInChange?: (loggedIn: boolean) => void): UseMetaLogin {
  const [snap, setSnap] = useState<Snapshot>(INITIAL)
  const [error, setError] = useState<MetaLoginError | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [checking, setChecking] = useState(true)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const aliveRef = useRef(true)
  const snapRef = useRef(INITIAL)
  const pollTimerRef = useRef<number | null>(null)
  const consecutiveErrorsRef = useRef(0)
  const autoRestartsRef = useRef(0)
  // Đã thử sidecar/start trong đợt health-chưa-nối-được hiện tại chưa
  // (đặt lại khi health nối lại được) — xem pollSidecarStartAction.
  const startAttemptedRef = useRef(false)
  const busyRef = useRef(false)
  const onLoggedInRef = useRef(onLoggedInChange)
  onLoggedInRef.current = onLoggedInChange

  const applySnap = useCallback((next: Snapshot) => {
    snapRef.current = next
    if (aliveRef.current) setSnap(next)
  }, [])

  /** Gộp một cặp (login, health) mới vào snapshot; trả snapshot sau gộp. */
  const mergeSnapshot = useCallback(
    (login: MuseLoginState | null, health: MuseHealth | null): Snapshot => {
      const prev = snapRef.current
      const now = Date.now()
      const code = codeFromSnapshot(login ?? prev.login, prev.code)
      const codeChanged = code !== prev.code
      if (code && codeChanged) autoRestartsRef.current = 0
      // Mã mới về: ghi chú của mã cũ (vd "sidecar sẽ tự cấp mã mới…") hết
      // giá trị — xóa để không chồng lên đếm ngược của mã mới.
      if (shouldClearNoticeOnCodeChange(prev.code, code)) setNotice(null)
      const next: Snapshot = {
        login: login ?? prev.login,
        health: health ?? prev.health,
        code,
        codeIssuedAt: code ? (codeChanged ? now : (prev.codeIssuedAt ?? now)) : null,
        serverExpiry: code && login ? codeExpiryFromState(login, now) : code ? prev.serverExpiry : null,
        email: health?.email ?? prev.email,
        active: prev.active,
      }
      applySnap(next)
      if (health) onLoggedInRef.current?.(health.logged_in)
      return next
    },
    [applySnap],
  )

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }, [])

  const schedulePoll = useCallback(
    (delayMs: number) => {
      stopPolling()
      pollTimerRef.current = window.setTimeout(() => {
        pollTimerRef.current = null
        void pollTickRef.current()
      }, delayMs)
    },
    [stopPolling],
  )

  const pollTick = useCallback(async () => {
    if (!aliveRef.current) return
    const [loginRes, healthRes] = await Promise.allSettled([getMetaLoginState(), getMetaHealth()])
    if (!aliveRef.current) return

    const login = loginRes.status === 'fulfilled' ? loginRes.value : null
    const health = healthRes.status === 'fulfilled' ? healthRes.value : null

    if (!login && !health) {
      // Cả hai route cùng lỗi: giữ mã/trạng thái đang có, hiện lý do thật,
      // giãn nhịp và poll tiếp — không để form kẹt vì một lần rớt mạng.
      consecutiveErrorsRef.current += 1
      const thrown = loginRes.status === 'rejected' ? loginRes.reason : healthRes.status === 'rejected' ? healthRes.reason : null
      setError(metaErrorFromThrown(thrown))
      schedulePoll(nextPollDelayMs(consecutiveErrorsRef.current))
      return
    }
    consecutiveErrorsRef.current = 0
    setError(null)

    const merged = mergeSnapshot(login, health)

    if (merged.health?.logged_in) {
      setNotice(null)
      stopPolling()
      return
    }

    // Health vẫn chưa nối được sau khi login đã chạy (vd sidecar chết
    // giữa lượt): thử khởi động sidecar một lần cho đợt này, best-effort
    // — lỗi start không hiện thành lỗi login, poll tiếp sẽ báo trạng
    // thái thật qua health.
    if (health?.reachable) {
      startAttemptedRef.current = false
    } else if (pollSidecarStartAction(health, startAttemptedRef.current) === 'attempt') {
      startAttemptedRef.current = true
      void startMetaSidecar().catch(() => undefined)
    }

    if (merged.login?.state === 'failed') {
      const failure = failedLoginError(merged.login.detail ?? '')
      if (failedLoginAction(autoRestartsRef.current) === 'auto_restart') {
        autoRestartsRef.current += 1
        // Nội dung ghi chú không hiện nguyên văn: WorkerForm suy câu hiện
        // từ secondsLeft qua t() — ở đây chỉ cần dấu "đang lấy mã mới".
        setNotice('auto-restart')
        try {
          const restarted = await startMetaLogin()
          if (!aliveRef.current) return
          mergeSnapshot(restarted, null)
          schedulePoll(nextPollDelayMs(0))
          return
        } catch (e) {
          if (!aliveRef.current) return
          setError(metaErrorFromThrown(e))
          setNotice(null)
          return // chờ người dùng bấm Lấy mã mới/Thử lại
        }
      }
      setError(failure)
      setNotice(null)
      return // hết ngân sách tự thử lại: chờ người dùng
    }

    if (merged.login?.state === 'done' && !merged.health?.logged_in) {
      // Sidecar báo login xong nhưng health chưa xác nhận: poll tiếp (health
      // là nguồn sự thật để mở khóa), không kết luận sớm.
      schedulePoll(2_000)
      return
    }

    schedulePoll(nextPollDelayMs(0))
  }, [mergeSnapshot, schedulePoll, stopPolling])

  const pollTickRef = useRef(pollTick)
  pollTickRef.current = pollTick

  /** health → login → poll. POST login tự bootstrap sidecar ở lần đầu
   * (contract V3-2) nên không có bước start chặn trước login; lỗi của
   * bước nào hiện lý do thật của bước đó. */
  const runLoginFlow = useCallback(
    async (opts: { manualRefresh: boolean }) => {
      if (busyRef.current) return
      if (snapRef.current.health?.logged_in) return
      busyRef.current = true
      setBusy(true)
      setError(null)
      setNotice(null)
      if (opts.manualRefresh) autoRestartsRef.current = 0
      try {
        let health: MuseHealth
        try {
          health = await getMetaHealth()
        } catch (e) {
          if (!aliveRef.current) return
          setError(metaErrorFromThrown(e))
          return
        }
        if (!aliveRef.current) return
        mergeSnapshot(null, health)
        if (health.logged_in) return

        // Không gọi sidecar/start trước login: trên máy trống start ăn
        // 409 "chưa có worker Muse" trong khi POST login tự mint key +
        // ghi config + khởi động sidecar (contract V3-2). Health chưa
        // nối được ở bước này là trạng thái trống bình thường.
        const codeBefore = snapRef.current.code
        let login: MuseLoginState
        try {
          login = await startMetaLogin()
        } catch (e) {
          if (!aliveRef.current) return
          setError(metaErrorFromThrown(e))
          return
        }
        if (!aliveRef.current) return
        const merged = mergeSnapshot(login, null)
        applySnap({ ...merged, active: true })

        if (opts.manualRefresh && merged.code && merged.code === codeBefore && login.state === 'code_ready') {
          const left = codeSecondsLeft(merged.codeIssuedAt, merged.serverExpiry, Date.now())
          setNotice(sameCodeNotice(left))
        }
        if (login.state === 'failed') {
          setError(failedLoginError(login.detail ?? ''))
          return
        }
        schedulePoll(nextPollDelayMs(0))
      } finally {
        busyRef.current = false
        if (aliveRef.current) setBusy(false)
      }
    },
    [applySnap, mergeSnapshot, schedulePoll],
  )

  const startLogin = useCallback(() => void runLoginFlow({ manualRefresh: false }), [runLoginFlow])
  const refreshCode = useCallback(() => void runLoginFlow({ manualRefresh: true }), [runLoginFlow])

  // Mở form: đọc trạng thái sẵn có. Lượt đang chạy → hiện mã của lượt đó và
  // poll tiếp; lượt đã hỏng → hiện lý do + nút Lấy mã mới (không tự chạy lại
  // khi người dùng chưa bấm gì); đã đăng nhập → mở khóa ngay.
  useEffect(() => {
    aliveRef.current = true
    const boot = async () => {
      const [loginRes, healthRes] = await Promise.allSettled([getMetaLoginState(), getMetaHealth()])
      if (!aliveRef.current) return
      setChecking(false)
      const login = loginRes.status === 'fulfilled' ? loginRes.value : null
      const health = healthRes.status === 'fulfilled' ? healthRes.value : null
      if (!login && !health) {
        const thrown = loginRes.status === 'rejected' ? loginRes.reason : healthRes.status === 'rejected' ? healthRes.reason : null
        setError(metaErrorFromThrown(thrown))
        return
      }
      const merged = mergeSnapshot(login, health)
      if (merged.health?.logged_in) return
      if (healthRes.status === 'rejected') {
        // Login trả lời được nhưng health lỗi: vẫn hiện lý do thật thay vì
        // để hộp trông như chưa có chuyện gì (bấm Thử lại sẽ kiểm lại).
        setError(metaErrorFromThrown(healthRes.reason))
        return
      }
      if (merged.login?.state === 'failed') {
        setError(failedLoginError(merged.login.detail ?? ''))
        return
      }
      if (merged.login?.state === 'waiting' || merged.login?.state === 'code_ready' || merged.login?.state === 'done') {
        applySnap({ ...merged, active: true })
        schedulePoll(nextPollDelayMs(0))
      }
    }
    void boot()
    return () => {
      aliveRef.current = false
      stopPolling()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Đồng hồ 1 giây cho đếm ngược — chỉ chạy khi có mã đang hiển thị.
  const hasCode = snap.code !== null && !snap.health?.logged_in
  useEffect(() => {
    if (!hasCode) return
    setNowMs(Date.now())
    const id = window.setInterval(() => setNowMs(Date.now()), 1_000)
    return () => window.clearInterval(id)
  }, [hasCode, snap.code])

  const loggedIn = snap.health?.logged_in ?? false
  const secondsLeft = snap.code ? codeSecondsLeft(snap.codeIssuedAt, snap.serverExpiry, nowMs) : null
  const phase: MetaLoginPhase = checking
    ? 'checking'
    : busy
      ? 'checking'
      : error && !snap.active
        ? 'error'
        : error && snap.login?.state === 'failed'
          ? 'error'
          : phaseFromSnapshot({
              login: snap.login,
              health: snap.health,
              code: snap.code,
              secondsLeft,
              active: snap.active,
            })

  return {
    phase: loggedIn ? 'logged_in' : phase,
    code: snap.code,
    loginUrl: snap.login?.login_url || META_DEVICE_URL,
    email: snap.email,
    loggedIn,
    secondsLeft,
    error,
    notice,
    busy,
    startLogin,
    refreshCode,
  }
}
