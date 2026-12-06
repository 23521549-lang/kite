// Pure-logic tests for the Meta (Muse) device-code login flow (V3-4).
//
// Run: `node --test web/tests/meta-login.test.ts` from the worktree root
// (Node >= 22; no deps — metaLoginLogic.ts imports nothing at runtime, so
// Node's native type-stripping imports the .ts source directly).
//
// These lock the FE half of the login contract: phase derivation from
// (login state, health), the 60 s code countdown, error classification with
// an actionable next step (never the bare dead-end "chưa có cấu hình
// sidecar"), poll backoff that never gives up, and the auto-restart budget
// for expired/failed logins. The React wiring (fetch + timers) lives in
// useMetaLogin.ts and is exercised by the page e2e, not here.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  META_AUTO_RESTART_BUDGET,
  META_CODE_WINDOW_SECONDS,
  META_POLL_MS,
  classifyMetaError,
  codeExpiryFromState,
  codeFromSnapshot,
  codeSecondsLeft,
  failedLoginAction,
  healthNeedsSidecarStart,
  makeMetaError,
  metaErrorFromThrown,
  nextPollDelayMs,
  phaseFromSnapshot,
  pollSidecarStartAction,
  sameCodeNotice,
  shouldClearNoticeOnCodeChange,
} from '../src/pages/metaLoginLogic.ts'

describe('countdown của mã thiết bị', () => {
  it('đếm ngược cửa sổ xoay 60 giây từ lúc mã xuất hiện', () => {
    const issued = 1_000_000
    assert.equal(codeSecondsLeft(issued, null, issued), META_CODE_WINDOW_SECONDS)
    assert.equal(codeSecondsLeft(issued, null, issued + 30_000), 30)
    assert.equal(codeSecondsLeft(issued, null, issued + 59_500), 1)
    assert.equal(codeSecondsLeft(issued, null, issued + 60_000), 0)
    assert.equal(codeSecondsLeft(issued, null, issued + 90_000), 0)
  })

  it('chưa có mã thì không có đếm ngược', () => {
    assert.equal(codeSecondsLeft(null, null, 1_000), null)
  })

  it('ưu tiên mốc hết hạn máy chủ trả khi có', () => {
    const now = 1_700_000_000_000
    assert.equal(codeExpiryFromState({ expires_in: 45 }, now), now + 45_000)
    assert.equal(codeExpiryFromState({ code_expires_at: 1_700_000_120 }, now), 1_700_000_120_000)
    assert.equal(codeExpiryFromState({ expires_at: '2026-12-03T12:00:00Z' }, now), Date.parse('2026-12-03T12:00:00Z'))
    assert.equal(codeExpiryFromState({ state: 'code_ready' }, now), null)
    assert.equal(codeSecondsLeft(0, now + 10_500, now), 11)
  })
})

describe('pha từ snapshot (login state + health)', () => {
  it('health báo đã đăng nhập thì mở khóa bất kể login state', () => {
    assert.equal(
      phaseFromSnapshot({ login: { state: 'waiting' }, health: { logged_in: true }, code: null, secondsLeft: null, active: true }),
      'logged_in',
    )
  })

  it('có mã còn hạn → code_ready; hết cửa sổ → code_expired (vẫn poll lấy mã mới)', () => {
    assert.equal(
      phaseFromSnapshot({ login: { state: 'code_ready' }, health: { logged_in: false }, code: 'ABCD', secondsLeft: 42, active: true }),
      'code_ready',
    )
    assert.equal(
      phaseFromSnapshot({ login: { state: 'code_ready' }, health: { logged_in: false }, code: 'ABCD', secondsLeft: 0, active: true }),
      'code_expired',
    )
  })

  it('lượt hỏng → error; đang chờ mã → waiting_code; chưa làm gì → idle', () => {
    assert.equal(
      phaseFromSnapshot({ login: { state: 'failed' }, health: { logged_in: false }, code: null, secondsLeft: null, active: true }),
      'error',
    )
    assert.equal(
      phaseFromSnapshot({ login: { state: 'waiting' }, health: { logged_in: false }, code: null, secondsLeft: null, active: true }),
      'waiting_code',
    )
    assert.equal(
      phaseFromSnapshot({ login: { state: 'unknown' }, health: { logged_in: false }, code: null, secondsLeft: null, active: false }),
      'idle',
    )
  })

  it('lượt hỏng thì mã chết theo, không giữ mã cũ trên màn hình', () => {
    assert.equal(codeFromSnapshot({ state: 'failed', user_code: 'OLD1' }, 'OLD1'), null)
    assert.equal(codeFromSnapshot({ state: 'code_ready', user_code: 'NEW2' }, 'OLD1'), 'NEW2')
    // Máy chủ chưa in mã mới (đang xoay): giữ mã đang hiện tới khi mã mới về.
    assert.equal(codeFromSnapshot({ state: 'code_ready', user_code: null }, 'OLD1'), 'OLD1')
  })
})

describe('lỗi hiện lý do thật + bước tiếp theo, không ngõ cụt', () => {
  it('phân loại đúng các lý do máy chủ thật trả về', () => {
    assert.equal(classifyMetaError('chưa có cấu hình sidecar'), 'no_config')
    assert.equal(classifyMetaError('chưa có cấu hình sidecar: khởi động sidecar trước để tạo'), 'no_config')
    assert.equal(classifyMetaError('chưa có worker Muse: tạo worker Muse trước khi khởi động sidecar'), 'no_worker')
    assert.equal(classifyMetaError('chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài'), 'not_installed')
    assert.equal(classifyMetaError('sidecar từ chối khóa — khóa không khớp cấu hình sidecar'), 'key_refused')
    assert.equal(classifyMetaError('không nối được sidecar ở http://127.0.0.1:8317/v1 (chưa chạy?)'), 'sidecar_down')
    assert.equal(classifyMetaError('cổng 8317 đang bị tiến trình khác (pid 123) giữ'), 'port_busy')
    assert.equal(classifyMetaError('đăng nhập Meta quá thời gian chờ (300 giây)'), 'login_failed')
    assert.equal(classifyMetaError('HTTP 404', 404), 'route_missing')
  })

  it('câu hiển thị luôn kèm lý do gốc và hành động làm được', () => {
    const err = makeMetaError('chưa có cấu hình sidecar')
    assert.equal(err.kind, 'no_config')
    assert.match(err.message, /Thử lại/)
    assert.match(err.message, /máy chủ báo: chưa có cấu hình sidecar/)
    assert.notEqual(err.message, 'chưa có cấu hình sidecar')
  })

  it('lỗi ném từ fetch/ApiError giữ nguyên message và status', () => {
    const apiErr = Object.assign(new Error('chưa có worker Muse: tạo worker Muse trước khi khởi động sidecar'), { status: 409 })
    const mapped = metaErrorFromThrown(apiErr)
    assert.equal(mapped.kind, 'no_worker')
    assert.match(mapped.message, /Thử lại/)
    assert.equal(metaErrorFromThrown(new TypeError('Failed to fetch')).kind, 'network')
    assert.equal(metaErrorFromThrown(Object.assign(new Error('HTTP 404'), { status: 404 })).kind, 'route_missing')
  })

  it('fetch quá hạn (AbortSignal.timeout) là lỗi mạng: poll giãn nhịp và tự hồi phục', () => {
    // Workers.api gắn AbortSignal.timeout cho các GET poll để một fetch
    // treo không giết vòng poll (Pha 3 Viec 3-A): lỗi timeout/abort phải
    // phân loại network để hook hiện lý do + poll tiếp, không hiện câu
    // tiếng Anh thô của trình duyệt ở nhóm unknown.
    assert.equal(classifyMetaError('signal timed out'), 'network')
    assert.equal(metaErrorFromThrown(new Error('signal timed out')).kind, 'network')
    assert.equal(metaErrorFromThrown(new Error('The operation was aborted.')).kind, 'network')
    assert.match(metaErrorFromThrown(new Error('signal timed out')).message, /Thử lại/)
  })
})

describe('poll không chết vì một lần lỗi; tự lấy mã mới có ngân sách', () => {
  it('nhịp poll giãn dần khi lỗi liên tiếp nhưng không bao giờ dừng', () => {
    assert.equal(nextPollDelayMs(0), META_POLL_MS)
    assert.equal(nextPollDelayMs(1), 6_000)
    assert.equal(nextPollDelayMs(2), 12_000)
    assert.equal(nextPollDelayMs(3), 15_000)
    assert.equal(nextPollDelayMs(20), 15_000)
  })

  it('lượt hỏng tự lấy mã mới trong ngân sách, hết ngân sách thì chờ người dùng', () => {
    assert.equal(failedLoginAction(0), 'auto_restart')
    assert.equal(failedLoginAction(META_AUTO_RESTART_BUDGET - 1), 'auto_restart')
    assert.equal(failedLoginAction(META_AUTO_RESTART_BUDGET), 'wait_user')
  })
})

describe('khởi động sidecar khi health chưa nối được', () => {
  it('cần khởi động khi sidecar chưa nối được / chưa cấu hình / khóa lệch', () => {
    assert.equal(healthNeedsSidecarStart({ logged_in: false, reachable: false, detail: 'không nối được sidecar' }), true)
    assert.equal(healthNeedsSidecarStart({ logged_in: false, reachable: false, detail: 'chưa có cấu hình sidecar' }), true)
    assert.equal(healthNeedsSidecarStart({ logged_in: false, reachable: true, detail: 'sidecar từ chối khóa' }), true)
  })

  it('không khởi động lại khi đã đăng nhập hoặc sidecar khỏe mà chỉ chưa đăng nhập', () => {
    assert.equal(healthNeedsSidecarStart({ logged_in: true, reachable: true }), false)
    assert.equal(
      healthNeedsSidecarStart({ logged_in: false, reachable: true, detail: 'chưa đăng nhập Meta: sidecar không liệt kê model Muse nào' }),
      false,
    )
  })

  it('bấm Lấy mã mới khi máy chủ trả lại đúng mã đang hiện thì giải thích mã tự xoay', () => {
    // Không lặp số giây: dòng đếm ngược phía trên đã hiện số giây còn lại.
    assert.match(sameCodeNotice(37), /tự cấp mã mới khi mã này hết hạn/)
    assert.doesNotMatch(sameCodeNotice(37), /37 giây/)
    assert.match(sameCodeNotice(0), /đang cấp mã mới/)
  })

  it('mã mới về thì xóa ghi chú của mã cũ, mã giữ nguyên thì giữ ghi chú', () => {
    assert.equal(shouldClearNoticeOnCodeChange('AAAA-BBBB', 'CCCC-DDDD'), true)
    assert.equal(shouldClearNoticeOnCodeChange(null, 'CCCC-DDDD'), true)
    assert.equal(shouldClearNoticeOnCodeChange('AAAA-BBBB', 'AAAA-BBBB'), false)
    assert.equal(shouldClearNoticeOnCodeChange('AAAA-BBBB', null), false)
  })
})

describe('thử khởi động sidecar trong lúc poll (không chặn login)', () => {
  // Contract V3-2: POST login tự bootstrap key+config+start ở lần đầu nên
  // FE không gọi start trước login nữa (start ăn 409 "chưa có worker" trên
  // máy trống). Start chỉ là best-effort trong lúc poll khi health vẫn
  // chưa nối được sau khi login đã chạy.
  it('thử start một lần khi health chưa nối được và chưa thử trong đợt này', () => {
    assert.equal(
      pollSidecarStartAction({ logged_in: false, reachable: false, detail: 'chưa có cấu hình sidecar' }, false),
      'attempt',
    )
    assert.equal(
      pollSidecarStartAction({ logged_in: false, reachable: true, detail: 'sidecar từ chối khóa' }, false),
      'attempt',
    )
  })

  it('không thử lại trong cùng đợt chưa nối được, không thử khi sidecar khỏe/đã đăng nhập/thiếu health', () => {
    assert.equal(
      pollSidecarStartAction({ logged_in: false, reachable: false, detail: 'chưa có cấu hình sidecar' }, true),
      'skip',
    )
    assert.equal(pollSidecarStartAction({ logged_in: true, reachable: true }, false), 'skip')
    assert.equal(
      pollSidecarStartAction(
        { logged_in: false, reachable: true, detail: 'chưa đăng nhập Meta: sidecar không liệt kê model Muse nào' },
        false,
      ),
      'skip',
    )
    assert.equal(pollSidecarStartAction(null, false), 'skip')
  })
})
