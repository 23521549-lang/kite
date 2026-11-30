// Trang Worker: lưới khung worker — 3 cột desktop, 2 tablet, 1 mobile, mọi
// khung cùng kích thước. Không khung chi phí/biểu đồ, không dòng tóm tắt.
import './Workers.css'
import { ActionIcon, Alert, Badge, Button, Card, Group, Menu, Modal, Progress, Stack, Switch, Text } from '@mantine/core'
import { IconBrowser, IconDotsVertical, IconPlayerPlay, IconPlayerStop, IconSettings, IconTrash } from '@tabler/icons-react'
import { useState } from 'react'
import KaggleScreen from '../components/KaggleScreen'
import { Dot, Empty, Loading, Page, useWorkerStateLabel } from '../components/common'
import { useT } from '../i18n'
import { go } from '../router'
import { attempt, notifyError, useLoad, workerState } from '../util'
import type { WorkerRow } from './Workers.api'
import {
  deleteWorker,
  displayModel,
  fmtHours,
  fmtUsd,
  getGpuQuota,
  listWorkers,
  openKaggleBrowser,
  parseGpuQuota,
  runpodHours,
  setWorkerAuto,
  startWorker,
  stopWorker,
  usdCap,
  workerKind,
} from './Workers.api'
import WorkerForm from './WorkerForm'

export default function Workers({ parts }: { parts: string[] }) {
  const t = useT()
  const { data, error, reload } = useLoad(listWorkers, [], 5000)
  const quota = useLoad(getGpuQuota, [], 60000)
  const [browserWorker, setBrowserWorker] = useState<string | null>(null)
  if (!data) return <Loading error={error} />
  if (parts[0] === 'new') return <WorkerForm key="new" mode="new" />
  const editing = parts[0] ? data.workers.find((w) => w.id === parts[0]) : undefined
  if (editing) return <WorkerForm key={editing.id} mode="edit" workerId={editing.id} />
  return (
    <div className="workers-page">
      <Page title={t('workers.title')} actions={<Button onClick={() => go('/workers/new')}>{t('workers.create')}</Button>}>
        {!data.gateway_up ? <Alert color="red">{t('workers.gateway-down')}</Alert> : null}
        {data.workers.length ? (
          <div className="workers-grid">
            {data.workers.map((w) => (
              <WorkerCard
                key={w.id}
                worker={w}
                quotaDetail={quota.data?.[w.id]?.detail}
                onChanged={reload}
                onBrowser={() => {
                  setBrowserWorker(w.id)
                  void attempt(() => openKaggleBrowser(w.id))
                }}
              />
            ))}
          </div>
        ) : (
          <Empty>Chưa có worker nào — bấm “Tạo worker” để thêm.</Empty>
        )}
        <Modal opened={!!browserWorker} onClose={() => setBrowserWorker(null)} title={t('workers.kaggle-browser')} size="90%" keepMounted={false}>
          {browserWorker ? <KaggleScreen worker={browserWorker} /> : null}
        </Modal>
      </Page>
    </div>
  )
}

function WorkerCard({
  worker: w,
  quotaDetail,
  onChanged,
  onBrowser,
}: {
  worker: WorkerRow
  quotaDetail?: string
  onChanged: () => void
  onBrowser: () => void
}) {
  const workerStateLabel = useWorkerStateLabel()
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [starting, setStarting] = useState(false)
  const st = workerState(w)
  const kind = workerKind(w)
  const label = w.label || w.id

  async function toggleSwitch(on: boolean) {
    if (kind === 'api') {
      await attempt(() => (on ? startWorker(w.id) : stopWorker(w.id)))
    } else {
      await attempt(() => setWorkerAuto(w.id, on))
    }
    onChanged()
  }

  async function confirmDelete() {
    setDeleting(true)
    try {
      await deleteWorker(w.id)
      setDeleteOpen(false)
      onChanged()
    } catch (e) {
      notifyError(e)
    } finally {
      setDeleting(false)
    }
  }

  return (
    <Card withBorder padding="md" className="worker-card">
      <Group justify="space-between" wrap="nowrap">
        <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
          <Dot color={st.color} />
          <Text fw={600} truncate>
            {label}
          </Text>
          <Badge variant="outline" size="sm" style={{ flexShrink: 0 }}>
            {w.brand}
          </Badge>
        </Group>
        <Badge color={st.color} variant="light" style={{ flexShrink: 0 }}>
          {workerStateLabel(st.key)}
        </Badge>
      </Group>

      <Text size="sm" c="dimmed" mt="xs">
        Model · <span className="workers-mono">{displayModel(w)}</span>
      </Text>

      <Stack gap={4} mt="sm">
        <MetricCell worker={w} quotaDetail={quotaDetail} />
      </Stack>

      <Group justify="space-between" wrap="nowrap" className="worker-card-foot">
        <Switch
          size="sm"
          label={kind === 'api' ? 'Bật' : 'Tự động'}
          checked={kind === 'api' ? w.switch.on : w.switch.auto}
          onChange={(e) => void toggleSwitch(e.currentTarget.checked)}
          aria-label={kind === 'api' ? `Bật/tắt worker ${label}` : `Tự động bật worker ${label}`}
        />
        <Menu position="top-end" withinPortal>
          <Menu.Target>
            <ActionIcon variant="subtle" aria-label={`Tùy chọn worker ${label}`}>
              <IconDotsVertical size={18} />
            </ActionIcon>
          </Menu.Target>
          <Menu.Dropdown>
            <Menu.Item leftSection={<IconSettings size={14} />} onClick={() => go(`/workers/${w.id}`)}>
              Cấu hình
            </Menu.Item>
            {kind === 'kaggle' ? (
              <Menu.Item leftSection={<IconBrowser size={14} />} onClick={onBrowser}>
                Trình duyệt Kaggle
              </Menu.Item>
            ) : null}
            {kind === 'runpod' ? (
              <Menu.Item
                leftSection={w.alive ? <IconPlayerStop size={14} /> : <IconPlayerPlay size={14} />}
                disabled={starting}
                onClick={async () => {
                  setStarting(true)
                  try {
                    await attempt(() => (w.alive ? stopWorker(w.id) : startWorker(w.id)))
                  } finally {
                    setStarting(false)
                    onChanged()
                  }
                }}
              >
                {w.alive ? 'Dừng' : 'Bật ngay'}
              </Menu.Item>
            ) : null}
            <Menu.Divider />
            <Menu.Item color="red" leftSection={<IconTrash size={14} />} onClick={() => setDeleteOpen(true)}>
              Xóa
            </Menu.Item>
          </Menu.Dropdown>
        </Menu>
      </Group>

      <Modal opened={deleteOpen} onClose={() => setDeleteOpen(false)} title={`Xóa worker ${label}?`} centered>
        <Stack>
          <Text size="sm">Worker sẽ dừng nhận việc và bị xóa khỏi danh sách.</Text>
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setDeleteOpen(false)}>
              Hủy
            </Button>
            <Button color="red" loading={deleting} onClick={() => void confirmDelete()}>
              Xóa worker
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Card>
  )
}

/** Đúng một ô số liệu theo loại worker. */
function MetricCell({ worker: w, quotaDetail }: { worker: WorkerRow; quotaDetail?: string }) {
  const kind = workerKind(w)
  if (kind === 'kaggle') {
    const parsed = parseGpuQuota(quotaDetail)
    if (parsed) {
      const pct = Math.round((parsed.remaining / parsed.total) * 100)
      return (
        <Stack gap={4}>
          <Text size="sm">
            Quota GPU còn lại {fmtHours(parsed.remaining)} · {pct}%
          </Text>
          <Progress value={pct} size="sm" color="indigo" aria-label={`Quota GPU còn lại ${pct}%`} />
        </Stack>
      )
    }
    return <Text size="sm">{quotaDetail ? `Quota GPU: ${quotaDetail}` : 'Quota GPU: chưa đọc được'}</Text>
  }
  if (kind === 'runpod') {
    const hours = runpodHours(w)
    return <Text size="sm">{hours ? `${fmtHours(hours.remaining)} / ${fmtHours(hours.total)}` : 'Không giới hạn'}</Text>
  }
  const cap = usdCap(w)
  return (
    <Text size="sm">
      {cap ? `Còn lại trong trần ${fmtUsd(Math.max(0, cap.cap - cap.spent))} / ${fmtUsd(cap.cap)}` : 'Không giới hạn'}
    </Text>
  )
}
