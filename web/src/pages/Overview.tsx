import { Grid, Group, SimpleGrid, Stack, Table, Text, Title, useComputedColorScheme } from '@mantine/core'
import { useMediaQuery } from '@mantine/hooks'
import { useMemo, useState } from 'react'
import type { Activity, WorkerRow } from '../api'
import { Dot, Empty, Loading, Page, StateBadge } from '../components/common'
import { useLanguage, useT, type TFunction } from '../i18n'
import type { OfficeState, Pick, WorkerState } from '../office/scene'
import { go } from '../router'
import { useKite } from '../store'
import { ago, short, usd, useLoad, workerState } from '../util'
import {
  CHAT_INFO_POLL_MS,
  OVERVIEW_POLL_MS,
  brandSpendTotals,
  getChatInfo,
  getGpuQuota,
  getOverview,
  workerQuota,
  type GpuQuota,
} from './Overview.api'
import './overview/Overview.css'
import HubBlock from './overview/HubBlock'
import OfficePanel from './overview/OfficePanel'

function hasWebGL(): boolean {
  try {
    const canvas = document.createElement('canvas')
    return !!(canvas.getContext('webgl2') || canvas.getContext('webgl'))
  } catch {
    return false
  }
}

function officeWorker(w: WorkerRow, task: string | null, gpuQuota: GpuQuota | null | undefined): OfficeState['workers'][number] {
  const st = workerState(w)
  // Compare the raw state field, never the display label: the `workerState()`
  // label changes language after the Gói 0(b) migration (comparing labels breaks in EN mode).
  // This regex matches exactly the condition `workerState()` uses for the starting state.
  const startPhase = String(w.start?.state ?? w.start?.status ?? w.start?.phase ?? '')
  const state: WorkerState =
    w.start?.state === 'error'
      ? 'error'
      : w.alive && w.busy
        ? 'busy'
        : w.alive && !w.draining
          ? 'idle'
          : /start|queue|wait|boot|launch|running/i.test(startPhase) || w.draining
            ? 'starting'
            : 'off'
  return {
    id: w.id,
    type: w.type,
    state,
    stateLabel: st.label,
    model: w.loaded_model ?? w.models[0] ?? '',
    running: w.running,
    slots: w.slots ?? w.concurrency,
    task,
    // The bar's numbers come from GET /api/overview/gpu-quota (seconds the
    // back end parsed), never from parsing the CLI detail string.
    quota: workerQuota(w, gpuQuota),
  }
}

function officeTask(a: Activity, t: TFunction): OfficeState['tasks'][number] {
  const step = [a.step ? t('overview.task.step', { step: a.step }) : null, a.action ? t('overview.task.action', { action: a.action }) : null]
    .filter(Boolean)
    .join(' · ')
  return { id: a.task_id, goal: short(a.goal || a.task_id, 70), worker: a.worker, step: step || null }
}

function taskLine(task: OfficeState['tasks'][number] | undefined): string | null {
  if (!task) return null
  return task.step ? `${task.goal} · ${task.step}` : task.goal
}

function onPick(pick: Pick) {
  if (pick.kind === 'worker') go('/workers')
  else if (pick.kind === 'task') go(`/tasks/${encodeURIComponent(pick.id)}`)
  else if (pick.kind === 'lead') go('/chat')
  else if (pick.kind === 'knowledge') go('/knowledge')
  else if (pick.kind === 'tool') go('/connect')
  else go('/tasks')
}

export default function Overview() {
  const t = useT()
  const { language } = useLanguage()
  const { data, error } = useLoad(getOverview, [], OVERVIEW_POLL_MS)
  // The quota bars' numbers (BE-parsed GPU seconds per Kaggle worker). The
  // endpoint 404s until the overview router is mounted — then there is
  // simply no quota data and no bar, the page itself still renders.
  const gpuQuota = useLoad(getGpuQuota, [], OVERVIEW_POLL_MS)
  const activity = useKite((s) => s.activity)
  const events = useKite((s) => s.events)
  const gatewayUp = useKite((s) => s.gatewayUp)
  const chat = useLoad(getChatInfo, [], CHAT_INFO_POLL_MS)
  const dark = useComputedColorScheme('dark') === 'dark'
  const small = useMediaQuery('(max-width: 48em)')
  const [webgl] = useState(hasWebGL)
  const office = useMemo<OfficeState | null>(() => {
    if (!data) return null
    const tasks = activity.map((a) => officeTask(a, t))
    return {
      workers: data.workers.map((w) => officeWorker(w, taskLine(tasks.find((x) => x.worker === w.id)), gpuQuota.data)),
      tasks,
      chatBusy: (chat.data?.busy ?? 0) > 0,
      leadTask: taskLine(tasks.find((a) => !a.worker)),
      dark,
    }
  }, [data, activity, chat.data?.busy, gpuQuota.data, dark, language])
  if (!data || !office) return <Loading error={error} />
  const quota = data.gpu_quota ?? {}
  const brandSpend = brandSpendTotals(data.workers)
  return (
    <Page title={t('overview.title')}>
      <div className="overview-page">
        <Stack gap="md">
          <SimpleGrid cols={{ base: 2, md: 4 }}>
            <Stat label={t('overview.stat.gateway')} value={data.gateway_up ? t('overview.stat.gateway-on') : t('overview.stat.gateway-off')} color={data.gateway_up ? 'teal' : 'red'} onClick={() => go('/giam-sat')} />
            <Stat label={t('overview.stat.jobs')} value={`${data.queued_jobs} / ${data.running_jobs}`} onClick={() => go('/tasks')} />
            <Stat label={t('overview.stat.spend-today')} value={usd(data.spend.today_usd)} onClick={() => go('/workers')} />
            <Stat label={t('overview.stat.spend-month')} value={usd(data.spend.month_usd)} onClick={() => go('/workers')} />
          </SimpleGrid>
          {brandSpend.length ? (
            <HubBlock title={t('overview.brand-spend.title')} onClick={() => go('/workers')} className="overview-hub">
              {brandSpend.map(([brand, total]) => (
                <Text key={brand} size="sm">
                  <b>{brand}</b>: {usd(total)}
                </Text>
              ))}
            </HubBlock>
          ) : null}
          {Object.keys(quota).length ? (
            <HubBlock title={t('overview.quota.title')} onClick={() => go('/workers')} className="overview-hub">
              {Object.entries(quota).map(([worker, q]) => (
                <Text key={worker} size="sm">
                  <b>{worker}</b>: {q.detail}
                </Text>
              ))}
            </HubBlock>
          ) : null}
          <Grid>
            <Grid.Col span={{ base: 12, lg: 8 }}>
              <OfficePanel office={office} workers={data.workers} quota={gpuQuota.data ?? null} activity={activity} webgl={webgl} small={small} onPick={onPick} />
            </Grid.Col>
            <Grid.Col span={{ base: 12, lg: 4 }}>
              <InfoTab gatewayUp={gatewayUp ?? data.gateway_up} today={data.spend.today_usd} month={data.spend.month_usd} />
            </Grid.Col>
          </Grid>
          <Title order={4}>{t('overview.running.title')}</Title>
          {activity.length ? (
            <Stack gap="xs">
              {activity.map((a) => (
                <HubBlock key={a.task_id} title={a.goal || a.task_id} onClick={() => go(`/tasks/${encodeURIComponent(a.task_id)}`)} className="overview-hub">
                  <Group justify="space-between" wrap="nowrap" align="flex-start">
                    <Text size="sm" c="dimmed" style={{ flex: 1, minWidth: 0 }}>
                      {[
                        a.worker ? t('overview.task.worker', { worker: a.worker }) : null,
                        a.phase
                          ? a.phase === 'fast_path'
                            ? t('overview.phase.fast-path')
                            : a.phase === 'review'
                              ? t('overview.phase.review')
                              : a.phase
                          : null,
                        a.step ? t('overview.task.step', { step: a.step }) : null,
                        a.action ? t('overview.task.action', { action: a.action }) : null,
                        a.since ? t('overview.task.since', { time: ago(a.since) }) : null,
                      ]
                        .filter(Boolean)
                        .join(' · ') || (a.state === 'QUEUED' ? t('overview.running.queued') : t('overview.running.preparing'))}
                    </Text>
                    <StateBadge state={a.state} />
                  </Group>
                </HubBlock>
              ))}
            </Stack>
          ) : (
            <Empty>{t('overview.running.empty')}</Empty>
          )}
          <SimpleGrid cols={{ base: 1, lg: 2 }}>
            <HubBlock title={t('overview.recent-tasks.title')} className="overview-hub">
              {data.tasks.recent.length ? (
                <Table highlightOnHover>
                  <Table.Tbody>
                    {data.tasks.recent.map((t) => (
                      <Table.Tr key={t.task_id} className="clickable" onClick={() => go(`/tasks/${encodeURIComponent(t.task_id)}`)}>
                        <Table.Td>
                          <Text size="sm" lineClamp={1}>
                            {t.goal || t.task_id}
                          </Text>
                        </Table.Td>
                        <Table.Td>
                          <StateBadge state={t.state} />
                        </Table.Td>
                        <Table.Td>
                          <Text size="xs" c="dimmed">
                            {t.created}
                          </Text>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              ) : (
                <Empty>{t('overview.recent-tasks.empty')}</Empty>
              )}
            </HubBlock>
            <HubBlock title={t('overview.recent-events.title')} className="overview-hub">
              {events.length ? (
                <Stack gap={4}>
                  {events.slice(0, 14).map((e, i) => {
                    const taskId = typeof e.record.task_id === 'string' && e.record.task_id ? e.record.task_id : null
                    return (
                      <Text
                        key={i}
                        size="xs"
                        className="mono clickable"
                        lineClamp={1}
                        onClick={() => go(taskId ? `/tasks/${encodeURIComponent(taskId)}` : '/tasks')}
                      >
                        <Text span c="dimmed">
                          {new Date(e.at).toLocaleTimeString('vi-VN', { hour12: false })} {e.file}
                        </Text>{' '}
                        {short(describe(e.record), 160)}
                      </Text>
                    )
                  })}
                </Stack>
              ) : (
                <Empty>{t('overview.recent-events.empty')}</Empty>
              )}
            </HubBlock>
          </SimpleGrid>
        </Stack>
      </div>
    </Page>
  )
}

function describe(record: Record<string, any>): string {
  const bits = [record.tool, record.event, record.worker, record.model, record.task_id ?? record.tag, record.outcome, record.detail]
  const text = bits.filter((b) => b !== undefined && b !== null && b !== '').join(' · ')
  return text || JSON.stringify(record)
}

function Stat({ label, value, color, onClick }: { label: string; value: string; color?: string; onClick?: () => void }) {
  return (
    <HubBlock title={label} onClick={onClick} className="overview-hub">
      <Text fw={700} size="lg" c={color}>
        {value}
      </Text>
    </HubBlock>
  )
}

// Gateway + spend live in this tab beside the office, not as pedestals in it.
function InfoTab({ gatewayUp, today, month }: { gatewayUp: boolean; today: number; month: number }) {
  const t = useT()
  return (
    <HubBlock title={t('overview.info.title')} className="overview-hub">
      <Stack gap="sm">
        <Group justify="space-between" wrap="nowrap" className="clickable" onClick={() => go('/giam-sat')}>
          <Text size="sm">{t('overview.stat.gateway')}</Text>
          <Group gap={6} wrap="nowrap">
            <Dot color={gatewayUp ? 'teal' : 'red'} />
            <Text size="sm">{gatewayUp ? t('overview.stat.gateway-on') : t('overview.stat.gateway-off')}</Text>
          </Group>
        </Group>
        <Group justify="space-between" wrap="nowrap" className="clickable" onClick={() => go('/workers')}>
          <Text size="sm">{t('overview.stat.spend-today')}</Text>
          <Text size="sm" className="mono">
            {usd(today)}
          </Text>
        </Group>
        <Group justify="space-between" wrap="nowrap" className="clickable" onClick={() => go('/workers')}>
          <Text size="sm">{t('overview.stat.spend-month')}</Text>
          <Text size="sm" className="mono">
            {usd(month)}
          </Text>
        </Group>
      </Stack>
    </HubBlock>
  )
}
