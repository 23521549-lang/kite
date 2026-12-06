// % đúng/tổng của kết quả ngoài (chuẩn Bench v2: bộ ngoài chỉ % + đúng/
// tổng) phải nửa-lên CHÍNH XÁC ở biên .x5, khớp BE (bench_criteria làm
// tròn bằng Fraction). Đường float cũ (Math.floor(v*10+0.5)/10 trên
// (passed/total)*100) sai 0,1 ở 261/3000 ca biên m/2000 (vd 11/2000 →
// 0,5 thay vì 0,6). percentFromCounts tính bằng số nguyên nên không có
// bẫy float; test này đối chiếu với phép tính BigInt độc lập.
//
// Run: `node --test web/tests/bench-percent.test.ts` (benchPercent.ts
// không import gì lúc chạy — cùng mẫu radarSeries.ts).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { percentFromCounts } from '../src/pages/benchPercent.ts'

// Nửa-lên 1 chữ số thập phân bằng BigInt: phần mười = floor((2000p + t) / 2t).
function exactPercent(passed: number, total: number): number {
  const tenths = (2000n * BigInt(passed) + BigInt(total)) / (2n * BigInt(total))
  return Number(tenths) / 10
}

describe('percentFromCounts: % nửa-lên chính xác', () => {
  it('các ca biên .x5 mà float làm sai', () => {
    assert.equal(percentFromCounts(11, 2000), 0.6)
    assert.equal(percentFromCounts(59, 2000), 3.0)
    assert.equal(percentFromCounts(103, 2000), 5.2)
    assert.equal(percentFromCounts(987, 2000), 49.4)
  })

  it('giá trị thường và biên 0/100', () => {
    assert.equal(percentFromCounts(1, 3), 33.3)
    assert.equal(percentFromCounts(2, 3), 66.7)
    assert.equal(percentFromCounts(3, 4), 75.0)
    assert.equal(percentFromCounts(0, 5), 0.0)
    assert.equal(percentFromCounts(5, 5), 100.0)
    assert.equal(percentFromCounts(1, 8), 12.5)
  })

  it('đầu vào không hợp lệ trả null, không bịa %', () => {
    assert.equal(percentFromCounts(0, 0), null)
    assert.equal(percentFromCounts(3, 0), null)
    assert.equal(percentFromCounts(-1, 5), null)
    assert.equal(percentFromCounts(6, 5), null)
    assert.equal(percentFromCounts(1.5, 5), null)
    assert.equal(percentFromCounts(Number.NaN, 5), null)
  })

  it('quét toàn bộ biên m/2000 và lưới nhỏ khớp BigInt', () => {
    for (let m = 1; m < 2000; m += 2) {
      assert.equal(percentFromCounts(m, 2000), exactPercent(m, 2000), `${m}/2000`)
      assert.equal(percentFromCounts(2 * m, 4000), exactPercent(2 * m, 4000), `${2 * m}/4000`)
    }
    for (let total = 1; total <= 60; total++) {
      for (let passed = 0; passed <= total; passed++) {
        assert.equal(percentFromCounts(passed, total), exactPercent(passed, total),
          `${passed}/${total}`)
      }
    }
  })

  it('đếm lớn vẫn khớp BigInt (không tràn float ở tử số)', () => {
    const big: [number, number][] = [
      [999999937, 1000000007],
      [123456789, 987654321],
      [499999999, 1000000000],
      [1, 999999999],
      [999999998, 999999999],
    ]
    for (const [passed, total] of big) {
      assert.equal(percentFromCounts(passed, total), exactPercent(passed, total),
        `${passed}/${total}`)
    }
  })
})
