// The Kite office at the center of the Overview page: 3D (lazy-loaded) + a 2D fallback of cards.
//
// Interface per the Gói 9 contract: worker (a) imports this with
// `{ office, workers, webgl, small, onPick }`. `workers` (full WorkerRow)
// serves the 2D cards — `office.workers` (WorkerView) lacks the fields for the
// `workerState()` logic + model list + startup error detail. `quota` is the
// back end's parsed GPU quota (GET /api/overview/gpu-quota: used/total
// seconds per Kaggle worker) for the quota bars; `activity` is the live task
// feed for the current-task lines.
import { Badge, Box, Card, Group, SegmentedControl, SimpleGrid, Text } from '@mantine/core'
import { Suspense, lazy, useMemo, useState } from 'react'
import type { Activity, WorkerRow } from '../../api'
import { Dot, Loading } from '../../components/common'
import { useLanguage, useT } from '../../i18n'
import type { OfficeLabels, OfficeState, Pick } from '../../office/scene'
import { go } from '../../router'
import { short, workerState } from '../../util'
import { trimNum, workerQuota, type GpuQuota, type QuotaBar } from '../Overview.api'

// three.js only loads when 3D shows — keep the lazy-import pattern, no static
// three.js import here (Office3D imports its own scene).
const Office3D = lazy(() => import('../../office/Office3D'))

const MODE_KEY = 'kite.overview.mode'
const QUEUE_LIST_MAX = 3 // waiting tasks named on the queue card; the rest fold into "+n nữa"

function savedMode(): '3d' | '2d' {
  try {
    const value = localStorage.getItem(MODE_KEY)
    if (value === '2d' || value === '3d') return value
  } catch {
    /* no storage: the default */
  }
  // Phones start with the cards: five desks on a small screen are hard to read.
  return window.matchMedia?.('(max-width: 640px)').matches ? '2d' : '3d'
}

export default function OfficePanel({
  office,
  workers,
  quota,
  activity,
  webgl,
  small,
  onPick,
}: {
  office: OfficeState | null
  workers: WorkerRow[]
  quota: GpuQuota | null | undefined
  activity: Activity[]
  webgl: boolean
  small: boolean
  onPick: (pick: Pick) => void
}) {
  const t = useT()
  const { language } = useLanguage()
  const [mode, setMode] = useState<'3d' | '2d'>(() => (webgl ? savedMode() : '2d'))
  const quotaText = (q: QuotaBar) =>
    q.unit === 'gpu-hours-week'
      ? t('overview.quota.gpu-hours-week', { used: trimNum(q.used), max: trimNum(q.max) })
      : q.unit === 'usd-month'
        ? t('overview.quota.usd-month', { used: trimNum(q.used), max: trimNum(q.max) })
        : t('overview.quota.usd-day', { used: trimNum(q.used), max: trimNum(q.max) })
  // Labels inside the 3D scene follow the current language — a language change makes
  // `update()` repaint the labels (the scene cache key includes the label strings, so none is missed).
  const labels = useMemo<OfficeLabels>(
    () => ({
      moreTasks: (n) => t('overview.office.more-tasks', { n }),
      aria: t('overview.office.aria'),
      queueTip: t('overview.office.queue-tip'),
      workerTip: t('overview.office.worker-tip'),
      runningSuffix: (running, slots) => t('overview.office.running-suffix', { running, slots }),
      leadTip: t('overview.office.lead-tip'),
      leadName: t('overview.office.lead-name'),
      answering: t('overview.office.answering'),
      waiting: t('overview.office.waiting'),
      queueName: t('overview.office.queue-name'),
      queueWaiting: (n) => t('overview.office.queue-waiting', { n }),
      queueEmpty: t('overview.office.queue-empty'),
      knowledgeName: t('overview.office.knowledge-name'),
      knowledgeTip: t('overview.office.knowledge-tip'),
      toolName: t('overview.office.tool-name'),
      toolTip: t('overview.office.tool-tip'),
      quotaText,
    }),
    [language],
  )
  return (
    <Card withBorder p="xs" className="overview-hub">
      <Group justify="space-between" px={6} pb={6}>
        <Text fw={600}>{t('overview.office.title')}</Text>
        <SegmentedControl
          size="xs"
          data={[
            { value: '3d', label: '3D', disabled: !webgl },
            { value: '2d', label: '2D' },
          ]}
          value={mode}
          onChange={(v) => {
            const next = v === '3d' ? '3d' : '2d'
            setMode(next)
            try {
              localStorage.setItem(MODE_KEY, next)
            } catch {
              /* the choice lasts for this visit only */
            }
          }}
        />
      </Group>
      {!office ? (
        <Loading />
      ) : mode === '3d' ? (
        <Suspense fallback={<Loading label={t('overview.office.loading')} />}>
          <Office3D state={office} labels={labels} onPick={onPick} height={small ? 360 : 500} />
        </Suspense>
      ) : (
        <FlatOffice office={office} workers={workers} quota={quota} activity={activity} quotaText={quotaText} />
      )}
      {!webgl ? (
        <Text size="xs" c="dimmed" px={6} pt={6}>
          {t('overview.office.no-webgl')}
        </Text>
      ) : null}
    </Card>
  )
}

// 2D office — the same nine pedestals as the 3D scene, as cards: the lead,
// one card per worker (with its current task and quota bar when the back end
// returns a real used/max pair), the queue (waiting tasks, cut short), and
// the two stores. Every card opens its page.
function FlatOffice({
  office,
  workers,
  quota,
  activity,
  quotaText,
}: {
  office: OfficeState
  workers: WorkerRow[]
  quota: GpuQuota | null | undefined
  activity: Activity[]
  quotaText: (q: QuotaBar) => string
}) {
  const t = useT()
  const waiting = activity.filter((a) => !a.worker)
  return (
    <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} p={6}>
      <Card withBorder className="clickable" onClick={() => go('/chat')}>
        <Text fw={600}>{t('overview.office.lead-name')}</Text>
        <Text size="sm" c="dimmed" mt={4}>
          {office.chatBusy ? t('overview.office.answering') : t('overview.office.waiting')}
        </Text>
        {office.leadTask ? (
          <Text size="sm" mt={4} lineClamp={1}>
            {office.leadTask}
          </Text>
        ) : null}
      </Card>
      {workers.map((w) => {
        const st = workerState(w)
        const current = activity.find((a) => a.worker === w.id)
        const q = workerQuota(w, quota)
        return (
          <Card key={w.id} withBorder className="clickable" onClick={() => go('/workers')}>
            <Group justify="space-between">
              <Group gap={8}>
                <Dot color={st.color} />
                <Text fw={600}>{w.id}</Text>
              </Group>
              <Badge variant="light" color={st.color}>
                {st.label}
              </Badge>
            </Group>
            <Text size="sm" c="dimmed" mt={4}>
              {w.type} · {w.loaded_model ? t('overview.worker.loading-model', { model: w.loaded_model }) : w.models.slice(0, 3).join(', ')}
            </Text>
            {w.alive && w.busy ? (
              <Text size="sm" mt={4}>
                {t('overview.worker.running', { running: w.running, slots: w.slots ?? w.concurrency })}
              </Text>
            ) : null}
            {current ? (
              <Text size="sm" mt={4} lineClamp={1}>
                {current.goal || current.task_id}
                {current.step ? ` · ${current.step}` : ''}
              </Text>
            ) : null}
            {q ? <QuotaBarView quota={q} text={quotaText(q)} /> : null}
            {w.start?.detail ? (
              <Text size="xs" c="yellow" mt={4}>
                {short(w.start.detail, 140)}
              </Text>
            ) : null}
          </Card>
        )
      })}
      <Card withBorder className="clickable" onClick={() => go('/tasks')}>
        <Text fw={600}>{t('overview.office.queue-name')}</Text>
        <Text size="sm" c="dimmed" mt={4}>
          {waiting.length ? t('overview.office.queue-waiting', { n: waiting.length }) : t('overview.office.queue-empty')}
        </Text>
        {waiting.slice(0, QUEUE_LIST_MAX).map((a) => (
          <Text key={a.task_id} size="sm" mt={4} lineClamp={1}>
            {a.goal || a.task_id}
          </Text>
        ))}
        {waiting.length > QUEUE_LIST_MAX ? (
          <Text size="sm" c="dimmed" mt={4}>
            {t('overview.office.more-tasks', { n: waiting.length - QUEUE_LIST_MAX })}
          </Text>
        ) : null}
      </Card>
      <Card withBorder className="clickable" onClick={() => go('/knowledge')}>
        <Text fw={600}>{t('overview.office.knowledge-name')}</Text>
      </Card>
      <Card withBorder className="clickable" onClick={() => go('/connect')}>
        <Text fw={600}>{t('overview.office.tool-name')}</Text>
      </Card>
    </SimpleGrid>
  )
}

function QuotaBarView({ quota, text }: { quota: QuotaBar; text: string }) {
  const frac = Math.min(1, Math.max(0, quota.used / quota.max))
  return (
    <Box mt={8}>
      <div style={{ height: 6, borderRadius: 3, background: 'rgba(128,128,128,0.25)' }}>
        <div style={{ width: `${frac * 100}%`, height: '100%', borderRadius: 3, background: '#6c6ce5' }} />
      </div>
      <Text size="xs" c="dimmed" mt={2}>
        {text}
      </Text>
    </Box>
  )
}
