// Unit tests for the loading/poll/busy logic (lane UNIT U6, Pha 4 vòng 3):
// skeleton variants, busy-button guard, poll single-flight + WS coalescing,
// idle scheduling, and the login session hint.
//
// Run: `node --test web/tests/loading-poll-busy.test.ts` from the worktree
// root (Node >= 22; pollLogic.ts / loadingLogic.ts import nothing at
// runtime, so Node's native type-stripping loads them directly — same
// pattern as chat-ready.test.ts).
//
// The pure-logic suites attack the exact failure modes of the lane scope:
// an unknown skeleton variant must fall back safely, a double-click must run
// one action, a WS event landing mid-fetch must not duplicate the request,
// the idle callback must fire once and die on unmount, and the session hint
// must pick the right Login chunk decision. The source-lock suites pin the
// wiring (poll periods, visibility pause, aria-busy standard, grep Loader=0)
// so a later edit cannot silently undo the fix.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  gatewayStatusSignature,
  createSingleFlight,
  createMinGapCoalescer,
  createBusyGuard,
} from '../src/pollLogic.ts'
import {
  LOADING_VARIANTS,
  resolveLoadingVariant,
  clampSkeletonRows,
  clampSkeletonHeight,
  skeletonLabelText,
  isLoadingError,
  loadingErrorText,
  loadingRetryVisible,
  shouldPreloadLogin,
  sessionHintWrite,
  scheduleIdle,
  IDLE_FALLBACK_MS,
  type IdleEnv,
} from '../src/loadingLogic.ts'

const SRC = fileURLToPath(new URL('../src/', import.meta.url))
const read = (rel: string) => readFileSync(join(SRC, rel), 'utf8')

function allSrcFiles(dir: string): string[] {
  const out: string[] = []
  for (const name of readdirSync(dir)) {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) out.push(...allSrcFiles(p))
    else if (/\.(ts|tsx|css)$/.test(name)) out.push(p)
  }
  return out
}

// ---------------------------------------------------------------- skeleton

describe('skeleton — variant lạ fallback an toàn', () => {
  it('7 variant hợp lệ giữ nguyên', () => {
    for (const v of LOADING_VARIANTS) assert.equal(resolveLoadingVariant(v), v)
    assert.deepEqual([...LOADING_VARIANTS], ['lines', 'table', 'cards', 'detail', 'form', 'block', 'page'])
  })

  it('variant lạ / sai kiểu / null → lines, không sập', () => {
    for (const bad of ['spinner', 'TABLE', '', ' table', null, undefined, 42, {}, [], true]) {
      assert.equal(resolveLoadingVariant(bad), 'lines', `variant ${String(bad)}`)
    }
  })

  it('rows: kẹp [1,24], số lẻ làm tròn xuống, NaN/thiếu → 3', () => {
    assert.equal(clampSkeletonRows(3), 3)
    assert.equal(clampSkeletonRows(6), 6)
    assert.equal(clampSkeletonRows(0), 1)
    assert.equal(clampSkeletonRows(-5), 1)
    assert.equal(clampSkeletonRows(100000), 24)
    assert.equal(clampSkeletonRows(2.9), 2)
    assert.equal(clampSkeletonRows(Number.NaN), 3)
    assert.equal(clampSkeletonRows(Number.POSITIVE_INFINITY), 3)
    assert.equal(clampSkeletonRows(undefined), 3)
    assert.equal(clampSkeletonRows('4'), 3)
  })

  it('height: dương giữ nguyên (trần 2000), âm/0/NaN → 220', () => {
    assert.equal(clampSkeletonHeight(120), 120)
    assert.equal(clampSkeletonHeight(500), 500)
    assert.equal(clampSkeletonHeight(99999), 2000)
    assert.equal(clampSkeletonHeight(0), 220)
    assert.equal(clampSkeletonHeight(-10), 220)
    assert.equal(clampSkeletonHeight(Number.NaN), 220)
    assert.equal(clampSkeletonHeight(undefined), 220)
  })

  it('label rỗng/toàn khoảng trắng → không chữ, aria rơi về nhãn mặc định', () => {
    assert.equal(skeletonLabelText('Đang tạo bản đồ code…'), 'Đang tạo bản đồ code…')
    assert.equal(skeletonLabelText(''), null)
    assert.equal(skeletonLabelText('   '), null)
    assert.equal(skeletonLabelText(null), null)
    assert.equal(skeletonLabelText(undefined), null)
  })

  it("error='': vẫn là trạng thái lỗi (không skeleton vô hạn), chữ lỗi rỗng → null", () => {
    assert.equal(isLoadingError('boom'), true)
    assert.equal(isLoadingError(''), true)
    assert.equal(isLoadingError(null), false)
    assert.equal(isLoadingError(undefined), false)
    assert.equal(loadingErrorText('boom'), 'boom')
    assert.equal(loadingErrorText(''), null)
    assert.equal(loadingErrorText('  '), null)
    assert.equal(loadingErrorText(null), null)
  })

  it('nút thử lại trong thẻ lỗi: chỉ khi lỗi + có đường nạp lại (Pha 3 Việc 4)', () => {
    assert.equal(loadingRetryVisible('boom', true), true)
    assert.equal(loadingRetryVisible('', true), true)
    assert.equal(loadingRetryVisible('boom', false), false)
    assert.equal(loadingRetryVisible(null, true), false)
    assert.equal(loadingRetryVisible(undefined, true), false)
  })
})

// ------------------------------------------------------------ session hint

describe('session hint kite-had-session — chọn chunk Login', () => {
  it('có hint → không nạp Login; không hint → nạp song song loadMe', () => {
    assert.equal(shouldPreloadLogin('1', false), false)
    assert.equal(shouldPreloadLogin(null, false), true)
    assert.equal(shouldPreloadLogin('', false), true)
    assert.equal(shouldPreloadLogin(undefined, false), true)
  })

  it('storage hỏng → luôn nạp (an toàn: form hiện ngay khi biết chưa đăng nhập)', () => {
    assert.equal(shouldPreloadLogin('1', true), true)
    assert.equal(shouldPreloadLogin(null, true), true)
  })

  it('chỉ ghi hint khi đã biết chắc trạng thái đăng nhập', () => {
    assert.equal(sessionHintWrite(undefined), 'none')
    assert.equal(sessionHintWrite(null), 'remove')
    assert.equal(sessionHintWrite({ username: 'han' }), 'set')
  })
})

// -------------------------------------------------------------------- idle

function fakeIdleEnv(withIdle: boolean) {
  let idleCb: (() => void) | null = null
  let idleOpts: { timeout: number } | null = null
  let cancelledIdle = 0
  const timers = new Map<number, { cb: () => void; ms: number }>()
  let nextId = 1
  const env: IdleEnv = {
    setTimeout: (cb, ms) => {
      const id = nextId++
      timers.set(id, { cb, ms })
      return id
    },
    clearTimeout: (id) => {
      timers.delete(id)
    },
  }
  if (withIdle) {
    env.requestIdleCallback = (cb, opts) => {
      idleCb = cb
      idleOpts = opts
      return 77
    }
    env.cancelIdleCallback = () => {
      cancelledIdle++
      idleCb = null
    }
  }
  return {
    env,
    runIdle: () => idleCb?.(),
    idleOpts: () => idleOpts,
    cancelledIdle: () => cancelledIdle,
    fireTimers: () => {
      const due = [...timers.values()]
      timers.clear()
      for (const t of due) t.cb()
    },
    timerDelays: () => [...timers.values()].map((t) => t.ms),
  }
}

describe('idle — callback chạy 1 lần, hủy khi unmount', () => {
  it('requestIdleCallback: chạy đúng 1 lần, nhận timeout truyền vào', () => {
    const f = fakeIdleEnv(true)
    let calls = 0
    scheduleIdle(() => calls++, 1200, f.env)
    assert.deepEqual(f.idleOpts(), { timeout: 1200 })
    f.runIdle()
    f.runIdle()
    assert.equal(calls, 1)
  })

  it('hủy trước khi idle → callback không bao giờ chạy (unmount)', () => {
    const f = fakeIdleEnv(true)
    let calls = 0
    const cancel = scheduleIdle(() => calls++, 1200, f.env)
    cancel()
    assert.equal(f.cancelledIdle(), 1)
    f.runIdle()
    assert.equal(calls, 0)
  })

  it('không có requestIdleCallback → fallback timer 250ms, hủy được', () => {
    const f = fakeIdleEnv(false)
    let calls = 0
    const cancel = scheduleIdle(() => calls++, 1200, f.env)
    assert.deepEqual(f.timerDelays(), [IDLE_FALLBACK_MS])
    assert.equal(IDLE_FALLBACK_MS, 250)
    cancel()
    f.fireTimers()
    assert.equal(calls, 0)
  })

  it('fallback: timer bắn → chạy 1 lần; hủy sau khi chạy không lỗi', () => {
    const f = fakeIdleEnv(false)
    let calls = 0
    const cancel = scheduleIdle(() => calls++, 1200, f.env)
    f.fireTimers()
    f.fireTimers()
    assert.equal(calls, 1)
    cancel()
    cancel()
    assert.equal(calls, 1)
  })

  it('hai lần schedule độc lập: hủy cái này không giết cái kia', () => {
    const f = fakeIdleEnv(false)
    let a = 0
    let b = 0
    const cancelA = scheduleIdle(() => a++, 1200, f.env)
    scheduleIdle(() => b++, 1200, f.env)
    cancelA()
    f.fireTimers()
    assert.equal(a, 0)
    assert.equal(b, 1)
  })
})

// --------------------------------------------------------------- signature

describe('gatewayStatusSignature — chỉ đổi khi trạng thái thật đổi', () => {
  const status = (workers: unknown[], extra: Record<string, unknown> = {}) => ({ workers, ...extra })
  const w = (id: string, over: Record<string, unknown> = {}) => ({
    worker_id: id,
    alive: true,
    busy: false,
    running: 0,
    draining: false,
    loaded_model: 'qwen',
    slots: 2,
    stop_requested: false,
    ...over,
  })

  it('heartbeat đổi mỗi nhịp WS không làm đổi chữ ký (không reload liên tục)', () => {
    const a = gatewayStatusSignature(status([w('a')], { seconds_since_heartbeat: 1 }), true)
    const b = gatewayStatusSignature(status([w('a')], { seconds_since_heartbeat: 99 }), true)
    assert.equal(a, b)
  })

  it('thứ tự worker đảo → chữ ký giữ nguyên', () => {
    const a = gatewayStatusSignature(status([w('a'), w('b')]), true)
    const b = gatewayStatusSignature(status([w('b'), w('a')]), true)
    assert.equal(a, b)
  })

  it('busy/alive/model/gateway đổi → chữ ký đổi (reload đúng lúc)', () => {
    const base = gatewayStatusSignature(status([w('a')]), true)
    assert.notEqual(gatewayStatusSignature(status([w('a', { busy: true })]), true), base)
    assert.notEqual(gatewayStatusSignature(status([w('a', { alive: false })]), true), base)
    assert.notEqual(gatewayStatusSignature(status([w('a', { loaded_model: 'gemma' })]), true), base)
    assert.notEqual(gatewayStatusSignature(status([w('a')]), false), base)
    assert.notEqual(gatewayStatusSignature(status([w('a'), w('b')]), true), base)
  })

  it('status null/méo → chữ ký ổn định, không sập', () => {
    assert.equal(gatewayStatusSignature(null, true), 'up')
    assert.equal(gatewayStatusSignature(null, false), 'down')
    assert.equal(gatewayStatusSignature(undefined, null), 'down')
    assert.equal(
      gatewayStatusSignature({ workers: 'nope' } as never, true),
      gatewayStatusSignature({ workers: [] }, true),
    )
    assert.equal(
      gatewayStatusSignature(status([null, undefined, {}]), true),
      gatewayStatusSignature(status([null, undefined, {}]), true),
    )
  })

  it('running 0 khác running thiếu (0 là số thật, thiếu là chưa biết)', () => {
    const withZero = gatewayStatusSignature(status([w('a', { running: 0 })]), true)
    const missing = gatewayStatusSignature(status([{ worker_id: 'a', alive: true }]), true)
    assert.notEqual(withZero, missing)
  })
})

// ------------------------------------------------------------ single-flight

describe('single-flight — WS đến lúc đang fetch không nhân đôi request', () => {
  it('3 lần gọi chồng nhau → fn chạy 1 lần, cả 3 cùng xong', async () => {
    let calls = 0
    let release!: () => void
    const gate = new Promise<void>((r) => (release = r))
    const flight = createSingleFlight(async () => {
      calls++
      await gate
    })
    const p1 = flight.run()
    const p2 = flight.run()
    const p3 = flight.run()
    release()
    await Promise.all([p1, p2, p3])
    assert.equal(calls, 2) // 1 lần đầu + đúng 1 lần nối đuôi gộp cả p2/p3
  })

  it('gọi trong lúc bay → đúng 1 lần chạy nối đuôi (không song song, không mất tươi)', async () => {
    let calls = 0
    let active = 0
    let maxActive = 0
    const flight = createSingleFlight(async () => {
      calls++
      active++
      maxActive = Math.max(maxActive, active)
      await new Promise((r) => setTimeout(r, 5))
      active--
    })
    await Promise.all([flight.run(), flight.run(), flight.run(), flight.run(), flight.run()])
    assert.equal(maxActive, 1)
    assert.equal(calls, 2)
    assert.equal(flight.inFlight(), false)
  })

  it('gọi sau khi xong → chạy lại bình thường', async () => {
    let calls = 0
    const flight = createSingleFlight(async () => {
      calls++
    })
    await flight.run()
    await flight.run()
    assert.equal(calls, 2)
  })

  it('fn ném lỗi → lỗi lan cho người chờ, chốt mở lại cho lần sau', async () => {
    let calls = 0
    const flight = createSingleFlight(async () => {
      calls++
      if (calls === 1) throw new Error('boom')
    })
    await assert.rejects(flight.run(), /boom/)
    assert.equal(flight.inFlight(), false)
    await flight.run()
    assert.equal(calls, 2)
  })

  it('bão 20 lần gọi: không bao giờ có 2 request song song, số lần chạy ≤ 2', async () => {
    let calls = 0
    let active = 0
    let maxActive = 0
    const flight = createSingleFlight(async () => {
      calls++
      active++
      maxActive = Math.max(maxActive, active)
      await new Promise((r) => setTimeout(r, 3))
      active--
    })
    await Promise.all(Array.from({ length: 20 }, () => flight.run()))
    assert.equal(maxActive, 1)
    assert.ok(calls <= 2, `calls=${calls}`)
  })
})

// --------------------------------------------------------------- coalescer

function fakeClock() {
  let now = 1000
  const timers = new Map<number, { cb: () => void; at: number }>()
  let nextId = 1
  return {
    now: () => now,
    setTimer: (cb: () => void, ms: number) => {
      const id = nextId++
      timers.set(id, { cb, at: now + ms })
      return id
    },
    clearTimer: (id: unknown) => {
      timers.delete(id as number)
    },
    advance: (ms: number) => {
      now += ms
      for (const [id, t] of [...timers]) {
        if (t.at <= now) {
          timers.delete(id)
          t.cb()
        }
      }
    },
    pending: () => timers.size,
  }
}

describe('coalescer gộp cards 3s — khoảng cách tối thiểu giữa 2 lần tải', () => {
  it('WS đến ngay sau lần tải đầu → hẹn đúng mốc 3s, nhiều WS chỉ 1 lần tải bù', () => {
    const clock = fakeClock()
    const fetches: number[] = []
    const c = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => fetches.push(clock.now()),
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    })
    clock.advance(100) // WS lúc 1,1s (lần tải đầu lúc tạo = 1,0s)
    c.request()
    c.request()
    c.request()
    assert.equal(clock.pending(), 1)
    assert.deepEqual(fetches, [])
    clock.advance(2900) // tới mốc 4,0s = lần đầu + 3s
    assert.deepEqual(fetches, [4000])
    assert.equal(c.lastFetchAt(), 4000)
  })

  it('đã quá 3s từ lần tải trước → tải ngay', () => {
    const clock = fakeClock()
    const fetches: number[] = []
    const c = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => fetches.push(clock.now()),
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    })
    clock.advance(10000)
    c.request()
    assert.deepEqual(fetches, [11000])
  })

  it('fetchNow (tick poll) hủy hẹn bù đang chờ — không tải hai lần sát nhau', () => {
    const clock = fakeClock()
    const fetches: number[] = []
    const c = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => fetches.push(clock.now()),
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    })
    clock.advance(100)
    c.request() // hẹn bù lúc 4,0s
    clock.advance(400)
    c.fetchNow() // tick tải lúc 1,5s — lần tải này thỏa yêu cầu đang chờ
    assert.deepEqual(fetches, [1500])
    clock.advance(3000)
    assert.deepEqual(fetches, [1500]) // hẹn cũ không bắn thêm
  })

  it('dispose (unmount) hủy hẹn bù', () => {
    const clock = fakeClock()
    const fetches: number[] = []
    const c = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => fetches.push(clock.now()),
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    })
    c.request()
    c.dispose()
    clock.advance(10000)
    assert.deepEqual(fetches, [])
  })

  it('chuỗi WS dồn dập: mọi khoảng cách giữa 2 lần tải ≥ 3s', () => {
    const clock = fakeClock()
    const fetches: number[] = []
    const c = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => fetches.push(clock.now()),
      now: clock.now,
      setTimer: clock.setTimer,
      clearTimer: clock.clearTimer,
    })
    for (let i = 0; i < 30; i++) {
      clock.advance(700)
      c.request()
    }
    clock.advance(5000)
    assert.ok(fetches.length >= 3, `fetches=${fetches.length}`)
    for (let i = 1; i < fetches.length; i++) {
      assert.ok(fetches[i] - fetches[i - 1] >= 3000, `gap ${fetches[i] - fetches[i - 1]}ms`)
    }
  })
})

// -------------------------------------------------------------- busy guard

describe('busy guard — bấm 2 lần nhanh chỉ 1 hành động, lỗi thì tắt busy', () => {
  it('hai lần tryRun chồng nhau → hành động chạy đúng 1 lần', async () => {
    const guard = createBusyGuard()
    let actions = 0
    let release!: () => void
    const gate = new Promise<void>((r) => (release = r))
    const first = guard.tryRun(async () => {
      actions++
      await gate
    })
    const second = await guard.tryRun(async () => {
      actions++
    })
    assert.equal(second, false)
    assert.equal(guard.isBusy(), true)
    release()
    assert.equal(await first, true)
    assert.equal(actions, 1)
    assert.equal(guard.isBusy(), false)
  })

  it('hành động ném lỗi → lỗi lan ra, busy tắt, lần sau bấm được lại', async () => {
    const guard = createBusyGuard()
    await assert.rejects(
      guard.tryRun(async () => {
        throw new Error('hỏng')
      }),
      /hỏng/,
    )
    assert.equal(guard.isBusy(), false)
    let ran = 0
    assert.equal(await guard.tryRun(() => ran++), true)
    assert.equal(ran, 1)
  })

  it('hành động đồng bộ ném lỗi cũng tắt busy', async () => {
    const guard = createBusyGuard()
    await assert.rejects(
      guard.tryRun(() => {
        throw new Error('sync')
      }),
      /sync/,
    )
    assert.equal(guard.isBusy(), false)
  })
})

// ------------------------------------------------------------- source locks

describe('khóa nguồn — chuẩn V4-10/V4-5/V4-6 không bị gỡ lặng lẽ', () => {
  it('grep "Loader" web/src = 0 (ngưỡng Performance pha 4)', () => {
    const hits = allSrcFiles(SRC).filter((f) => readFileSync(f, 'utf8').includes('Loader'))
    assert.deepEqual(hits, [])
  })

  it('không nút Mantine nào còn prop loading (vòng tròn); loading chỉ ở ConfirmButton (→ disabled+aria-busy) và ScanReportModal (skeleton)', () => {
    const offenders: string[] = []
    for (const f of allSrcFiles(SRC)) {
      const txt = readFileSync(f, 'utf8')
      for (const m of txt.matchAll(/loading=\{/g)) {
        const before = txt.slice(0, m.index)
        const tagStart = before.lastIndexOf('<')
        const tag = before.slice(tagStart + 1).match(/^[A-Za-z][\w.]*/)?.[0] ?? ''
        if (tag !== 'ConfirmButton' && tag !== 'ScanReportModal') {
          offenders.push(`${f}:${before.split('\n').length} <${tag}>`)
        }
      }
    }
    assert.deepEqual(offenders, [])
    assert.ok(read('pages/Connect.tsx').includes('<ScanReportModal'))
  })

  it('ConfirmButton: disabled + chữ busy + aria-busy + chốt busy-guard + finally tắt busy', () => {
    const src = read('components/common.tsx')
    assert.ok(src.includes('createBusyGuard'))
    assert.ok(src.includes('aria-busy={busy}'))
    assert.ok(src.includes('busyLabel ?? t('))
    assert.ok(src.includes('finally'))
    assert.ok(src.includes('setBusy(false)'))
    assert.ok(src.includes('disabled={busy ||'))
  })

  it('mọi chỗ dùng ConfirmButton đều truyền busyLabel đúng hành động', () => {
    for (const f of allSrcFiles(SRC).filter((p) => p.endsWith('.tsx'))) {
      const txt = readFileSync(f, 'utf8')
      for (const m of txt.matchAll(/<ConfirmButton\b/g)) {
        const head = txt.slice(m.index, m.index + 1400).split('onConfirm')[0]
        assert.ok(head.includes('busyLabel'), `${f} ConfirmButton thiếu busyLabel`)
      }
    }
  })

  it('Loading dùng logic kẹp variant/rows/height + error!=null; skeleton.css tắt shimmer khi reduced-motion', () => {
    const src = read('components/common.tsx')
    assert.ok(src.includes('resolveLoadingVariant'))
    assert.ok(src.includes('clampSkeletonRows'))
    assert.ok(src.includes('clampSkeletonHeight'))
    assert.ok(src.includes('isLoadingError'))
    assert.ok(src.includes('role="status"'))
    const css = read('components/skeleton.css')
    assert.ok(css.includes('prefers-reduced-motion'))
    assert.ok(css.includes('kite-skel-shimmer'))
  })

  it('useLoad: single-flight + poll dừng khi tab ẩn + dọn interval khi unmount', () => {
    const src = read('util.ts')
    assert.ok(src.includes('createSingleFlight'))
    assert.ok(src.includes("document.visibilityState === 'visible'"))
    assert.ok(src.includes('clearInterval'))
  })

  it('Workers: poll 15s + reload theo chữ ký WS + hủy timeout restart khi unmount', () => {
    const src = read('pages/Workers.tsx')
    assert.ok(src.includes('WORKERS_POLL_MS = 15000'))
    assert.ok(src.includes('gatewayStatusSignature'))
    assert.ok(src.includes('clearTimeout'))
  })

  it('Overview: một timer 10s/30s + gộp cards 3s qua coalescer thuần', () => {
    const api = read('pages/Overview.api.ts')
    assert.ok(api.includes('OVERVIEW_POLL_MS = 10000'))
    assert.ok(api.includes('OVERVIEW_MAIN_POLL_MS = 30000'))
    const src = read('pages/Overview.tsx')
    assert.ok(src.includes('createMinGapCoalescer'))
    assert.ok(src.includes('minGapMs: 3000'))
    assert.ok(src.includes('pollNonce'))
  })

  it('Chat: poll info + lead-agents 30s; composer tắt sending bằng finally; afterIdle gộp về idle.ts', () => {
    const src = read('pages/Chat.tsx')
    // Ngữ nghĩa poll info (không ghim chuỗi triển khai nguyên văn): lượt nạp
    // /api/chat/info đi qua useLoad với chu kỳ 30s, và phải mang tín hiệu
    // hạn chờ (chatInfoSignal) để một fetch treo không chặn single-flight
    // của các vòng poll sau (Pha 3 Việc 1-A).
    const infoLoad = src.match(/useLoad\(\(\) => get<ChatInfo>\('\/api\/chat\/info'.*?30000\)/s)
    assert.ok(infoLoad, 'Chat phải nạp /api/chat/info qua useLoad')
    assert.ok(infoLoad[0].includes('30000'), 'poll info giữ chu kỳ 30s')
    assert.ok(infoLoad[0].includes('chatInfoSignal()'), 'poll info mang hạn chờ chống treo')
    const ready = read('pages/chatReady.ts')
    assert.ok(ready.includes('CHAT_INFO_TIMEOUT_MS = 15000'), 'hạn chờ info 15s ở chatReady')
    assert.ok(src.includes('30000,'))
    const submit = src.slice(src.indexOf('async function submit()'))
    assert.ok(submit.slice(0, 700).includes('finally'))
    assert.ok(submit.slice(0, 700).includes('setSending(false)'))
    assert.ok(!src.includes('function afterIdle'))
    assert.ok(src.includes("from '../idle'"))
  })

  it('idle.ts: useIdleReady qua scheduleIdle, cleanup hủy callback', () => {
    const src = read('idle.ts')
    assert.ok(src.includes('scheduleIdle'))
    assert.ok(src.includes('useIdleReady'))
    assert.ok(src.includes('afterIdle'))
  })

  it('App: Login lazy + session hint qua logic thuần; Login chốt busy-guard', () => {
    const app = read('App.tsx')
    assert.ok(app.includes("const SESSION_HINT_KEY = 'kite-had-session'"))
    assert.ok(app.includes('lazyPage(loadLogin, { full: true })'))
    assert.ok(app.includes('shouldPreloadLogin'))
    assert.ok(app.includes('sessionHintWrite'))
    const login = read('pages/Login.tsx')
    assert.ok(login.includes('createBusyGuard'))
    assert.ok(login.includes('aria-busy={busy}'))
    assert.ok(login.includes('finally'))
  })

  it('khóa chữ busy song song vi/en (common.working, login.submitting)', async () => {
    const { vi } = await import('../src/i18n/vi.ts')
    const { en } = await import('../src/i18n/en.ts')
    for (const key of ['common.working', 'common.deleting', 'login.submitting'] as const) {
      assert.ok(vi[key], `vi thiếu ${key}`)
      assert.ok(en[key], `en thiếu ${key}`)
    }
  })
})
