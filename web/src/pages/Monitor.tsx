import { Alert, Anchor, Badge, Card, Group, Stack, Table, Text, Title } from '@mantine/core'
import { useMemo, useState } from 'react'
import { get } from '../api'
import { Empty, Loading, Page } from '../components/common'
import { duration, useLoad } from '../util'
import { useLanguage, useT } from '../i18n'
import { go } from '../router'
import MonitorMap, { MapLegend } from './MonitorMap'
import { translateBeText, translateCheckName } from './Monitor.i18n'
import {
  STATUS_CHIP_VARS,
  STATUS_COLOR,
  THRESHOLD_CHIP_VARS,
  THRESHOLD_STATE_COLOR,
  buildCostRows,
  deriveServices,
  fetchMonitorGraph,
  statusLabel,
  thresholdLabel,
  type AlertsData,
  type DoctorData,
  type MonitorData,
  type ServiceEdge,
} from './Monitor.api'
import './Monitor.css'

// Cạnh dự phòng khi BE chưa trả cạnh (9.7): BẢN SAO NGUYÊN VĂN 18 cạnh có
// hướng của BE (poc/kaggle_worker/web/monitor_api.py: EDGES, chỉ đổi id
// 'kaggle_browser' → 'kaggle-browser' như normalizeMonitorPage) — KHÔNG tự
// bịa thêm cạnh nào. BE trả về thì dùng cạnh BE; BE chưa trả (endpoint chưa
// có / trả rỗng) thì dùng danh sách này để bản đồ không bao giờ mất hết cạnh.
const FALLBACK_EDGES: ServiceEdge[] = [
  { from: 'web', to: 'gateway', label: 'gọi /status + chat', evidence: 'web/app.py: gateway_status() + ctx.gateway' },
  { from: 'web', to: 'temporal', label: 'giao task qua Temporal', evidence: 'backend.py: CodingRun (Temporal workflow) qua ctx.ops()' },
  { from: 'web', to: 'knowledge', label: 'đọc / tìm tài liệu', evidence: 'web/knowledge.py: list_documents; knowledge_index.py: search' },
  { from: 'web', to: 'ntfy', label: 'gửi cảnh báo', evidence: 'web/monitor_alerts.py: _send_alert -> notify.send' },
  { from: 'web', to: 'kaggle-browser', label: 'đặt tự bấm (auto-click)', evidence: 'web/app.py: set_auto_click; browser.py: auto_click_on' },
  { from: 'gateway', to: 'relay', label: 'gọi API relay', evidence: 'relay.py: RelayWorker (gateway gọi OpenAI-compatible API)' },
  { from: 'gateway', to: 'runpod', label: 'gọi pod + quản lý qua RunPod API', evidence: 'pods.py: RunPodClient + PodController' },
  { from: 'gateway', to: 'kaggle', label: 'giao việc + cấp /worker/code', evidence: 'gateway.py: code(); ModelGateway.status()' },
  { from: 'kaggle', to: 'gateway', label: 'long-poll + heartbeat', evidence: 'config.py: pull = long-polls the gateway; gateway: seconds_since_heartbeat' },
  { from: 'runpod', to: 'gateway', label: 'worker trên pod heartbeat', evidence: 'relay.py: gateway.heartbeat (pod chạy cùng code worker relay)' },
  { from: 'relay', to: 'gateway', label: 'heartbeat', evidence: 'relay.py: gateway.heartbeat (beat)' },
  { from: 'sandbox', to: 'gateway', label: 'agent trong sandbox gọi gateway', evidence: 'config.py: SandboxConfig gateway_host; sbx.gateway_asker' },
  { from: 'temporal', to: 'gateway', label: 'hủy request model ở gateway', evidence: 'backend.py: _gateway_cancel' },
  { from: 'temporal', to: 'postgres', label: 'lưu trạng thái workflow', evidence: 'deploy/compose.yaml: temporal dùng DB postgres12' },
  { from: 'temporal', to: 'sandbox', label: 'workflow worker chạy container', evidence: 'backend.py: _docker' },
  { from: 'sandbox', to: 'temporal', label: 'container heartbeat về Temporal', evidence: 'backend.py: chạy container, heartbeating Temporal while it works' },
  { from: 'gateway', to: 'kaggle-browser', label: 'phục vụ trình duyệt Kite', evidence: 'gateway.py: create_app(browser=...); /kite/browser/token' },
  { from: 'kaggle-browser', to: 'kaggle', label: 'mở kaggle.com, bật kernel', evidence: 'doctor.py: trình duyệt Kite cho launch.via browser; launcher.py' },
]

const STATUS_BADGE_COLOR: Record<string, string> = {
  healthy: 'teal',
  slow: 'yellow',
  error: 'red',
  off: 'gray',
  unknown: 'gray',
}

export default function Monitor() {
  const t = useT()
  const { language } = useLanguage()
  const monitor = useLoad(() => get<MonitorData>('/api/monitor'), [], 30000)
  const doctor = useLoad(() => get<DoctorData>('/api/system/doctor'), [], 30000)
  const alerts = useLoad(() => get<AlertsData>('/api/monitor/alerts'), [], 30000)
  // Poll như doctor/monitor/alerts: trạng thái node là sự thật sống — gateway
  // chết giữa chừng hay phiên trình duyệt vừa mở ở trang khác phải đổi node
  // mà không cần tải lại trang (Pha 3 vòng 3: graph không poll nên node đóng
  // băng từ lúc mở trang, double gateway-chết không xuống sau 75s).
  const graph = useLoad(() => fetchMonitorGraph(), [], 30000)
  // Giới hạn toàn hệ cho hàng "Toàn hệ thống" của bảng chi phí (ngưỡng hệ
  // thống như demo §9) đi gộp trong payload monitor-page (graph.data.limits
  // — khối system + progress cùng hình dạng endpoint limits của trang Cài
  // đặt): trang không gọi endpoint limits riêng nữa (V4-8b, tập endpoint
  // khởi tạo không tăng), nhịp cập nhật theo poll 30s của graph như trước.
  const [selectedId, setSelectedId] = useState('gateway')

  // Dịch vụ: BE trả về thì dùng thẳng; chưa có endpoint thì deriveServices suy
  // từ doctor/monitor (fallback, ghi rõ — trạng thái suy ra, không phải đo trực
  // tiếp). Cạnh: ưu tiên cạnh BE trả về; BE chưa trả (null/rỗng) thì dùng
  // FALLBACK_EDGES (bản sao 18 cạnh chuẩn của BE) — bản đồ luôn có cạnh nối.
  // language trong deps: nhãn node/ghi chú/chữ BE dịch theo ngôn ngữ lúc
  // suy (Monitor.api.ts dùng translate()) nên đổi ngôn ngữ phải suy lại.
  const nodes = useMemo(
    () => deriveServices(doctor.data, monitor.data, alerts.data, graph.data?.services ?? null),
    [doctor.data, monitor.data, alerts.data, graph.data, language],
  )
  const edges = useMemo(
    () => (graph.data?.edges?.length ? graph.data.edges : FALLBACK_EDGES),
    [graph.data],
  )
  const selected = nodes.find((n) => n.id === selectedId) ?? nodes[0]
  // Hậu tố tháng của bảng chi phí (D8): tháng hiện tại lúc render — demo ghi
  // "tháng 11/2026" vì đó là tháng lúc demo chụp. Dữ liệu /api/monitor không
  // kèm trường tháng nên không suy tháng từ dữ liệu được; KHÔNG hard-code
  // tháng cố định.
  const costMonth =
    language === 'en'
      ? new Date().toLocaleDateString('en-US', { month: 'long', year: 'numeric' })
      : new Date().toLocaleDateString('vi-VN', { month: 'numeric', year: 'numeric' })
  const rows = useMemo(
    () => (monitor.data ? buildCostRows(monitor.data, alerts.data, graph.data?.limits) : []),
    [monitor.data, alerts.data, graph.data, language],
  )
  const d = doctor.data

  return (
    <Page title={t('monitor.title')}>
      <Stack gap="md">
        <Card withBorder>
          <Group justify="space-between" mb="xs" wrap="wrap">
            <Title order={5}>{t('monitor.health.title-full')}</Title>
            <Text size="xs" c="dimmed" visibleFrom="sm">
              {t('monitor.health.hint-3d')}
            </Text>
            {/* V6-6: bản 2D mobile không xoay/phóng được nhưng vẫn cần gợi ý
                bấm node — gợi ý desktop ẩn ở ≤sm nên mobile không có chữ nào. */}
            <Text size="xs" c="dimmed" hiddenFrom="sm">
              {t('monitor.health.hint-2d')}
            </Text>
          </Group>
          {/* Bản đồ hiện ngay khi mở trang (node ở trạng thái "chưa rõ" cho tới
              khi dữ liệu về, rồi đổi màu tại chỗ) thay vì chờ API xong mới bắt
              đầu tải chunk 3D + dựng cảnh — khung hình đầu không còn bị kéo
              bởi độ trễ của /api/monitor-page + doctor (Việc 8, perf-3d).
              Thẻ chi tiết vẫn chờ dữ liệu như cũ; bố cục cuối không đổi. */}
          <Stack gap="sm">
            <MonitorMap services={nodes} edges={edges} selectedId={selected?.id ?? null} onSelect={setSelectedId} />
            <MapLegend />
            {/* Thẻ chi tiết hiện ngay từ khung hình đầu ở trạng thái "Chưa
                rõ" (deriveServices luôn trả đủ 11 node) rồi cập nhật tại chỗ
                khi dữ liệu về — trước Pha 2 vòng 3 thẻ chờ dữ liệu mới hiện
                (khung xương Loading cao khác thẻ thật) nên thẻ chi phí nhảy
                xuống ~22px lúc dữ liệu về (đo thật trên deploy). Chỉ khi
                mọi nguồn cùng lỗi mới hiện cảnh báo lỗi thay thẻ. Bấm node
                luôn có chi tiết dưới khung (V6-4). */}
            {!d && !monitor.data && !graph.data && (doctor.error ?? monitor.error ?? graph.error) ? (
              <Loading error={doctor.error ?? monitor.error ?? graph.error} label={t('monitor.health.checking')} variant="detail" rows={4} onRetry={() => { monitor.reload(); doctor.reload(); graph.reload() }} />
            ) : selected ? (
              <Card withBorder>
                <Group gap="xs" mb="xs" wrap="wrap">
                  <span className="monitor-legend-dot" style={{ background: STATUS_COLOR[selected.status] }} />
                  {/* Tên node đậm 800 như demo (.mm-detail-name). */}
                  <Text fw={800}>{selected.label}</Text>
                  {/* Badge câu thường như demo ("Khỏe", không IN HOA — D6):
                      Mantine Badge mặc định uppercase, tắt bằng .monitor-badge.
                      Màu chip đúng demo (.sev, nền trong suốt — D14): ghi đè
                      bằng prop vars (STATUS_CHIP_VARS), xem Monitor.api.ts. */}
                  <Badge color={STATUS_BADGE_COLOR[selected.status]} variant="light" className="monitor-badge" vars={() => ({ root: STATUS_CHIP_VARS[selected.status] })}>
                    {statusLabel(selected.status)}
                  </Badge>
                </Group>
                <div className="monitor-detail-grid">
                  <div>
                    <Text className="monitor-detail-label">{t('monitor.detail.latency')}</Text>
                    <Text className="monitor-detail-value">
                      {selected.latencyMs == null ? '—' : `${selected.latencyMs} ms`}
                    </Text>
                  </div>
                  <div>
                    <Text className="monitor-detail-label">{t('monitor.detail.uptime')}</Text>
                    <Text className="monitor-detail-value">
                      {selected.uptimeSeconds == null ? '—' : duration(selected.uptimeSeconds)}
                    </Text>
                  </div>
                  <div>
                    <Text className="monitor-detail-label">{t('monitor.detail.detail')}</Text>
                    {/* D7: cột CHI TIẾT chỉ 1 dòng như demo — nội dung BE thật
                        dài hơn thì cắt bằng … (.monitor-detail-clamp); toàn
                        văn vẫn xem được bằng hover (title). */}
                    <Text className="monitor-detail-value monitor-detail-clamp" title={selected.note ?? undefined}>
                      {selected.note ?? '—'}
                    </Text>
                  </div>
                  <div>
                    <Text className="monitor-detail-label">{t('monitor.detail.last-error')}</Text>
                    {/* Kẹp 1 dòng như CHI TIẾT (D7): lỗi dài xuống dòng làm
                        thẻ cao thêm ~22px lúc dữ liệu về (đo Pha 2 vòng 3:
                        thẻ hiện ngay vẫn nhảy vì cột này) — kẹp + title giữ
                        chiều cao thẻ không đổi desktop; mobile bỏ kẹp
                        (Monitor.css) nên vẫn đọc trọn. */}
                    <Text className="monitor-detail-value monitor-detail-clamp" title={selected.lastError ?? undefined}>
                      {selected.lastError ?? t('monitor.detail.none')}
                    </Text>
                  </div>
                </div>
                {selected.fix ? (
                  <Text size="sm" mt="xs">
                    {t('monitor.health.fix')} <Text span fw={600}>{selected.fix}</Text>
                  </Text>
                ) : null}
                </Card>
              ) : null}
              {(d?.problems ?? []).length ? (
                <Stack gap="xs">
                  {(d?.problems ?? []).map((p, i) => (
                    // Tên kiểm tra + detail/fix là chữ BE (doctor.py) — dịch
                    // theo mẫu khi EN (Monitor.i18n.ts); p.status giữ từ vựng
                    // BE ('lỗi') để chọn màu.
                    <Alert key={i} color={p.status === 'lỗi' ? 'red' : 'yellow'} title={translateCheckName(p.check)} py={6}>
                      <Text size="sm">{translateBeText(p.detail)}</Text>
                      {p.fix ? (
                        <Text size="xs" mt={4}>
                          {t('monitor.health.fix')} <Text span fw={600}>{translateBeText(p.fix)}</Text>
                        </Text>
                      ) : null}
                    </Alert>
                  ))}
                </Stack>
              ) : null}
          </Stack>
        </Card>

        <Card withBorder>
          <Group justify="space-between" mb="xs" wrap="wrap">
            <Title order={5}>{t('monitor.cost.title-full', { month: costMonth })}</Title>
            <Anchor size="sm" onClick={() => go('/settings')}>
              {t('monitor.cost.settings-link')}
            </Anchor>
          </Group>
          {!monitor.data ? (
            <Loading error={monitor.error} variant="table" rows={5} onRetry={monitor.reload} />
          ) : rows.length ? (
            <div className="monitor-table-wrap">
              <Table>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t('monitor.cost.col-worker')}</Table.Th>
                    {/* D9: tiêu đề cột đúng wording demo (catalog §9) — đính chính
                        gap-table §9.4 vốn ghi KHỚP là sai. */}
                    <Table.Th>{t('monitor.cost.col-cost')}</Table.Th>
                    <Table.Th>{t('monitor.cost.col-threshold')}</Table.Th>
                    <Table.Th>{t('monitor.cost.col-state')}</Table.Th>
                    <Table.Th>{t('monitor.cost.col-latest-alert')}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {rows.map((r) => (
                    <Table.Tr key={r.id}>
                      {/* data-label: mobile ≤640px xếp chồng từng hàng thành
                          thẻ (Monitor.css) và hiện nhãn cột bằng ::before —
                          không cuộn ngang, không thanh cuộn, không cắt chữ. */}
                      <Table.Td className="monitor-cost-name">
                        <Text fw={600} size="sm">
                          {r.label}
                        </Text>
                        <Text size="xs" c="dimmed">
                          {r.kind}
                        </Text>
                      </Table.Td>
                      <Table.Td data-label={t('monitor.cost.col-cost')}>
                        <Text size="sm">{r.cost}</Text>
                      </Table.Td>
                      <Table.Td data-label={t('monitor.cost.col-threshold')}>
                        <Text size="sm">{r.threshold}</Text>
                      </Table.Td>
                      {/* Cột trạng thái cần đủ chỗ cho nhãn dài nhất ("Chưa đặt ngưỡng",
                          118px): hẹp hơn là badge bị cắt bằng dấu … ở 768px. */}
                      <Table.Td data-label={t('monitor.cost.col-state')} style={{ minWidth: 150 }}>
                        {/* D10: chỉ sửa casing về câu thường như demo ("Chưa chạm",
                            không IN HOA). Trạng thái 'none' ("Chưa đặt ngưỡng")
                            KHÔNG xóa: đó là trạng thái thật của BE (chưa đặt
                            ngưỡng nào) mà demo không có tương đương — giấu đi
                            là giấu thông tin thật. Màu chip đúng demo (.sev):
                            THRESHOLD_CHIP_VARS; 'none' dùng màu mặc định. */}
                        <Badge color={THRESHOLD_STATE_COLOR[r.thresholdState]} variant="light" className="monitor-badge" vars={() => ({ root: THRESHOLD_CHIP_VARS[r.thresholdState] })}>
                          {thresholdLabel(r.thresholdState)}
                        </Badge>
                      </Table.Td>
                      <Table.Td data-label={t('monitor.cost.col-latest-alert')}>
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
      </Stack>
    </Page>
  )
}
