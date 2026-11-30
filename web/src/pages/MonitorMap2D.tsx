// Bản đồ 2D tương đương bản đồ 3D — dùng trên mobile (màn hẹp) và khi WebGL
// không chạy được: cùng 11 node, đường nối BE trả về (indigo #6c6ce5), cùng màu
// trạng thái, bấm node xem chi tiết.
import { STATUS_COLOR, type ServiceEdge, type ServiceIcon, type ServiceNode } from './Monitor.api'

// Cao 640 (khong phai 600): nhan cua node thap nhat ("Trinh duyet Kaggle",
// z=5.8 -> tam y=566.8, nhan o y=610.8 + chu ~13) phai nam tron trong
// viewBox — voi 600 nhan nay bi cat mat (C9-1, 30/11/2026).
const LINK = '#6c6ce5'
// Tọa độ bản đồ (x, z) → SVG: x * 46 + 330, z * 46 + 300.
const SX = 46
const SY = 46
const OX = 330
const OY = 300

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
  /** Cạnh BE trả về ([] = chưa có dữ liệu cạnh: vẽ node không có đường nối). */
  edges: ServiceEdge[]
  selectedId: string | null
  onSelect: (id: string) => void
}) {
  const byId = new Map(services.map((s) => [s.id, s]))
  return (
    <svg viewBox="0 0 660 640" className="monitor-map-2d" role="group" aria-label="Bản đồ sức khỏe hệ thống 2D">
      {edges.map((edge, i) => {
        const a = byId.get(edge.from)
        const b = byId.get(edge.to)
        if (!a || !b) return null
        const x1 = a.x * SX + OX
        const y1 = a.z * SY + OY
        const x2 = b.x * SX + OX
        const y2 = b.z * SY + OY
        return (
          <g key={`${edge.from}-${edge.to}`}>
            <line x1={x1} y1={y1} x2={x2} y2={y2} stroke={LINK} strokeOpacity={0.55} strokeWidth={2} />
            <circle r={4.5} fill="#ffffff">
              <animateMotion dur={`${2.6 + (i % 3) * 0.7}s`} repeatCount="indefinite" path={`M${x1} ${y1} L${x2} ${y2}`} />
            </circle>
          </g>
        )
      })}
      {services.map((s) => {
        const cx = s.x * SX + OX
        const cy = s.z * SY + OY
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
            <circle r={34} fill="none" stroke={color} strokeOpacity={0.25} strokeWidth={3} />
            <circle r={26} fill="#17171d" stroke={color} strokeWidth={selected ? 4 : 3} />
            <IconGlyph icon={s.icon} color="#e8e8f2" />
            <text y={44} textAnchor="middle" fontSize={13} fontWeight={selected ? 700 : 600} fill={selected ? '#ffffff' : '#d5d5e0'}>
              {s.label}
            </text>
          </g>
        )
      })}
    </svg>
  )
}
