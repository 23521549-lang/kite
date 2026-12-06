// Pure geometry for one Bench radar series (chuẩn Bench v2 §9.3): the
// radar draws only the axes that have data. A null value ("chưa đủ dữ
// liệu") is a gap — no polygon vertex and no dot, because a center dot
// would read as a real 0. A measured 0 does get its dot at the center.
// The polygon joins the measured axes in circular order and needs at
// least two of them; with exactly one measured axis there is no polygon
// but the axis still shows its dot (the dot must not be gated behind
// the polygon, or a one-axis run draws an empty radar).
//
// Kept import-free so `node --test web/tests/radar-series.test.ts` can
// load it directly (Node native type-stripping), same pattern as
// pages/workerFormValidation.ts.

export interface RadarDot {
  /** Axis index in the series' values order. */
  index: number
  x: number
  y: number
}

export interface RadarSeriesGeometry {
  /** SVG path joining the measured axes, or null with fewer than 2. */
  path: string | null
  /** One dot per measured axis (null axes get none). */
  dots: RadarDot[]
}

/**
 * Geometry for one series. `point(i, fraction)` maps axis `i` at score
 * fraction 0..1 to SVG coordinates; scores are clamped to [0, 100]
 * before the fraction is taken.
 */
export function radarSeriesGeometry(
  values: (number | null)[],
  point: (index: number, fraction: number) => [number, number],
): RadarSeriesGeometry {
  const dots: RadarDot[] = []
  values.forEach((score, i) => {
    // NaN is a gap like null: Math.min/max propagate NaN, so an
    // unguarded NaN would draw a dot at (NaN, NaN) and poison the path.
    // ±Infinity still clamps to the rim/center through min/max below.
    if (score == null || Number.isNaN(score)) return
    const [x, y] = point(i, Math.max(0, Math.min(100, score)) / 100)
    dots.push({ index: i, x, y })
  })
  const path =
    dots.length < 2 ? null : `M${dots.map((d) => `${d.x},${d.y}`).join(' L')} Z`
  return { path, dots }
}
