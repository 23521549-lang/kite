// Pure-logic tests for the Bench radar series geometry (V5-9c, chuẩn
// Bench v2 §9.3): the radar draws ONLY axes that have data. An axis
// without a score (null = "chưa đủ dữ liệu") is a gap — no polygon
// vertex, no dot (a center dot would read as a real 0). A measured 0
// DOES get its dot at the center. A run with exactly ONE measured axis
// has no polygon (a polygon needs >= 2 points) but that axis must still
// show its dot: before the fix the dot was gated behind the polygon, so
// a one-axis run drew an empty radar while the score card showed 75%.
//
// Run: `node --test web/tests/radar-series.test.ts` from the worktree
// root (Node >= 22; radarSeries.ts imports nothing at runtime, so
// Node's native type-stripping imports the .ts source directly — same
// pattern as worker-form-validation.test.ts).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { radarSeriesGeometry } from '../src/components/radarSeries.ts'

// Fake geometry: x = score fraction * 100, y = axis index, so a dot's
// coordinates name its axis and its clamped fraction exactly.
const point = (i: number, fraction: number): [number, number] => [fraction * 100, i]

describe('radar chỉ vẽ trục có dữ liệu', () => {
  it('một trục có điểm: vẫn có chấm, không có đa giác', () => {
    const geo = radarSeriesGeometry([80, null, null, null, null, null, null, null], point)
    assert.equal(geo.path, null)
    assert.deepEqual(geo.dots, [{ index: 0, x: 80, y: 0 }])
  })

  it('điểm 0 thật: chấm ở tâm, khác hẳn trục chưa đủ dữ liệu', () => {
    const geo = radarSeriesGeometry([0, null, null], point)
    assert.equal(geo.path, null)
    assert.deepEqual(geo.dots, [{ index: 0, x: 0, y: 0 }])
  })

  it('hai trục có điểm: đa giác nối đúng hai trục đó, trục null không tham gia', () => {
    const geo = radarSeriesGeometry([80, null, 60, null], point)
    assert.equal(geo.path, 'M80,0 L60,2 Z')
    assert.deepEqual(geo.dots, [
      { index: 0, x: 80, y: 0 },
      { index: 2, x: 60, y: 2 },
    ])
  })

  it('không trục nào có điểm: không đa giác, không chấm', () => {
    const geo = radarSeriesGeometry([null, null, null], point)
    assert.equal(geo.path, null)
    assert.deepEqual(geo.dots, [])
  })

  it('điểm ngoài [0,100] bị kẹp trước khi vẽ', () => {
    const geo = radarSeriesGeometry([150, -5], point)
    assert.deepEqual(geo.dots, [
      { index: 0, x: 100, y: 0 },
      { index: 1, x: 0, y: 1 },
    ])
  })

  it('NaN là khoảng trống như null: không chấm, path không chứa NaN', () => {
    const geo = radarSeriesGeometry([Number.NaN, 50, null, 100], point)
    assert.deepEqual(geo.dots, [
      { index: 1, x: 50, y: 1 },
      { index: 3, x: 100, y: 3 },
    ])
    assert.equal(geo.path, 'M50,1 L100,3 Z')
    assert.ok(!geo.path?.includes('NaN'))
  })

  it('toàn NaN: không đa giác, không chấm', () => {
    const geo = radarSeriesGeometry([Number.NaN, Number.NaN], point)
    assert.equal(geo.path, null)
    assert.deepEqual(geo.dots, [])
  })

  it('vô cực bị kẹp về biên như điểm ngoài khoảng', () => {
    const geo = radarSeriesGeometry([Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY], point)
    assert.deepEqual(geo.dots, [
      { index: 0, x: 100, y: 0 },
      { index: 1, x: 0, y: 1 },
    ])
  })

  it('đa giác nối các trục có điểm theo đúng thứ tự vòng, nhảy qua trục trống', () => {
    const geo = radarSeriesGeometry([null, 30, null, 60, 90], point)
    assert.equal(geo.path, 'M30,1 L60,3 L90,4 Z')
    assert.deepEqual(geo.dots.map((d) => d.index), [1, 3, 4])
  })

  it('đủ 8 trục: 8 chấm, đa giác khép kín đúng thứ tự trục', () => {
    const geo = radarSeriesGeometry([10, 20, 30, 40, 50, 60, 70, 80], point)
    assert.deepEqual(geo.dots.map((d) => d.index), [0, 1, 2, 3, 4, 5, 6, 7])
    assert.equal(geo.path, 'M10,0 L20,1 L30,2 L40,3 L50,4 L60,5 L70,6 L80,7 Z')
  })

  it('điểm thập phân một chữ số: chấm đúng vị trí phân số', () => {
    const geo = radarSeriesGeometry([66.7, 33.3], point)
    assert.equal(geo.dots.length, 2)
    assert.ok(Math.abs(geo.dots[0].x - 66.7) < 1e-9)
    assert.ok(Math.abs(geo.dots[1].x - 33.3) < 1e-9)
  })
})
