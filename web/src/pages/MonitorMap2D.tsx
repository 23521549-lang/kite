// Bản đồ 2D tương đương bản đồ 3D — dùng trên mobile (màn hẹp) và khi WebGL
// không chạy được: cùng 11 node, đường nối BE trả về (indigo #6c6ce5), cùng màu
// trạng thái, bấm node xem chi tiết.
//
// Fit khung (V6-3, vòng 3): viewBox không cố định nữa mà tính từ bao hình của
// node + nhãn (đo bề rộng chữ bằng canvas, kẹp nhãn ở biên vào trong khung)
// nên bản đồ luôn lấp đầy khung và nhãn không bị cắt — kể cả trường hợp C9-1
// (nhãn node thấp nhất "Trình duyệt Kaggle" từng bị viewBox cao 600 cắt mất):
// bao hình tính từ chính nhãn đó nên nó luôn nằm trọn trong khung. Bao hình
// cũng gồm vòng bấm HIT_R (V6-6): viewBox theo halo cũ cắt ~8 đơn vị (~4px)
// vòng bấm của node biên. Cỡ chữ 27 đơn vị: trên điện thoại 390px khung SVG
// rộng 326px → tỉ lệ ~0,46 → chữ hiện ~12,4px, vùng bấm ~46px (bản cũ chữ 13
// chỉ hiện ~6,1px).
// SY=56 giãn dọc hơn SX=48 để nhãn hàng trên không chạm vòng node hàng dưới.
import { useEffect, useMemo, useState } from 'react'
import { useT } from '../i18n'
import { STATUS_COLOR, type ServiceEdge, type ServiceIcon, type ServiceNode } from './Monitor.api'

const LINK = '#6c6ce5'
// Tọa độ bản đồ (x, z) → SVG: x * SX, z * SY (gốc tại Gateway), viewBox bao quanh.
const SX = 48
const SY = 56
const DISC_R = 28
const HALO_R = 34
/** Vùng bấm trong suốt quanh node: đường kính hiện ~46px trên màn 390px. */
const HIT_R = 50
const FONT_SIZE = 27
/** Baseline nhãn dưới tâm node: qua vòng halo + phần chữ nhô trên baseline
 *  (dấu tiếng Việt nhô tới ~0,91× cỡ chữ) + khe hở. */
const LABEL_DY = HALO_R + Math.round(FONT_SIZE * 1.08)
/** Lề quanh bao hình trong viewBox (đơn vị SVG). */
const PAD = 8
const FONT_STACK = "'Be Vietnam Pro', system-ui, -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"

/** Bề rộng chữ của nhãn (đơn vị SVG), đo bằng canvas theo đúng font/weight
 *  của nhãn (lấy weight rộng hơn trong 600/700). Nhân hệ số an toàn 1,05:
 *  lúc đo font web có thể chưa tải xong và canvas đo bằng font dự phòng hẹp
 *  hơn — hệ số này + PAD giữ nhãn thật vẫn nằm trong khung. */
function labelWidth(text: string): number {
  const ctx = document.createElement('canvas').getContext('2d')
  if (!ctx) return text.length * FONT_SIZE * 0.62
  ctx.font = `600 ${FONT_SIZE}px ${FONT_STACK}`
  const w600 = ctx.measureText(text).width
  ctx.font = `700 ${FONT_SIZE}px ${FONT_STACK}`
  const w700 = ctx.measureText(text).width
  return Math.max(w600, w700) * 1.05 + 4
}

function IconGlyph({ icon, color }: { icon: ServiceIcon; color: string }) {
  const stroke = { stroke: color, strokeWidth: 2.4, fill: 'none', strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const }
  switch (icon) {
    case 'arch':
      return (
        <path d="M-10 10 V-2 A10 10 0 0 1 10 -2 V10" {...stroke} />
      )
    case 'browser':
      return (
        <g {...stroke}>
          <rect x="-12" y="-10" width="24" height="20" rx="2" />
          <path d="M-12 -3 H12" />
          <circle cx="-8" cy="-6.5" r="1" fill={color} stroke="none" />
        </g>
      )
    case 'clock':
      return (
        <g {...stroke}>
          <circle r="11" />
          <path d="M0 0 V-7 M0 0 H5" />
        </g>
      )
    case 'database':
      return (
        <g {...stroke}>
          <ellipse cx="0" cy="-8" rx="10" ry="3.5" />
          <path d="M-10 -8 V8 A10 3.5 0 0 0 10 8 V-8 M-10 0 A10 3.5 0 0 0 10 0" />
        </g>
      )
    case 'loop':
      return (
        <g {...stroke}>
          <path d="M8 -6 A10 10 0 1 0 10 2" />
          <path d="M14 -2 L10 4 L4 0" />
        </g>
      )
    case 'server':
      return (
        <g {...stroke}>
          <rect x="-11" y="-11" width="22" height="9" rx="1" />
          <rect x="-11" y="2" width="22" height="9" rx="1" />
          <circle cx="-6" cy="-6.5" r="1" fill={color} stroke="none" />
          <circle cx="-6" cy="6.5" r="1" fill={color} stroke="none" />
        </g>
      )
    case 'chip':
      return (
        <g {...stroke}>
          <rect x="-8" y="-8" width="16" height="16" rx="1" />
          <rect x="-3" y="-3" width="6" height="6" />
          <path d="M-4 -8 V-12 M0 -8 V-12 M4 -8 V-12 M-4 8 V12 M0 8 V12 M4 8 V12 M-8 -4 H-12 M-8 4 H-12 M8 -4 H12 M8 4 H12" />
        </g>
      )
    case 'box':
      return (
        <g {...stroke}>
          <path d="M0 -11 L11 -5 V6 L0 12 L-11 6 V-5 Z M-11 -5 L0 1 L11 -5 M0 1 V12" />
        </g>
      )
    case 'k':
      return (
        <text y="7" textAnchor="middle" fontSize="20" fontWeight="700" fill={color} stroke="none">
          K
        </text>
      )
    case 'book':
      return (
        <g {...stroke}>
          <path d="M0 -9 V11 M0 -9 C-4 -12 -9 -11 -11 -8 V9 C-9 6 -4 7 0 11 M0 -9 C4 -12 9 -11 11 -8 V9 C9 6 4 7 0 11" />
        </g>
      )
    case 'bell':
      return (
        <g {...stroke}>
          <path d="M-9 8 A10 10 0 0 1 9 8 L10 11 H-10 Z" />
          <path d="M-11 13 H11" />
          <circle cx="0" cy="15" r="1.4" fill={color} stroke="none" />
        </g>
      )
  }
}

export default function MonitorMap2D({
  services,
  edges,
  selectedId,
  onSelect,
}: {
  services: ServiceNode[]
  /** Cạnh BE trả về (khi BE chưa trả, Monitor.tsx đưa danh sách dự phòng —
   *  bản sao 18 cạnh chuẩn của BE — nên mảng này không bao giờ rỗng). */
  edges: ServiceEdge[]
  selectedId: string | null
  onSelect: (id: string) => void
}) {
  // Đo lại bề rộng nhãn khi font web tải xong (lần đo đầu có thể dùng font
  // dự phòng — hệ số an toàn trong labelWidth đã bao trường hợp đó, đo lại
  // chỉ để bao hình sát hơn).
  const [fontsReady, setFontsReady] = useState(false)
  useEffect(() => {
    let alive = true
    document.fonts?.ready.then(() => {
      if (alive) setFontsReady(true)
    })
    return () => {
      alive = false
    }
  }, [])
  const layout = useMemo(() => {
    const raw = services.map((s) => ({ s, cx: s.x * SX, cy: s.z * SY, halfW: labelWidth(s.label) / 2 }))
    if (raw.length === 0) return { nodes: [], viewBox: '0 0 100 100' }
    // Khung theo vòng halo của các node ngoài cùng; nhãn dài hơn khung thì
    // kẹp tâm nhãn vào trong khung (chỉ dời chữ, node giữ nguyên) thay vì
    // nới viewBox — nới khung làm mọi thứ nhỏ đi trên mobile.
    const minX0 = Math.min(...raw.map((n) => n.cx)) - HALO_R
    const maxX0 = Math.max(...raw.map((n) => n.cx)) + HALO_R
    const nodes = raw.map((n) => {
      const lo = minX0 + n.halfW
      const hi = maxX0 - n.halfW
      const lx = lo <= hi ? Math.min(Math.max(n.cx, lo), hi) : n.cx
      return { ...n, lx }
    })
    // V6-6: bao hình gồm cả vòng bấm (HIT_R > HALO_R) — viewBox theo halo
    // cắt mất ~8 đơn vị vòng bấm ở node biên/trên cùng, vùng chạm thật của
    // node biên chỉ còn ~44px thay vì ~48px như ghi ở HIT_R.
    const minX = Math.min(minX0, ...nodes.map((n) => n.lx - n.halfW), ...nodes.map((n) => n.cx - HIT_R)) - PAD
    const maxX = Math.max(maxX0, ...nodes.map((n) => n.lx + n.halfW), ...nodes.map((n) => n.cx + HIT_R)) + PAD
    const minY = Math.min(...nodes.map((n) => n.cy)) - HIT_R - PAD
    const maxY = Math.max(...nodes.map((n) => n.cy)) + LABEL_DY + FONT_SIZE * 0.32 + PAD
    const viewBox = `${minX.toFixed(1)} ${minY.toFixed(1)} ${(maxX - minX).toFixed(1)} ${(maxY - minY).toFixed(1)}`
    return { nodes, viewBox }
    // fontsReady: đo lại khi font xong (xem trên).
  }, [services, fontsReady])
  const byId = new Map(layout.nodes.map((n) => [n.s.id, n]))
  const t = useT()
  return (
    <svg viewBox={layout.viewBox} className="monitor-map-2d" role="group" aria-label={t('monitor.map.aria-2d')}>
      {edges.map((edge) => {
        const a = byId.get(edge.from)
        const b = byId.get(edge.to)
        if (!a || !b) return null
        return (
          <g key={`${edge.from}-${edge.to}`}>
            {/* D14: KHÔNG vẽ chấm trắng chạy dọc cạnh — demo 2D chỉ có đường tím trơn. */}
            <line x1={a.cx} y1={a.cy} x2={b.cx} y2={b.cy} stroke={LINK} strokeOpacity={0.65} strokeWidth={3} />
          </g>
        )
      })}
      {layout.nodes.map(({ s, cx, cy, lx }) => {
        const color = STATUS_COLOR[s.status]
        const selected = selectedId === s.id
        return (
          <g
            key={s.id}
            transform={`translate(${cx} ${cy})`}
            onClick={() => onSelect(s.id)}
            style={{ cursor: 'pointer' }}
            role="button"
            aria-label={s.label}
          >
            <circle r={HIT_R} fill="transparent" />
            <circle r={HALO_R} fill="none" stroke={color} strokeOpacity={0.25} strokeWidth={3} />
            <circle r={DISC_R} fill="#17171d" stroke={color} strokeWidth={selected ? 5 : 3.5} />
            <g transform="scale(1.3)">
              <IconGlyph icon={s.icon} color="#e8e8f2" />
            </g>
            {/* Viền tối quanh chữ (paint-order stroke) để nhãn đọc được khi
                cạnh indigo chạy phía sau — cùng vai trò bóng mờ của nhãn 3D. */}
            <text
              x={lx - cx}
              y={LABEL_DY}
              textAnchor="middle"
              fontSize={FONT_SIZE}
              fontWeight={selected ? 700 : 600}
              fill={selected ? '#ffffff' : '#d5d5e0'}
              stroke="#070709"
              strokeWidth={3.5}
              strokeLinejoin="round"
              paintOrder="stroke"
            >
              {s.label}
            </text>
          </g>
        )
      })}
    </svg>
  )
}
