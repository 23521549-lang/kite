import { Alert, Badge, Button, Card, Code, Group, Stack, Table, Text, Title } from '@mantine/core'
import { useMemo, useState } from 'react'
import { get } from '../api'
import { Empty, Loading, Page } from '../components/common'
import { duration, useLoad } from '../util'
import { useT } from '../i18n'
import MonitorAlerts from './MonitorAlerts'
import MonitorMap, { MapLegend } from './MonitorMap'
import {
  STATUS_LABEL,
  THRESHOLD_STATE_COLOR,
  THRESHOLD_STATE_LABEL,
  buildCostRows,
  deriveServices,
  fetchMonitorGraph,
  type AlertsData,
  type DoctorData,
  type MonitorData,
} from './Monitor.api'
import './Monitor.css'

const STATUS_BADGE_COLOR: Record<string, string> = {
  healthy: 'teal',
  slow: 'yellow',
  error: 'red',
  off: 'gray',
  unknown: 'gray',
}

export default function Monitor() {
  const t = useT()
  const monitor = useLoad(() => get<MonitorData>('/api/monitor'), [], 30000)
  const doctor = useLoad(() => get<DoctorData>('/api/system/doctor'), [], 30000)
  const alerts = useLoad(() => get<AlertsData>('/api/monitor/alerts'), [], 30000)
  const graph = useLoad(() => fetchMonitorGraph(), [])
  const [selectedId, setSelectedId] = useState('gateway')

  // Dịch vụ: BE trả về thì dùng thẳng; chưa có endpoint thì deriveServices suy
  // từ doctor/monitor (fallback, ghi rõ — trạng thái suy ra, không phải đo trực
  // tiếp). Cạnh: CHỈ render cạnh BE trả về; null = chưa có dữ liệu cạnh, bản đồ
  // vẽ node không có đường nối (không bịa thêm cạnh nào).
  const nodes = useMemo(
    () => deriveServices(doctor.data, monitor.data, alerts.data, graph.data?.services ?? null),
    [doctor.data, monitor.data, alerts.data, graph.data],
  )
  const edges = graph.data?.edges ?? null
  const selected = nodes.find((n) => n.id === selectedId) ?? nodes[0]
  const rows = useMemo(
    () => (monitor.data ? buildCostRows(monitor.data, alerts.data) : []),
    [monitor.data, alerts.data],
  )
  const d = doctor.data
  const failed = d?.fail ?? 0
  const warned = d?.warn ?? 0

  return (
    <Page title={t('monitor.title')}>
      <Stack gap="md">
        <Card withBorder>
          <Group justify="space-between" mb="xs">
            <Title order={5}>Sức khỏe hệ thống</Title>
            <Group gap="xs">
              <Badge color={failed ? 'red' : warned ? 'yellow' : 'teal'} variant="light">
                {failed ? t('monitor.health.errors', { n: failed }) : warned ? t('monitor.health.warnings', { n: warned }) : t('monitor.health.ok')}
              </Badge>
              <Button size="xs" variant="subtle" onClick={doctor.reload}>
                {t('monitor.health.recheck')}
              </Button>
            </Group>
          </Group>
          {!d && !monitor.data ? (
            <Loading error={doctor.error ?? monitor.error} label={t('monitor.health.checking')} />
          ) : (
            <Stack gap="sm">
              <MonitorMap services={nodes} edges={edges} selectedId={selected?.id ?? null} onSelect={setSelectedId} />
              {edges === null ? (
                <Text size="xs" c="dimmed">
                  Chưa có dữ liệu cạnh từ BE — bản đồ hiện node không có đường nối (fallback: endpoint /api/monitor-page chưa trả cạnh).
                </Text>
              ) : null}
              <MapLegend />
              {selected ? (
                <Card withBorder>
                  <Group gap="xs" mb="xs" wrap="wrap">
                    <Text fw={600}>{selected.label}</Text>
                    <Badge color={STATUS_BADGE_COLOR[selected.status]} variant="light">
                      {STATUS_LABEL[selected.status]}
                    </Badge>
                  </Group>
                  <Stack gap={4}>
                    <Text size="sm">
                      Phản hồi: {selected.latencyMs == null ? '—' : `${selected.latencyMs} ms`}
                    </Text>
                    <Text size="sm">
                      Thời gian chạy: {selected.uptimeSeconds == null ? '—' : duration(selected.uptimeSeconds)}
                    </Text>
                    <Text size="sm">
                      Lỗi gần nhất: {selected.lastError ?? '—'}
                    </Text>
                    {selected.fix ? (
                      <Text size="sm">
                        {t('monitor.health.fix')} <Code>{selected.fix}</Code>
                      </Text>
                    ) : null}
                    {selected.note ? (
                      <Text size="xs" c="dimmed">
                        {selected.note}
                      </Text>
                    ) : null}
                  </Stack>
                </Card>
              ) : null}
              {(d?.problems ?? []).length ? (
                <Stack gap="xs">
                  {(d?.problems ?? []).map((p, i) => (
                    <Alert key={i} color={p.status === 'lỗi' ? 'red' : 'yellow'} title={p.check} py={6}>
                      <Text size="sm">{p.detail}</Text>
                      {p.fix ? (
                        <Text size="xs" mt={4}>
                          {t('monitor.health.fix')} <Code>{p.fix}</Code>
                        </Text>
                      ) : null}
                    </Alert>
                  ))}
                </Stack>
              ) : null}
            </Stack>
          )}
        </Card>

        <Card withBorder>
          <Title order={5} mb="xs">
            Chi phí, ngưỡng &amp; cảnh báo
          </Title>
          {!monitor.data ? (
            <Loading error={monitor.error} />
          ) : rows.length ? (
            <div className="monitor-table-wrap">
              <Table>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>Worker / dịch vụ</Table.Th>
                    <Table.Th>Chi phí &amp; cách tính / mức dùng</Table.Th>
                    <Table.Th>Ngưỡng cảnh báo đã đặt</Table.Th>
                    <Table.Th>Trạng thái so với ngưỡng</Table.Th>
                    <Table.Th>Cảnh báo gần nhất</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {rows.map((r) => (
                    <Table.Tr key={r.id}>
                      <Table.Td>
                        <Text fw={600} size="sm">
                          {r.label}
                        </Text>
                        <Text size="xs" c="dimmed">
                          {r.kind}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm">{r.cost}</Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm">{r.threshold}</Text>
                      </Table.Td>
                      {/* Cột trạng thái cần đủ chỗ cho nhãn dài nhất ("Chưa đặt ngưỡng",
                          118px): hẹp hơn là badge bị cắt bằng dấu … ở 768px. */}
                      <Table.Td style={{ minWidth: 150 }}>
                        <Badge color={THRESHOLD_STATE_COLOR[r.thresholdState]} variant="light">
                          {THRESHOLD_STATE_LABEL[r.thresholdState]}
                        </Badge>
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm">{r.latestAlert}</Text>
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </div>
          ) : (
            <Empty>{t('monitor.cost.empty')}</Empty>
          )}
        </Card>

        <MonitorAlerts />
      </Stack>
    </Page>
  )
}
