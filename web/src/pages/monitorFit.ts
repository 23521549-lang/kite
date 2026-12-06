// Camera fit của bản đồ Giám sát 3D — module thuần (không THREE) để test node
// khóa được hình học fit (U5 Pha 4 vòng 3). MonitorMap3D.tsx gọi hàm này với
// vị trí node + nửa bề rộng nhãn đo từ canvas; toán trích nguyên từ computeFit
// cũ trong MonitorMap3D.tsx.

export type FitVec3 = { x: number; y: number; z: number }

export type FitNode = {
  x: number
  z: number
  /** Nửa bề rộng hộp nhãn (đơn vị thế giới) — đo từ canvas ở MonitorMap3D. */
  labelHalfW: number
}

export type FitOptions = {
  fovDeg: number
  /** Cảnh lấp tỉ lệ này của chiều giới hạn (margin nhỏ mỗi phía). */
  fitFill: number
  haloRadius: number
  labelY: number
  labelHalfH: number
  iconY: number
  iconHalf: number
  baseTarget: FitVec3
}

const sub = (a: FitVec3, b: FitVec3): FitVec3 => ({ x: a.x - b.x, y: a.y - b.y, z: a.z - b.z })
const dot = (a: FitVec3, b: FitVec3) => a.x * b.x + a.y * b.y + a.z * b.z
const cross = (a: FitVec3, b: FitVec3): FitVec3 => ({
  x: a.y * b.z - a.z * b.y,
  y: a.z * b.x - a.x * b.z,
  z: a.x * b.y - a.y * b.x,
})
const addScaled = (a: FitVec3, b: FitVec3, s: number): FitVec3 => ({
  x: a.x + b.x * s,
  y: a.y + b.y * s,
  z: a.z + b.z * s,
})

/**
 * Tính khoảng cách + tâm nhìn để hộp bao node lấp FIT_FILL của chiều
 * giới hạn và nằm giữa khung, cho hướng nhìn `dir` (từ tâm tới camera,
 * đã chuẩn hóa) và tỉ lệ khung `aspect`. Điểm bao gồm: vòng halo (16 điểm
 * trên đường tròn bán kính ngoài), 4 góc nhãn và 4 góc biểu tượng (sprite
 * luôn quay mặt về camera nên góc tính theo trục phải/lên của camera). Với
 * mỗi điểm p: khoảng cách D phải thỏa D ≥ d + |x|/(tanH·FIT_FILL) và
 * D ≥ d + |y|/(tanV·FIT_FILL), trong đó d/x/y là tọa độ của p trong hệ
 * camera so với tâm nhìn. Sau khi có D, dịch tâm nhìn theo trục
 * phải/lên để tâm hộp chiếu về giữa khung (phối cảnh làm phía gần phình
 * to hơn phía xa nên tâm hộp thế giới không trùng tâm hình chiếu) rồi
 * tính lại D; 3 vòng lặp đủ hội tụ dưới 0,1% khung hình.
 */
export function computeFit(
  nodes: FitNode[],
  dir: FitVec3,
  aspect: number,
  opts: FitOptions,
): { distance: number; target: FitVec3 } | null {
  if (!nodes.length || !(aspect > 0)) return null
  const tanV = Math.tan(((opts.fovDeg / 2) * Math.PI) / 180)
  const tanH = tanV * aspect
  const theta = Math.atan2(dir.x, dir.z)
  const right: FitVec3 = { x: Math.cos(theta), y: 0, z: -Math.sin(theta) }
  const up = cross(right, { x: -dir.x, y: -dir.y, z: -dir.z })
  const eachPoint = (cb: (point: FitVec3) => void) => {
    for (const s of nodes) {
      for (let i = 0; i < 16; i++) {
        const a = (i * Math.PI) / 8
        cb({ x: s.x + opts.haloRadius * Math.cos(a), y: 0, z: s.z + opts.haloRadius * Math.sin(a) })
      }
      for (const sx of [-1, 1]) {
        for (const sy of [-1, 1]) {
          cb(addScaled(addScaled({ x: s.x, y: opts.labelY, z: s.z }, right, sx * s.labelHalfW), up, sy * opts.labelHalfH))
          cb(addScaled(addScaled({ x: s.x, y: opts.iconY, z: s.z }, right, sx * opts.iconHalf), up, sy * opts.iconHalf))
        }
      }
    }
  }
  let target: FitVec3 = { ...opts.baseTarget }
  let distance = 0
  for (let iter = 0; iter < 3; iter++) {
    distance = 0
    eachPoint((point) => {
      const v = sub(point, target)
      const d = dot(v, dir)
      distance = Math.max(distance, d + Math.abs(dot(v, right)) / (tanH * opts.fitFill), d + Math.abs(dot(v, up)) / (tanV * opts.fitFill))
    })
    let minX = Infinity
    let maxX = -Infinity
    let minY = Infinity
    let maxY = -Infinity
    eachPoint((point) => {
      const v = sub(point, target)
      const depth = distance - dot(v, dir)
      const nx = dot(v, right) / (depth * tanH)
      const ny = dot(v, up) / (depth * tanV)
      minX = Math.min(minX, nx)
      maxX = Math.max(maxX, nx)
      minY = Math.min(minY, ny)
      maxY = Math.max(maxY, ny)
    })
    target = addScaled(
      addScaled(target, right, ((minX + maxX) / 2) * distance * tanH),
      up,
      ((minY + maxY) / 2) * distance * tanV,
    )
  }
  // Sàn 2,5 (bằng sàn controls.minDistance ở applyFit): sàn 4 cũ làm cảnh
  // 1 node ở aspect ≥1 chỉ lấp ~84% chiều giới hạn thay vì 95% — khoảng
  // cách fit thật của 1 node là ~3,6 và điểm bao gần nhất vẫn cách camera
  // ~2,5 đơn vị (near plane 0,1) nên sàn 2,5 không đưa camera vào hình học
  // (U5 Pha 4, test monitor-fit).
  return { distance: Math.min(60, Math.max(2.5, distance)), target }
}
