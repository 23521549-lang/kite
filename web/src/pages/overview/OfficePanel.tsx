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
import { useMediaQuery } from '@mantine/hooks'
import { Suspense, lazy, useMemo, useState, type KeyboardEvent } from 'react'
import type { Activity, WorkerRow } from '../../api'
import { Dot, Loading, useWorkerStateLabel } from '../../components/common'
import { useIdleReady } from '../../idle'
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

/** Keyboard activation for the 2D office cards: they are clickable Cards,
 * not buttons, so Enter/Space must fire the same navigation as a click
 * (the 3D canvas has no keyboard equivalent; the 2D cards are it). */
function activateOnKey(e: KeyboardEvent, fn: () => void) {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    fn()
  }
}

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
  // D-12 (FIX-3, syn): the 3D label sprites overlap and clip at phone width
  // (390px: 5/9 labels cut/overlapping) — phones already default to 2D, but
  // the toggle let the user switch back into the broken view. At <=640px
  // the 3D option is disabled and the 2D cards render instead; desktop 3D
  // is untouched and the saved preference still applies above 640px.
  const narrow = useMediaQuery('(max-width: 640px)')
  const effectiveMode = narrow ? '2d' : mode
  // V4-6: cảnh 3D (three.js ~140KB gzip) chỉ mount khi trình duyệt rảnh —
  // chữ + số liệu của trang hiện trước, chunk 3D không tranh băng thông
  // với chunk trang và các gọi API lúc mở trang. Khung chờ giữ nguyên.
  const idle = useIdleReady()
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
      <Group justify="space-between" px={6} pb={6} wrap="nowrap">
        <Text fw={600}>{t('overview.office.title')}</Text>
        <Group gap="md" wrap="nowrap">
          <Text
            className="ov-block-link"
            role="button"
            tabIndex={0}
            onClick={() => go('/workers')}
            onKeyDown={(e) => activateOnKey(e, () => go('/workers'))}
          >
            {t('overview.link.open-workers')} ›
          </Text>
          <SegmentedControl
          size="xs"
          data={[
            { value: '3d', label: '3D', disabled: !webgl || narrow },
            { value: '2d', label: '2D' },
          ]}
          value={effectiveMode}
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
      </Group>
      {!office ? (
        <Loading variant="block" height={small ? 360 : 500} />
      ) : effectiveMode === '3d' ? (
        idle ? (
          <Suspense fallback={<Loading label={t('overview.office.loading')} variant="block" height={small ? 360 : 500} />}>
            <Office3D state={office} labels={labels} onPick={onPick} height={small ? 360 : 500} />
          </Suspense>
        ) : (
          <Loading label={t('overview.office.loading')} variant="block" height={small ? 360 : 500} />
        )
      ) : (
        <FlatOffice office={office} workers={workers} quota={quota} activity={activity} quotaText={quotaText} />
      )}
      {!webgl ? (
        <Text size="xs" className="ov-dim" px={6} pt={6}>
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
  // Badge trạng thái worker theo ngôn ngữ hiện tại (workers.state.*):
  // st.label của util là chữ VI cứng, hiện sai ở chế độ EN (U5 Pha 4).
  const stateLabel = useWorkerStateLabel()
  const waiting = activity.filter((a) => !a.worker)
  return (
    <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} p={6}>
      <Card
        withBorder
        className="clickable"
        role="button"
        tabIndex={0}
        onClick={() => go('/chat')}
        onKeyDown={(e) => activateOnKey(e, () => go('/chat'))}
      >
        <Text fw={600}>{t('overview.office.lead-name')}</Text>
        <Text size="sm" className="ov-dim" mt={4}>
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
          <Card
            key={w.id}
            withBorder
            className="clickable"
            role="button"
            tabIndex={0}
            onClick={() => go('/workers')}
            onKeyDown={(e) => activateOnKey(e, () => go('/workers'))}
          >
            <Group justify="space-between">
              <Group gap={8}>
                <Dot color={st.color} />
                <Text fw={600}>{w.id}</Text>
              </Group>
              <Badge variant="light" color={st.color}>
                {stateLabel(st.key)}
              </Badge>
            </Group>
            <Text size="sm" className="ov-dim" mt={4}>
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
              <Text size="xs" className="ov-warn" mt={4}>
                {short(w.start.detail, 140)}
              </Text>
            ) : null}
          </Card>
        )
      })}
      <Card
        withBorder
        className="clickable"
        role="button"
        tabIndex={0}
        onClick={() => go('/tasks')}
        onKeyDown={(e) => activateOnKey(e, () => go('/tasks'))}
      >
        <Text fw={600}>{t('overview.office.queue-name')}</Text>
        <Text size="sm" className="ov-dim" mt={4}>
          {waiting.length ? t('overview.office.queue-waiting', { n: waiting.length }) : t('overview.office.queue-empty')}
        </Text>
        {waiting.slice(0, QUEUE_LIST_MAX).map((a) => (
          <Text key={a.task_id} size="sm" mt={4} lineClamp={1}>
            {a.goal || a.task_id}
          </Text>
        ))}
        {waiting.length > QUEUE_LIST_MAX ? (
          <Text size="sm" className="ov-dim" mt={4}>
            {t('overview.office.more-tasks', { n: waiting.length - QUEUE_LIST_MAX })}
          </Text>
        ) : null}
      </Card>
      <Card
        withBorder
        className="clickable"
        role="button"
        tabIndex={0}
        onClick={() => go('/knowledge')}
        onKeyDown={(e) => activateOnKey(e, () => go('/knowledge'))}
      >
        <Text fw={600}>{t('overview.office.knowledge-name')}</Text>
      </Card>
      <Card
        withBorder
        className="clickable"
        role="button"
        tabIndex={0}
        onClick={() => go('/connect')}
        onKeyDown={(e) => activateOnKey(e, () => go('/connect'))}
      >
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
      <Text size="xs" className="ov-dim" mt={2}>
        {text}
      </Text>
    </Box>
  )
}
