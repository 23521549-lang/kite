// Nhận diện lỗi mạng của fetch (Pha 3 review mẫu form hãng, vòng 3).
//
// Run: `node --test web/tests/network-error.test.ts` from web/.
//
// Lưu form khi mạng hỏng: fetch ném TypeError "Failed to fetch" (Chrome)
// / "NetworkError when attempting to fetch resource" (Firefox) /
// "Load failed" (Safari). Toast lỗi hiện nguyên văn chuỗi đó dưới tiêu
// đề tiếng Việt — người dùng Việt không nhận được lời giải thích nào.
// util.notifyError/useLoad phải nhận diện nhóm lỗi này và hiện câu
// common.network-error theo ngôn ngữ đang chọn thay vì nguyên văn.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { isNetworkFailure } from '../src/networkError.ts'

describe('isNetworkFailure (Pha 3 mẫu form hãng)', () => {
  it('nhận diện chuỗi lỗi fetch của các trình duyệt', () => {
    assert.equal(isNetworkFailure('Failed to fetch'), true)
    assert.equal(isNetworkFailure('NetworkError when attempting to fetch resource.'), true)
    assert.equal(isNetworkFailure('Load failed'), true)
    assert.equal(isNetworkFailure('network request failed'), true)
  })

  it('nhận diện hết hạn chờ + hủy lượt fetch (Pha 3 Việc 4: GET có hạn 30s)', () => {
    assert.equal(isNetworkFailure('signal timed out'), true)
    assert.equal(isNetworkFailure('The operation timed out.'), true)
    assert.equal(isNetworkFailure('The operation was aborted.'), true)
    assert.equal(isNetworkFailure('The user aborted a request.'), true)
  })

  it('không nuốt lỗi máy chủ/lỗi nghiệp vụ', () => {
    assert.equal(isNetworkFailure('sai tên đăng nhập, mật khẩu hoặc mã 2FA'), false)
    assert.equal(isNetworkFailure('lỗi máy chủ nội bộ'), false)
    assert.equal(isNetworkFailure('HTTP 500'), false)
    assert.equal(isNetworkFailure(''), false)
  })

  it('note lỗi trình duyệt đi qua displayErrorText (không hiện "signal timed out" thô)', () => {
    const kaggle = readFileSync(new URL('../src/components/KaggleScreen.tsx', import.meta.url), 'utf8')
    assert.match(kaggle, /setNotice\(displayErrorText\(e instanceof Error \? e\.message : String\(e\)\)\)/)
    assert.doesNotMatch(kaggle, /setNotice\(e instanceof Error \? e\.message : String\(e\)\)/)
  })
})
