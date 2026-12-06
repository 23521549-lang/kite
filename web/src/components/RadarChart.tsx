// N-sided radar by axis count (bench-standard §6: 8 axes; the n-gon follows the axes received,
// never hard-codes 8). Overlays at most 2 grids to compare two architectures / two runs.
// An axis without a score (score null) is a GAP, not drawn back to 0: the polygon joins
// straight across the axes that have scores, and an empty axis gets NO dot at all —
// a center dot would read as a real 0. Only a measured 0 draws its dot at the center.
// Colors use currentColor / Mantine vars so they read in both themes; the series use
// Kite accent purple (demo §8: radar fill/stroke #6c6ce5), second series a lighter purple.
import { radarSeriesGeometry } from './radarSeries'

export interface RadarSeries {
  label: string
  /** Scores per axis, same order as `axes`; null = that axis not measured yet. */
  values: (number | null)[]
}

export interface RadarChartProps {
  axes: string[]
  series: RadarSeries[]
  size?: number
  /** Hiện chú giải series dưới radar (mặc định true). Trang Bench tắt:
      demo không có chú giải — tên series đã hiện ở góc phải thẻ. */
  showLegend?: boolean
}

const SERIES_COLORS = ['#6c6ce5', '#a5a5f5']

// Responsive (Thuận, 03/12/2026): the SVG fills its container box
// (width/height 100%, viewBox keeps the square geometry, meet centres
// the drawing), so the Bench card can enlarge the radar to fill the
// space freed by removing the axis-bar table. `size` is now only the
// viewBox coordinate size; the rendered size comes from the parent.
export default function RadarChart({ axes, series, size = 320, showLegend = true }: RadarChartProps) {
  const n = axes.length
  const cx = size / 2
  const cy = size / 2
  const R = size / 2 - 44
  if (n < 3) return null

  const angle = (i: number) => (Math.PI * 2 * i) / n - Math.PI / 2
  const point = (i: number, r: number): [number, number] => [cx + r * Math.cos(angle(i)), cy + r * Math.sin(angle(i))]

  // Background grid: polygons at 25/50/75/100% + axis rays.
  const grid = [0.25, 0.5, 0.75, 1].map((f) =>
    axes
      .map((_, i) => point(i, R * f).join(','))
      .join(' '),
  )

  // One series' drawing (radarSeries.ts): the polygon joins the axes WITH
  // scores in circular order; empty axes do not take part (never drawn back
  // to the center = 0). Dots are drawn per measured axis independently of
  // the polygon, so a run with exactly one measured axis still shows it.

  return (
    <div style={{ color: 'var(--mantine-color-text)', width: '100%', height: '100%', display: 'flex', flexDirection: 'column' }}>
      <svg
        width="100%"
        height="100%"
        viewBox={`0 0 ${size} ${size}`}
        preserveAspectRatio="xMidYMid meet"
        role="img"
        aria-label="Radar chart"
        style={{ display: 'block', flex: 1, minHeight: 0 }}
      >
        {grid.map((pts, gi) => (
          <polygon key={gi} points={pts} fill="none" stroke="currentColor" strokeOpacity={0.18} />
        ))}
        {axes.map((_, i) => {
          const [x, y] = point(i, R)
          return <line key={i} x1={cx} y1={cy} x2={x} y2={y} stroke="currentColor" strokeOpacity={0.18} />
        })}
        {series.map((s, si) => {
          const geo = radarSeriesGeometry(s.values, (i, fraction) => point(i, R * fraction))
          if (geo.dots.length === 0) return null
          const color = SERIES_COLORS[si % SERIES_COLORS.length]
          return (
            <g key={si}>
              {geo.path ? (
                <path d={geo.path} fill={color} fillOpacity={0.15} stroke={color} strokeWidth={2} />
              ) : null}
              {geo.dots.map((dot) => (
                <circle key={dot.index} cx={dot.x} cy={dot.y} r={3} fill={color} />
              ))}
            </g>
          )
        })}
        {axes.map((axis, i) => {
          const [x, y] = point(i, R + 26)
          // A label centred on its axis point overflows the viewBox at the
          // left/right edge (e.g. "Ổn định" on the left); clamp the centre so
          // the whole label stays inside. Half-width is estimated from the
          // label length at fontSize 12.
          const halfW = Math.min(64, axis.length * 3.5 + 4)
          const lx = Math.max(halfW + 2, Math.min(size - halfW - 2, x))
          const ly = Math.max(8, Math.min(size - 8, y))
          return (
            <text key={i} x={lx} y={ly} textAnchor="middle" dominantBaseline="middle" fontSize={12} fill="currentColor">
              {axis}
            </text>
          )
        })}
      </svg>
      {showLegend ? (
        <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', justifyContent: 'center', marginTop: 4 }}>
          {series.map((s, si) => (
            <span key={si} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
              <span
                style={{
                  width: 12,
                  height: 12,
                  background: SERIES_COLORS[si % SERIES_COLORS.length],
                  borderRadius: 2,
                  display: 'inline-block',
                }}
              />
              {s.label}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  )
}
