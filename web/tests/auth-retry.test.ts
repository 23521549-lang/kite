// Cổng đăng nhập loadMe (Pha 3 Việc 4): phân biệt "phiên hết" (401 →
// form đăng nhập) với "máy chủ không trả lời được" (5xx/rớt kết nối/hết
// hạn chờ → thẻ lỗi kết nối + nút thử lại). Máy chủ treo phải kết thúc
// ở trạng thái lỗi hữu hạn, không skeleton vô hạn.
//
// Run: `node --test web/tests/auth-retry.test.ts` from the worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  LOAD_ME_BACKOFF_MS,
  isRetryableLoadMeError,
  loadMeWithRetry,
  loadMeWithRetryOutcome,
} from '../src/authRetryLogic.ts'

const noSleep = async () => {}
const apiError = (status: number) => Object.assign(new Error(`HTTP ${status}`), { status })

describe('isRetryableLoadMeError', () => {
  it('5xx và lỗi fetch (không mã trạng thái) là thử-lại-được', () => {
    assert.equal(isRetryableLoadMeError(apiError(500)), true)
    assert.equal(isRetryableLoadMeError(apiError(503)), true)
    assert.equal(isRetryableLoadMeError(new TypeError('Failed to fetch')), true)
    assert.equal(isRetryableLoadMeError(new DOMException('signal timed out', 'TimeoutError')), true)
  })

  it('401 và mã 4xx khác là câu trả lời về phiên, không thử lại', () => {
    assert.equal(isRetryableLoadMeError(apiError(401)), false)
    assert.equal(isRetryableLoadMeError(apiError(403)), false)
    assert.equal(isRetryableLoadMeError(apiError(404)), false)
  })
})

describe('loadMeWithRetryOutcome', () => {
  it('thành công ngay → me về, không cờ lỗi kết nối', async () => {
    const out = await loadMeWithRetryOutcome(async () => ({ user: 'han' }), noSleep)
    assert.deepEqual(out, { me: { user: 'han' }, retryableExhausted: false })
  })

  it('401 → null ngay, không thử lại, không cờ lỗi kết nối', async () => {
    let calls = 0
    const out = await loadMeWithRetryOutcome(async () => {
      calls++
      throw apiError(401)
    }, noSleep)
    assert.equal(calls, 1)
    assert.deepEqual(out, { me: null, retryableExhausted: false })
  })

  it('5xx dai dẳng → thử lại đủ nhịp rồi cờ lỗi kết nối', async () => {
    let calls = 0
    const sleeps: number[] = []
    const out = await loadMeWithRetryOutcome(
      async () => {
        calls++
        throw apiError(500)
      },
      async (ms) => {
        sleeps.push(ms)
      },
    )
    assert.equal(calls, 4) // 1 lượt đầu + 3 thử lại
    assert.deepEqual(sleeps, LOAD_ME_BACKOFF_MS)
    assert.deepEqual(out, { me: null, retryableExhausted: true })
  })

  it('hỏng thoáng qua rồi thành công → me về ở lượt thử lại', async () => {
    let calls = 0
    const out = await loadMeWithRetryOutcome(async () => {
      calls++
      if (calls < 3) throw new TypeError('Failed to fetch')
      return { user: 'han' }
    }, noSleep)
    assert.equal(calls, 3)
    assert.deepEqual(out, { me: { user: 'han' }, retryableExhausted: false })
  })

  it('loadMeWithRetry (dạng cũ) trả me hoặc null như trước', async () => {
    assert.deepEqual(await loadMeWithRetry(async () => ({ user: 'han' }), noSleep), { user: 'han' })
    assert.equal(
      await loadMeWithRetry(async () => {
        throw apiError(401)
      }, noSleep),
      null,
    )
  })
})
