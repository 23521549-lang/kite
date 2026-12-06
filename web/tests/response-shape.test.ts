import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  BAD_RESPONSE_MARKER,
  badResponseError,
  isBadResponseError,
  isRecord,
  requireArrayField,
  requireArrayOrField,
  requireBooleanField,
  requireNumberField,
  requireRecord,
  requireRecordField,
} from '../src/responseShapeLogic.ts'

// Pha 3 Việc 4: máy chủ trả 200 nhưng sai định dạng (trang lỗi HTML của
// tunnel, JSON thiếu trường) từng bị nuốt thành trạng thái trống hoặc
// làm sập render. Loader chính chốt trường bắt buộc: sai hình dạng ném
// lỗi đánh dấu, giao diện hiện "dữ liệu không đúng định dạng" + thử lại.
describe('responseShapeLogic — chốt hình dạng dữ liệu API', () => {
  it('dấu lỗi sai định dạng nhận diện đúng, chữ khác không khớp', () => {
    assert.equal(badResponseError().message, BAD_RESPONSE_MARKER)
    assert.equal(isBadResponseError(BAD_RESPONSE_MARKER), true)
    assert.equal(isBadResponseError(` ${BAD_RESPONSE_MARKER} `), true)
    assert.equal(isBadResponseError('Failed to fetch'), false)
    assert.equal(isBadResponseError(''), false)
  })

  it('isRecord: object thường đạt; null/mảng/nguyên thủy không', () => {
    assert.equal(isRecord({}), true)
    assert.equal(isRecord({ a: 1 }), true)
    assert.equal(isRecord(null), false)
    assert.equal(isRecord(undefined), false)
    assert.equal(isRecord([]), false)
    assert.equal(isRecord('text'), false)
    assert.equal(isRecord(42), false)
  })

  it('requireRecord ném dấu lỗi khi không phải object', () => {
    assert.deepEqual(requireRecord({ a: 1 }), { a: 1 })
    for (const bad of [null, undefined, [], 'x', 0]) {
      assert.throws(() => requireRecord(bad), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    }
  })

  it('requireArrayField: trường mảng đạt; thiếu/sai kiểu ném dấu lỗi', () => {
    assert.deepEqual(requireArrayField({ sets: [1, 2] }, 'sets'), [1, 2])
    assert.deepEqual(requireArrayField({ sets: [] }, 'sets'), [])
    for (const bad of [{}, { sets: null }, { sets: 'x' }, { sets: {} }, null, []]) {
      assert.throws(() => requireArrayField(bad, 'sets'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    }
  })

  it('requireArrayOrField: mảng trần và object bọc trường đều đạt', () => {
    assert.deepEqual(requireArrayOrField([1], 'environments'), [1])
    assert.deepEqual(requireArrayOrField({ environments: [2] }, 'environments'), [2])
    assert.deepEqual(requireArrayOrField([], 'environments'), [])
    assert.deepEqual(requireArrayOrField({ environments: [] }, 'environments'), [])
    // JSON {} (thiếu trường) không còn lặng lẽ thành danh sách trống
    assert.throws(() => requireArrayOrField({}, 'environments'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    assert.throws(() => requireArrayOrField(null, 'environments'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
  })

  it('requireRecordField: trường object đạt; thiếu/sai kiểu ném dấu lỗi', () => {
    assert.deepEqual(requireRecordField({ spend: { today_usd: 1 } }, 'spend'), { today_usd: 1 })
    for (const bad of [{}, { spend: null }, { spend: [] }, { spend: 3 }]) {
      assert.throws(() => requireRecordField(bad, 'spend'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    }
  })

  it('requireNumberField: số hữu hạn đạt; chuỗi/null/NaN/vô cực ném dấu lỗi', () => {
    assert.equal(requireNumberField({ running_tasks: 3 }, 'running_tasks'), 3)
    assert.equal(requireNumberField({ running_tasks: 0 }, 'running_tasks'), 0)
    for (const bad of [{}, { running_tasks: '3' }, { running_tasks: null }, { running_tasks: NaN }, { running_tasks: Infinity }]) {
      assert.throws(() => requireNumberField(bad, 'running_tasks'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    }
  })

  it('requireBooleanField: boolean đạt; thiếu/sai kiểu ném dấu lỗi', () => {
    assert.equal(requireBooleanField({ totp_enabled: true }, 'totp_enabled'), true)
    assert.equal(requireBooleanField({ totp_enabled: false }, 'totp_enabled'), false)
    for (const bad of [{}, { totp_enabled: 'true' }, { totp_enabled: null }, { totp_enabled: 1 }]) {
      assert.throws(() => requireBooleanField(bad, 'totp_enabled'), (e: unknown) => e instanceof Error && isBadResponseError(e.message))
    }
  })

  it('payload hỏng bị xóa khỏi cache GET ở loader có cache (retry gọi lại mạng)', () => {
    const api = readFileSync(new URL('../src/api.ts', import.meta.url), 'utf8')
    const workers = readFileSync(new URL('../src/pages/Workers.api.ts', import.meta.url), 'utf8')
    const settings = readFileSync(new URL('../src/pages/Settings.api.ts', import.meta.url), 'utf8')
    assert.match(api, /invalidateApiCache\('\/api\/environments'\)/)
    assert.match(api, /invalidateApiCache\('\/api\/connect\/inventory'\)/)
    assert.match(workers, /invalidateApiCache\('\/api\/workers'\)/)
    assert.match(settings, /invalidateApiCache\('\/api\/settings'\)/)
    assert.match(settings, /invalidateApiCache\('\/api\/settings\/security'\)/)
    assert.match(settings, /invalidateApiCache\('\/api\/settings\/notifications'\)/)
    assert.match(settings, /invalidateApiCache\('\/api\/settings\/limits'\)/)
  })
})
