// Unit tests for the Monitor 3D camera fit geometry (lane U5, Pha 4 vòng 3).
//
// Run: `node --test web/tests/monitor-fit.test.ts` from the worktree root.
//
// The fit contract (registered before measuring): for 1 node and for the
// real 11-node layout, at extreme aspects (0.5 portrait, 4.0 ultrawide) and
// four azimuths, the projected bounding points must fill >= 90% of the
// limiting frame dimension and never overflow the frame (<= 100%).
// Projection below is computed independently from the returned
// distance/target — it verifies the camera framing, not the fit algorithm.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { computeFit, type FitNode, type FitVec3 } from '../src/pages/monitorFit.ts'

// Cùng hằng số với MonitorMap3D.tsx (CAMERA_FOV 32, FIT_FILL 0.95, halo
// DISC_RADIUS+0.34, nhãn LABEL_Y/LABEL_HALF_H, biểu tượng ICON_Y/ICON_HALF).
const OPTS = {
  fovDeg: 32,
  fitFill: 0.95,
  haloRadius: 0.89,
  labelY: -1.6,
  labelHalfH: (56 * 0.0088) / 2,
  iconY: 0.14,
  iconHalf: 0.36,
}

// Nửa bề rộng nhãn: công thức dự phòng của measureLabelHalfWidth khi không
// có canvas (text.length * 0.11 + 0.2) — cùng luật MonitorMap3D dùng.
const hw = (label: string) => label.length * 0.11 + 0.2

// SERVICE_DEFS (Monitor.api.ts): 11 node, vị trí cố định.
const DEFS: { id: string; label: string; x: number; z: number }[] = [
  { id: 'gateway', label: 'Gateway', x: 0, z: 0 },
  { id: 'web', label: 'Web', x: -4.6, z: -2.8 },
  { id: 'temporal', label: 'Temporal', x: 4.6, z: -2.8 },
  { id: 'postgres', label: 'Postgres', x: -4.6, z: 2.8 },
  { id: 'relay', label: 'Worker Relay', x: -2.2, z: -4.8 },
  { id: 'runpod', label: 'Worker RunPod', x: 2.2, z: -4.8 },
  { id: 'kaggle', label: 'Worker Kaggle', x: 0, z: 4.8 },
  { id: 'sandbox', label: 'Sandbox Docker', x: 4.6, z: 2.8 },
  { id: 'kaggle-browser', label: 'Trình duyệt Kaggle', x: -2.8, z: 5.8 },
  { id: 'knowledge', label: 'Kho kiến thức', x: -6.2, z: 0 },
  { id: 'ntfy', label: 'ntfy', x: 6.2, z: 0 },
]

function nodes(defs: typeof DEFS): FitNode[] {
  return defs.map((d) => ({ x: d.x, z: d.z, labelHalfW: hw(d.label) }))
}

function baseTarget(defs: typeof DEFS): FitVec3 {
  const xs = defs.flatMap((d) => [d.x - OPTS.haloRadius, d.x + OPTS.haloRadius])
  const zs = defs.flatMap((d) => [d.z - OPTS.haloRadius, d.z + OPTS.haloRadius])
  return {
    x: (Math.min(...xs) + Math.max(...xs)) / 2,
    y: (OPTS.iconY + OPTS.iconHalf + OPTS.labelY - OPTS.labelHalfH) / 2,
    z: (Math.min(...zs) + Math.max(...zs)) / 2,
  }
}

// Hướng nhìn ban đầu (0,10,14.1) chuẩn hóa, xoay quanh trục Y theo azimuth.
function dirAt(azimuthDeg: number): FitVec3 {
  const base = { x: 0, y: 10, z: 14.1 }
  const len = Math.hypot(base.x, base.y, base.z)
  const horizontal = base.z / len
  const a = (azimuthDeg * Math.PI) / 180
  return { x: horizontal * Math.sin(a), y: base.y / len, z: horizontal * Math.cos(a) }
}

const dot = (a: FitVec3, b: FitVec3) => a.x * b.x + a.y * b.y + a.z * b.z
const sub = (a: FitVec3, b: FitVec3): FitVec3 => ({ x: a.x - b.x, y: a.y - b.y, z: a.z - b.z })

/** Chiếu mọi điểm bao (halo 16 điểm + góc nhãn/biểu tượng) lên khung hình:
 *  trả {fillX, fillY} = nửa bề rộng hình chiếu lớn nhất theo mỗi trục
 *  (1.0 = chạm mép khung). */
function projectedFill(defs: typeof DEFS, dir: FitVec3, aspect: number, distance: number, target: FitVec3) {
  const tanV = Math.tan(((OPTS.fovDeg / 2) * Math.PI) / 180)
  const tanH = tanV * aspect
  const theta = Math.atan2(dir.x, dir.z)
  const right: FitVec3 = { x: Math.cos(theta), y: 0, z: -Math.sin(theta) }
  const up: FitVec3 = {
    x: right.y * -dir.z - right.z * -dir.y,
    y: right.z * -dir.x - right.x * -dir.z,
    z: right.x * -dir.y - right.y * -dir.x,
  }
  let fillX = 0
  let fillY = 0
  const visit = (p: FitVec3) => {
    const v = sub(p, target)
    const depth = distance - dot(v, dir)
    assert.ok(depth > 0, `điểm bao nằm sau camera (depth=${depth})`)
    fillX = Math.max(fillX, Math.abs(dot(v, right)) / (depth * tanH))
    fillY = Math.max(fillY, Math.abs(dot(v, up)) / (depth * tanV))
  }
  for (const d of defs) {
    for (let i = 0; i < 16; i++) {
      const a = (i * Math.PI) / 8
      visit({ x: d.x + OPTS.haloRadius * Math.cos(a), y: 0, z: d.z + OPTS.haloRadius * Math.sin(a) })
    }
    for (const sx of [-1, 1]) {
      for (const sy of [-1, 1]) {
        const label: FitVec3 = {
          x: d.x + right.x * sx * hw(d.label) + up.x * sy * OPTS.labelHalfH,
          y: OPTS.labelY + right.y * sx * hw(d.label) + up.y * sy * OPTS.labelHalfH,
          z: d.z + right.z * sx * hw(d.label) + up.z * sy * OPTS.labelHalfH,
        }
        visit(label)
        const icon: FitVec3 = {
          x: d.x + right.x * sx * OPTS.iconHalf + up.x * sy * OPTS.iconHalf,
          y: OPTS.iconY + right.y * sx * OPTS.iconHalf + up.y * sy * OPTS.iconHalf,
          z: d.z + right.z * sx * OPTS.iconHalf + up.z * sy * OPTS.iconHalf,
        }
        visit(icon)
      }
    }
  }
  return { fillX, fillY }
}

function assertFraming(defs: typeof DEFS, aspect: number, azimuth: number) {
  const dir = dirAt(azimuth)
  const fit = computeFit(nodes(defs), dir, aspect, { ...OPTS, baseTarget: baseTarget(defs) })
  assert.ok(fit, `fit null (aspect=${aspect}, azimuth=${azimuth})`)
  const { fillX, fillY } = projectedFill(defs, dir, aspect, fit.distance, fit.target)
  const limiting = Math.max(fillX, fillY)
  assert.ok(limiting <= 1.0, `tràn khung: fillX=${fillX.toFixed(3)} fillY=${fillY.toFixed(3)} (aspect=${aspect}, azimuth=${azimuth}, D=${fit.distance.toFixed(2)})`)
  assert.ok(limiting >= 0.9, `lấp dưới 90%: fillX=${fillX.toFixed(3)} fillY=${fillY.toFixed(3)} (aspect=${aspect}, azimuth=${azimuth}, D=${fit.distance.toFixed(2)})`)
}

describe('computeFit — 11 node thật', () => {
  for (const aspect of [0.5, 1, 16 / 9, 4]) {
    for (const azimuth of [0, 90, 180, 270]) {
      it(`aspect ${aspect.toFixed(2)}, azimuth ${azimuth}°: lấp ≥90%, không tràn`, () => {
        assertFraming(DEFS, aspect, azimuth)
      })
    }
  }
})

describe('computeFit — 1 node', () => {
  const one = [DEFS[0]]
  for (const aspect of [0.5, 1, 16 / 9, 4]) {
    for (const azimuth of [0, 90, 180]) {
      it(`aspect ${aspect.toFixed(2)}, azimuth ${azimuth}°: lấp ≥90%, không tràn`, () => {
        assertFraming(one, aspect, azimuth)
      })
    }
  }
})

describe('computeFit — đầu vào suy biến', () => {
  it('không node → null; aspect ≤ 0/NaN → null', () => {
    const opts = { ...OPTS, baseTarget: baseTarget(DEFS) }
    assert.equal(computeFit([], dirAt(0), 1.5, opts), null)
    assert.equal(computeFit(nodes(DEFS), dirAt(0), 0, opts), null)
    assert.equal(computeFit(nodes(DEFS), dirAt(0), -1, opts), null)
    assert.equal(computeFit(nodes(DEFS), dirAt(0), NaN, opts), null)
  })
})
