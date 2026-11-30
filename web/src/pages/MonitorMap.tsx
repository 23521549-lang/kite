// Khối "Sức khỏe hệ thống": bản đồ node — 3D trên desktop, 2D tương đương trên
// mobile (màn ≤ 640px) hoặc khi WebGL không chạy được. Kèm chú thích màu ngay
// dưới bản đồ.
import { Group, Text } from '@mantine/core'
import { Suspense, lazy, useEffect, useState } from 'react'
import { STATUS_COLOR, STATUS_LABEL, type ServiceEdge, type ServiceNode, type ServiceStatus } from './Monitor.api'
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

const LEGEND: ServiceStatus[] = ['healthy', 'slow', 'error', 'off', 'unknown']

export function MapLegend() {
  return (
    <Group gap="lg" mt="xs" wrap="wrap">
      {LEGEND.map((status) => (
        <Group key={status} gap={6}>
          <span className="monitor-legend-dot" style={{ background: STATUS_COLOR[status] }} />
          <Text size="sm">{STATUS_LABEL[status]}</Text>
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
  /** Cạnh BE trả về (null = chưa có dữ liệu cạnh: vẽ node không có đường nối). */
  edges: ServiceEdge[] | null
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
  // Bản đồ 3D dựng scene 1 lần: remount khi trạng thái node HOẶC danh sách cạnh
  // đổi để màu viền + đường nối cập nhật (cạnh về sau trạng thái, qua fetch).
  const statusKey = services.map((s) => `${s.id}:${s.status}`).join('|')
  const edgeKey = (edges ?? []).map((e) => `${e.from}>${e.to}`).join('|')
  const use2D = small || !webgl
  return (
    <div className="monitor-map">
      {use2D ? (
        <MonitorMap2D services={services} edges={edges ?? []} selectedId={selectedId} onSelect={onSelect} />
      ) : (
        <Suspense fallback={<div className="monitor-map-3d" />}>
          <MonitorMap3D key={`${statusKey}|${edgeKey}`} services={services} edges={edges ?? []} selectedId={selectedId} onSelect={onSelect} />
        </Suspense>
      )}
      <Text size="xs" c="dimmed" mt={4}>
        {use2D ? 'Bấm 1 node để xem chi tiết dịch vụ.' : 'Kéo để xoay, lăn chuột để phóng to — bấm 1 node để xem chi tiết dịch vụ.'}
      </Text>
    </div>
  )
}
