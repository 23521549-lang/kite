// Unit tests for the FE chat-ready logic (lane U1, Pha 4 vòng 3).
//
// Run: `node --test web/tests/chat-ready.test.ts` from the worktree root
// (Node >= 22; chatReady.ts and the i18n dicts import nothing at runtime,
// so Node's native type-stripping loads the .ts sources directly — same
// pattern as worker-form-validation.test.ts).
//
// These lock how /api/chat/info (ready + reason + opencode.reachable) is
// mapped to the not-ready frame kind and its VI/EN copy: every server
// reason, a missing/unknown reason, a malformed payload missing fields,
// and a transient load error while a previous info is still on screen.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  chatNotReadyKind,
  isChatReady,
  notReadyTextKeys,
  type ChatInfoLike,
  type NotReadyKind,
} from '../src/pages/chatReady.ts'
import { vi } from '../src/i18n/vi.ts'
import { en } from '../src/i18n/en.ts'

function info(ready: boolean, reason: string | null | undefined, reachable: boolean): ChatInfoLike {
  return { ready, reason, opencode: { reachable, version: null, error: null } }
}

describe('chatNotReadyKind — đang tải / lỗi tải', () => {
  it('chưa có info, chưa lỗi: null (cột giữa hiện skeleton)', () => {
    assert.equal(chatNotReadyKind(undefined, false), null)
  })

  it('chưa có info mà tải lỗi: load-error', () => {
    assert.equal(chatNotReadyKind(undefined, true), 'load-error')
  })

  it('info cũ đang sẵn sàng + một vòng poll lỗi: giữ khung chat, không thay bằng load-error', () => {
    // useLoad giữ data cũ khi reload lỗi; một vòng poll hỏng thoáng qua
    // không được tháo Conversation (mất EventSource/trạng thái trực tiếp).
    assert.equal(chatNotReadyKind(info(true, null, true), true), null)
  })

  it('info cũ chưa sẵn sàng + poll lỗi: giữ kind theo info cũ', () => {
    assert.equal(chatNotReadyKind(info(false, 'no_worker', false), true), 'need-worker')
    assert.equal(chatNotReadyKind(info(false, 'gateway_pending', false), true), 'gateway-pending')
  })
})

describe('chatNotReadyKind — map đủ 5 reason của máy chủ', () => {
  it('no_worker → need-worker (hướng tạo worker)', () => {
    assert.equal(chatNotReadyKind(info(false, 'no_worker', false), false), 'need-worker')
  })

  it('gateway_pending → gateway-pending (chờ gateway nạp)', () => {
    assert.equal(chatNotReadyKind(info(false, 'gateway_pending', false), false), 'gateway-pending')
  })

  it('gateway_down / chat_setup_failed / config_error → chat-error', () => {
    assert.equal(chatNotReadyKind(info(false, 'gateway_down', false), false), 'chat-error')
    assert.equal(chatNotReadyKind(info(false, 'chat_setup_failed', false), false), 'chat-error')
    assert.equal(chatNotReadyKind(info(false, 'config_error', false), false), 'chat-error')
  })

  it('ready + reachable → null; ready + không reachable → opencode-down', () => {
    assert.equal(chatNotReadyKind(info(true, null, true), false), null)
    assert.equal(chatNotReadyKind(info(true, null, false), false), 'opencode-down')
  })
})

describe('chatNotReadyKind — reason lạ / thiếu trường', () => {
  it('thiếu reason (máy chủ cũ) + !ready → need-worker như trước', () => {
    assert.equal(chatNotReadyKind(info(false, undefined, false), false), 'need-worker')
    assert.equal(chatNotReadyKind(info(false, null, false), false), 'need-worker')
  })

  it('reason lạ (máy chủ mới hơn FE) → chat-error, không hướng tạo worker sai', () => {
    assert.equal(chatNotReadyKind(info(false, 'ly_do_moi', false), false), 'chat-error')
  })

  it('payload thiếu trường opencode: không sập, coi như chưa nối được máy chủ chat', () => {
    const malformed = { ready: true, reason: null } as unknown as ChatInfoLike
    assert.equal(chatNotReadyKind(malformed, false), 'opencode-down')
    const malformedNotReady = { ready: false, reason: 'no_worker' } as unknown as ChatInfoLike
    assert.equal(chatNotReadyKind(malformedNotReady, false), 'need-worker')
  })

  it('ready=true thắng reason mâu thuẫn (máy chủ bảo đảm ready = reason null)', () => {
    assert.equal(chatNotReadyKind(info(true, 'no_worker', true), false), null)
  })
})

describe('isChatReady', () => {
  it('chỉ true khi ready và reachable', () => {
    assert.equal(isChatReady(info(true, null, true)), true)
    assert.equal(isChatReady(info(true, null, false)), false)
    assert.equal(isChatReady(info(false, 'no_worker', true)), false)
    assert.equal(isChatReady(undefined), false)
  })

  it('payload thiếu opencode/ready: false, không sập', () => {
    assert.equal(isChatReady({ ready: true } as unknown as ChatInfoLike), false)
    assert.equal(isChatReady({} as unknown as ChatInfoLike), false)
  })
})

describe('notReadyTextKeys — chữ VI+EN cho từng kind', () => {
  const kinds: NotReadyKind[] = ['need-worker', 'gateway-pending', 'chat-error', 'opencode-down', 'load-error']

  it('mọi kind có đủ khóa body/locked/newSession ở cả hai từ điển', () => {
    for (const kind of kinds) {
      const keys = notReadyTextKeys(kind)
      for (const key of [keys.body, keys.locked, keys.newSession]) {
        assert.ok(vi[key]?.trim(), `vi thiếu/rỗng: ${key}`)
        assert.ok(en[key]?.trim(), `en thiếu/rỗng: ${key}`)
      }
    }
  })

  it('need-worker khóa Phiên mới bằng câu riêng; kind khác dùng chung câu khóa composer', () => {
    assert.equal(notReadyTextKeys('need-worker').newSession, 'chat.new-session-locked')
    for (const kind of kinds.filter((k) => k !== 'need-worker')) {
      const keys = notReadyTextKeys(kind)
      assert.equal(keys.newSession, keys.locked)
    }
  })

  it('chữ chưa sẵn sàng không chứa lệnh CLI/đường dẫn/endpoint', () => {
    for (const kind of kinds) {
      const keys = notReadyTextKeys(kind)
      for (const text of [vi[keys.body], vi[keys.locked], en[keys.body], en[keys.locked]]) {
        for (const banned of ['kite chat', 'chat setup', '/opt/', 'GET /api', 'opencode.json', '~/']) {
          assert.ok(!text.includes(banned), `${kind} chứa "${banned}": ${text}`)
        }
      }
    }
  })

  it('câu tự kiểm tra lại khớp vòng poll 30 giây', () => {
    assert.ok(vi['chat.not-ready-auto-recheck'].includes('30 giây'))
    assert.ok(en['chat.not-ready-auto-recheck'].includes('30 seconds'))
  })
})

describe('chatInfoSignal (Pha 3 Viec 1-A: info fetch timeout)', () => {
  it('mac dinh 15s va tra AbortSignal chua huy', async () => {
    const { CHAT_INFO_TIMEOUT_MS, chatInfoSignal } = await import('../src/pages/chatReady.ts')
    assert.equal(CHAT_INFO_TIMEOUT_MS, 15000)
    const sig = chatInfoSignal()
    assert.ok(sig instanceof AbortSignal)
    assert.equal(sig.aborted, false)
  })
  it('huy sau han cho phep de khung load-error hien thay vi skeleton treo', async () => {
    const { chatInfoSignal } = await import('../src/pages/chatReady.ts')
    const sig = chatInfoSignal(10)
    await new Promise((r) => setTimeout(r, 40))
    assert.equal(sig.aborted, true)
  })
})
