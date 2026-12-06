// Hạn chờ phía FE cho GET (Pha 3 Việc 4): máy chủ treo không được để
// skeleton treo vô hạn. GET có hạn 30s, mutation không hạn (hủy mutation
// dở tay rồi thử lại có thể nhân đôi tác dụng), signal người gọi ngắn
// hơn vẫn thắng.
//
// Run: `node --test web/tests/fetch-timeout.test.ts` from the worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { GET_TIMEOUT_MS, combineTimeoutSignal, timeoutForMethod } from '../src/fetchTimeoutLogic.ts'

describe('timeoutForMethod', () => {
  it('GET có hạn chờ mặc định, mutation không', () => {
    assert.equal(timeoutForMethod('GET'), GET_TIMEOUT_MS)
    assert.equal(timeoutForMethod('get'), GET_TIMEOUT_MS)
    assert.equal(timeoutForMethod('POST'), null)
    assert.equal(timeoutForMethod('PUT'), null)
    assert.equal(timeoutForMethod('PATCH'), null)
    assert.equal(timeoutForMethod('DELETE'), null)
  })
})

describe('combineTimeoutSignal', () => {
  it('không hạn → giữ nguyên signal người gọi (kể cả undefined)', () => {
    const caller = new AbortController()
    assert.equal(combineTimeoutSignal(caller.signal, null), caller.signal)
    assert.equal(combineTimeoutSignal(undefined, null), undefined)
  })

  it('không signal người gọi → signal hạn chờ tự hủy khi hết hạn', async () => {
    const signal = combineTimeoutSignal(undefined, 5)
    assert.ok(signal)
    assert.equal(signal.aborted, false)
    await new Promise<void>((resolve) => signal.addEventListener('abort', () => resolve(), { once: true }))
    assert.equal(signal.aborted, true)
  })

  it('người gọi hủy trước → signal ghép hủy theo lý do người gọi', () => {
    const caller = new AbortController()
    const signal = combineTimeoutSignal(caller.signal, 60_000)
    assert.ok(signal)
    caller.abort(new Error('caller-stop'))
    assert.equal(signal.aborted, true)
    assert.equal((signal.reason as Error).message, 'caller-stop')
  })

  it('người gọi đã hủy từ trước → signal ghép hủy ngay', () => {
    const caller = new AbortController()
    caller.abort(new Error('already'))
    const signal = combineTimeoutSignal(caller.signal, 60_000)
    assert.equal(signal?.aborted, true)
  })

  it('hạn chờ ngắn hơn signal người gọi → hạn chờ thắng', async () => {
    const caller = new AbortController()
    const signal = combineTimeoutSignal(caller.signal, 5)
    assert.ok(signal)
    await new Promise<void>((resolve) => signal.addEventListener('abort', () => resolve(), { once: true }))
    assert.equal(signal.aborted, true)
    assert.equal(caller.signal.aborted, false)
  })
})
