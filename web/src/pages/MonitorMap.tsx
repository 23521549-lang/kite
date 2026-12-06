// Khối "Sức khỏe hệ thống": bản đồ node — 3D trên desktop, 2D tương đương trên
// mobile (màn ≤ 640px) hoặc khi WebGL không chạy được. Kèm chú thích màu ngay
// dưới bản đồ.
import { Group, Text } from '@mantine/core'
import { Suspense, lazy, useEffect, useState } from 'react'
import { useLanguage, useT } from '../i18n'
import { useIdleReady } from '../idle'
import { STATUS_COLOR, statusLabel, type ServiceEdge, type ServiceNode, type ServiceStatus } from './Monitor.api'
import MonitorMap2D from './MonitorMap2D'

const MonitorMap3D = lazy(() => import('./MonitorMap3D'))

function webglAvailable(): boolean {
  try {
    const canvas = document.createElement('canvas')
    return !!(canvas.getContext('webgl2') || canvas.getContext('webgl'))
  } catch {
    return false
  }
}

const LEGEND: ServiceStatus[] = ['healthy', 'slow', 'error', 'off']

export function MapLegend() {
  return (
    // Không mt riêng: Monitor.tsx đặt chú thích trong Stack gap="sm" nên
    // khoảng cách trên đã có; mt="xs" cũ cộng dồn thành khoảng trống thừa
    // giữa bản đồ và chú thích (V6-2).
    <Group gap="lg" wrap="wrap">
      {LEGEND.map((status) => (
        <Group key={status} gap={6}>
          <span className="monitor-legend-dot" style={{ background: STATUS_COLOR[status] }} />
          {/* Chữ chú giải 12px như demo (.monmap-legend 12,5px). */}
          <Text size="xs">{statusLabel(status)}</Text>
        </Group>
      ))}
    </Group>
  )
}

export default function MonitorMap({
  services,
  edges,
  selectedId,
  onSelect,
}: {
  services: ServiceNode[]
  /** Cạnh BE trả về; khi BE chưa trả, Monitor.tsx đưa danh sách dự phòng
   *  (bản sao 18 cạnh chuẩn của BE) nên prop này không bao giờ rỗng. */
  edges: ServiceEdge[]
  selectedId: string | null
  onSelect: (id: string) => void
}) {
  const [small, setSmall] = useState(() => window.matchMedia?.('(max-width: 640px)').matches ?? false)
  const [webgl] = useState(() => webglAvailable())
  useEffect(() => {
    const mq = window.matchMedia('(max-width: 640px)')
    const onChange = () => setSmall(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])
  // Bản đồ 3D dựng cảnh 1 lần rồi cập nhật tại chỗ khi trạng thái node hoặc
  // danh sách cạnh đổi (đổi màu viền, vẽ lại đường nối — cạnh về sau trạng
  // thái, qua fetch): không remount nên camera không bị reset mỗi vòng poll
  // và không tốn chi phí dựng lại cảnh (Việc 8, perf-3d).
  const use2D = small || !webgl
  // Nhãn sprite 3D vẽ từ chữ lúc dựng cảnh: đổi ngôn ngữ thì dựng lại cảnh
  // (key theo language) để nhãn node đổi theo — applyData chỉ đổi màu/cạnh.
  const { language } = useLanguage()
  // V4-6: như văn phòng 3D ở Tổng quan — cảnh 3D chỉ mount khi trình duyệt
  // rảnh, số liệu + bảng trạng thái hiện trước, three.js không nằm trên
  // đường tải đầu của trang.
  const idle = useIdleReady()
  return (
    <div className="monitor-map">
      {use2D ? (
        <MonitorMap2D services={services} edges={edges} selectedId={selectedId} onSelect={onSelect} />
      ) : idle ? (
        <Suspense fallback={<Map3DSkeleton />}>
          <MonitorMap3D key={language} services={services} edges={edges} selectedId={selectedId} onSelect={onSelect} />
        </Suspense>
      ) : (
        <Map3DSkeleton />
      )}
    </div>
  )
}

/** Khung xương bản đồ 3D lúc chờ rảnh/tải chunk three.js (Việc 4): giữ
 * đúng hộp .monitor-map-3d (tỉ lệ 8/5) với shimmer + chấm node giữ chỗ,
 * cùng ngôn ngữ với .ov-skel-office ở Tổng quan — trước đây là div trống
 * đen trơ. Chấm trang trí aria-hidden; container mang role="status". */
function Map3DSkeleton() {
  const t = useT()
  return (
    <div className="monitor-map-3d monitor-map-skel" role="status" aria-label={t('common.loading')}>
      {[
        { left: '18%', top: '30%' },
        { left: '38%', top: '18%' },
        { left: '50%', top: '42%' },
        { left: '66%', top: '24%' },
        { left: '80%', top: '46%' },
        { left: '30%', top: '62%' },
        { left: '58%', top: '68%' },
      ].map((pos, i) => (
        <span key={i} className="monitor-map-skel-node" style={pos} aria-hidden="true" />
      ))}
    </div>
  )
}
