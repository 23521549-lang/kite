import { Card, Grid, Group, SimpleGrid, Stack, Text, useComputedColorScheme } from '@mantine/core'
import { useMediaQuery } from '@mantine/hooks'
import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { get, type Activity, type TaskRow, type WorkerRow } from '../api'
import { Empty, Loading, Page, useWorkerStateLabel } from '../components/common'
import { useLanguage, useT, type TFunction } from '../i18n'
import type { OfficeState, Pick, WorkerState } from '../office/scene'
import { go } from '../router'
import { useKite, type LiveEvent } from '../store'
import { gatewayStatusSignature, short, useLoad, workerState, type WorkerStateKey } from '../util'
import { createMinGapCoalescer, createSingleFlight } from '../pollLogic'
import { requireNumberField } from '../responseShapeLogic'
import {
  BRAND_SPEND_POLL_MS,
  CHAT_INFO_POLL_MS,
  GPU_QUOTA_POLL_MS,
  OVERVIEW_MAIN_POLL_MS,
  OVERVIEW_POLL_MS,
  RECENT_EVENTS_POLL_MS,
  brandSpendTotals,
  getChatInfo,
  getGpuQuota,
  getOverview,
  getRecentEvents,
  getSpendByBrand,
  workerQuota,
  type GpuQuota,
} from './Overview.api'
import './overview/Overview.css'
import { translateBeText } from './Monitor.i18n'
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

function officeWorker(
  w: WorkerRow,
  task: string | null,
  gpuQuota: GpuQuota | null | undefined,
  stateLabel: (key: WorkerStateKey) => string,
): OfficeState['workers'][number] {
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
    // Nhãn 3D theo ngôn ngữ hiện tại (workers.state.*): st.label của util
    // là chữ VI cứng, hiện sai ở chế độ EN (U5 Pha 4).
    stateLabel: stateLabel(st.key),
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

// ---------------------------------------------------------------- demo-matched display helpers
// The demo shows money as "$1,84" (comma decimal, no "USD" suffix); the shared
// `usd()` helper returns "$1.84 USD", so the Overview page formats money
// locally instead of touching the shared helper.

/** Keyboard activation for the clickable divs/Cards on this page: the demo's
 * stat cards are real `<button>`s, but these Mantine Cards/divs are not
 * focusable by default, so Enter/Space must fire the same handler. */
function activateOnKey(e: KeyboardEvent, fn: () => void) {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    fn()
  }
}

/** Demo-style money: "$1,84". */
function money(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return `$${value.toLocaleString('vi-VN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

/** Hours with one decimal, vi-VN: 8,5. */
function hours(value: number): string {
  return value.toLocaleString('vi-VN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })
}

/** "25/11" from an ISO date; the raw value back when it does not parse. */
function dayMonth(value: string): string {
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleDateString('vi-VN', { day: '2-digit', month: '2-digit' })
}

/** The event's own time in ms: its journal `ts` (epoch seconds) first,
 * then its ISO `at`, then the WS arrival time. Never the arrival time
 * when the record carries its own timestamp — every live event showed
 * the same arrival HH:MM even though their `ts` were 80 minutes apart. */
function eventTimeMs(e: LiveEvent): number {
  const ts = e.record.ts
  if (typeof ts === 'number' && Number.isFinite(ts)) return ts * 1000
  const at = e.record.at
  if (typeof at === 'string') {
    const d = new Date(at)
    if (!Number.isNaN(d.getTime())) return d.getTime()
  }
  return e.at
}

/** "16:41" from the event's own time. */
function eventTime(e: LiveEvent, language: string): string {
  return new Date(eventTimeMs(e)).toLocaleTimeString(language === 'en' ? 'en-GB' : 'vi-VN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** Recent-task outcome as the demo shows it: "xong 25/11" (green dot) /
 * "lỗi 25/11" (red dot). */
function recentOutcome(state: string, t: TFunction): { label: string; color: string } {
  const s = state.toUpperCase()
  if (s === 'COMPLETED') return { label: t('overview.outcome.done'), color: '#3fb97c' }
  if (s === 'FAILED' || s === 'ERROR') return { label: t('overview.outcome.error'), color: '#e05252' }
  if (s === 'CANCELLED') return { label: t('overview.outcome.cancelled'), color: '#9a9aa8' }
  return { label: state.toLowerCase(), color: '#9a9aa8' }
}

/** Event dot colour, from the journal record: error → red, warning-ish
 * ("chưa …", "lỗi", "cảnh báo", "chờ duyệt") → amber, everything else green.
 * A keyword heuristic, not a back-end status — the events feed carries no
 * severity field. The `tag` is searched too: it is the only human-readable
 * text on events from GET /api/overview/recent-events (no `event`/`tool`/
 * `detail` there), and "chờ duyệt" lives in the tag of the lesson event. */
function eventDotColor(record: Record<string, any>): string {
  const text = [record.outcome, record.event, record.tool, record.tag, record.detail]
    .filter((b) => b !== undefined && b !== null && b !== '')
    .join(' ')
    .toLowerCase()
  if (record.outcome === 'error' || /\berror\b|failed/.test(text)) return '#e05252'
  if (record.outcome === 'warning' || /chưa|cảnh báo|lỗi|chờ duyệt/.test(text)) return '#e0a63e'
  return '#3fb97c'
}

type OverviewCards = {
  running_tasks: number
  pending_approval: number | null
  spend_today_usd: number
  spend_month_usd: number
  note: string | null
}

/** GET /api/overview/cards (overview router, mounted in app.py): the four
 * stat cards — tasks running, tasks awaiting approval, spend today/month.
 * Spend here is the store's ledger totals (every ledger row, including a
 * worker deleted from config), unlike GET /api/overview which sums the
 * worker rows only — the page reads its spend from here for that reason.
 * `pending_approval` is null when the back end cannot scan the queue, which
 * is unknown, not zero. */
const getCards = async (): Promise<OverviewCards> => {
  const data = await get<OverviewCards>('/api/overview/cards')
  requireNumberField(data, 'running_tasks')
  requireNumberField(data, 'spend_today_usd')
  requireNumberField(data, 'spend_month_usd')
  return data
}

/** useLoad trì hoãn (Việc 4): chỉ bắt đầu tải + poll khi `startWhen` đúng.
 * Dữ liệu phụ của Tổng quan (quota, chi theo hãng, sự kiện gieo hạt, chat
 * busy) chờ dữ liệu chính về mới bắn — lúc vào trang chỉ còn hai request
 * chính (/api/overview + /api/overview/cards) tranh CPU với việc dựng cảnh
 * 3D, thay vì sáu request đồng thời như trước. `loading` giữ true tới lần
 * tải đầu tiên xong (kể cả lúc còn đang chờ startWhen) để khối hiển thị
 * khung xương thay trạng thái trống giả. Hook riêng của trang này;
 * useLoad dùng chung không đổi. */
function useDeferredLoad<T>(fn: () => Promise<T>, startWhen: boolean, every?: number) {
  const [data, setData] = useState<T | undefined>(undefined)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const fnRef = useRef(fn)
  fnRef.current = fn
  const fetchOnce = useCallback(async () => {
    try {
      const value = await fnRef.current()
      // Khử trùng như useLoad: payload y hệt thì giữ object cũ, poll không
      // bắt cả khối phụ vẽ lại khi số liệu đứng yên.
      setData((prev) => {
        if (prev === value) return prev
        try {
          return JSON.stringify(prev) === JSON.stringify(value) ? prev : value
        } catch {
          return value
        }
      })
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [])
  const flightRef = useRef<ReturnType<typeof createSingleFlight> | null>(null)
  if (flightRef.current === null) flightRef.current = createSingleFlight(fetchOnce)
  const reload = useCallback(() => flightRef.current!.run(), [])
  useEffect(() => {
    if (!startWhen) return
    reload()
    if (!every) return
    const id = setInterval(() => {
      if (document.visibilityState === 'visible') reload()
    }, every)
    return () => clearInterval(id)
  }, [startWhen, every, reload])
  return useMemo(() => ({ data, error, loading, reload }), [data, error, loading, reload])
}

/** Hàng khung xương trong một HubBlock đang chờ dữ liệu phụ (chi theo hãng,
 * quota, sự kiện): thanh xám đúng nhịp hàng thật thay chữ "Chưa có dữ liệu"
 * hiện giả trong lúc tải. Class chứa "loader" để cổng settled của e2e
 * nhận diện đang tải (test_web_pages SETTLE_SCRIPT). */
function OvSkelRows({ rows }: { rows: number }) {
  const t = useT()
  return (
    <div className="ov-skel-loader" role="status" aria-label={t('common.loading')}>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="ov-skel-row" aria-hidden="true">
          <span className="ov-skel-bar ov-skel-row-main" />
          <span className="ov-skel-bar ov-skel-row-side" />
        </div>
      ))}
    </div>
  )
}

/** Khung xương toàn trang lúc /api/overview chưa trả (Việc 4): bốn thẻ số
 * liệu, khung văn phòng đúng chiều cao cảnh (500/360 như OfficePanel),
 * các khối hub hai cột — cùng bố cục trang thật để nội dung về không nhảy
 * trang. Cảnh 3D không đổi: OfficePanel vẫn chỉ mounted khi có dữ liệu. */
function OverviewSkeleton({ small }: { small: boolean }) {
  const t = useT()
  const block = (rows: number) => (
    <Card withBorder className="overview-hub" aria-hidden="true">
      <span className="ov-skel-bar ov-skel-block-title" />
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="ov-skel-row">
          <span className="ov-skel-bar ov-skel-row-main" />
          <span className="ov-skel-bar ov-skel-row-side" />
        </div>
      ))}
    </Card>
  )
  return (
    <div className="overview-page">
      <div className="overview-skeleton-loader" role="status" aria-label={t('common.loading')}>
        <Stack gap="md">
          <SimpleGrid cols={{ base: 2, md: 4 }}>
            {[0, 1, 2, 3].map((i) => (
              <Card key={i} withBorder className="overview-hub ov-skel-stat" aria-hidden="true">
                <span className="ov-skel-bar ov-skel-stat-label" />
                <span className="ov-skel-bar ov-skel-stat-value" />
                <span className="ov-skel-bar ov-skel-stat-sub" />
              </Card>
            ))}
          </SimpleGrid>
          <Grid>
            <Grid.Col span={{ base: 12, lg: 6 }}>
              <Stack gap="md">
                <Card withBorder className="overview-hub" aria-hidden="true">
                  <span className="ov-skel-bar ov-skel-block-title" />
                  <div className="ov-skel-office" style={{ height: small ? 360 : 500 }} />
                </Card>
                {block(3)}
                {block(3)}
              </Stack>
            </Grid.Col>
            <Grid.Col span={{ base: 12, lg: 6 }}>
              <Stack gap="md">
                {block(3)}
                {block(2)}
                {block(4)}
                {block(3)}
              </Stack>
            </Grid.Col>
          </Grid>
        </Stack>
      </div>
    </div>
  )
}

export default function Overview() {
  const t = useT()
  const { language } = useLanguage()
  const { data, error, reload: reloadOverview } = useLoad(getOverview, [])
  const cards = useLoad(getCards, [])
  const reloadCards = cards.reload
  // Một bộ hẹn giờ duy nhất lái cả hai dữ liệu chính (V4-10): tick 10s tải
  // cards, mỗi 3 tick (30s) tải thêm /api/overview. Trước đây hai
  // setInterval riêng (cards 10s, chính 30s) cộng hai hiệu ứng WS cùng gọi
  // reload khiến /overview/cards bị tải hai lần cách nhau chưa tới 1s
  // (V4-7 đo được: poll lúc 38,5s rồi cặp overview+cards lúc 39,4s). Làm
  // mới theo WS đi cùng một đường: overview tải ngay, cards qua bộ gộp
  // (vừa tải dưới 3s trước thì hẹn tải bù đúng mốc 3s, không tải trùng),
  // và bộ hẹn giờ đặt lại để tick poll kế tiếp cách đủ 10s.
  const [pollNonce, setPollNonce] = useState(0)
  const reloadCardsRef = useRef(reloadCards)
  reloadCardsRef.current = reloadCards
  const coalescerRef = useRef<ReturnType<typeof createMinGapCoalescer> | null>(null)
  if (coalescerRef.current === null) {
    coalescerRef.current = createMinGapCoalescer({
      minGapMs: 3000,
      onFetch: () => reloadCardsRef.current(),
    })
  }
  const fetchCards = useCallback(() => coalescerRef.current!.fetchNow(), [])
  const fetchCardsCoalesced = useCallback(() => coalescerRef.current!.request(), [])
  useEffect(() => () => coalescerRef.current?.dispose(), [])
  useEffect(() => {
    let tick = 0
    const ticksPerMain = Math.max(1, Math.round(OVERVIEW_MAIN_POLL_MS / OVERVIEW_POLL_MS))
    const id = setInterval(() => {
      if (document.visibilityState !== 'visible') return
      tick += 1
      fetchCards()
      if (tick % ticksPerMain === 0) reloadOverview()
    }, OVERVIEW_POLL_MS)
    return () => clearInterval(id)
  }, [fetchCards, reloadOverview, pollNonce])
  const refreshMainNow = useCallback(() => {
    reloadOverview()
    fetchCardsCoalesced()
    setPollNonce((n) => n + 1)
  }, [reloadOverview, fetchCardsCoalesced])
  // Dữ liệu phụ chỉ tải sau khi dữ liệu chính về (trì hoãn — xem
  // useDeferredLoad): khung xương toàn trang nhường chỗ cho nội dung chính
  // trước, các khối phụ hiện khung xương riêng tới khi số liệu của chúng về.
  const mainReady = data !== undefined
  // The quota bars' numbers (BE-parsed GPU seconds per Kaggle worker). The
  // endpoint 404s until the overview router is mounted — then there is
  // simply no quota data and no bar, the page itself still renders.
  const gpuQuota = useDeferredLoad(getGpuQuota, mainReady, GPU_QUOTA_POLL_MS)
  // The brand block reads the ledger's own grouping (GET /api/overview/
  // spend-by-brand), not the worker rows: spend of a worker deleted from
  // config is grouped under "Đã xóa" there, while brandSpendTotals() drops
  // it silently (FIX-2, syn). The worker-row fallback now applies only
  // when the endpoint errors (router not mounted yet): while it is still
  // loading the block shows its skeleton instead of totals that would
  // swap source mid-view.
  const brandSpend = useDeferredLoad(getSpendByBrand, mainReady, BRAND_SPEND_POLL_MS)
  // The events block used to start empty and only fill from the live WS
  // stream — every fresh load showed the empty state until a new event
  // arrived. The back end already serves the journal tail at
  // GET /api/overview/recent-events, so seed the block from it on load.
  // The WS stream is the live source afterwards; the poll only catches up
  // (60s, plus one reload when the WS reconnects).
  const recentEvents = useDeferredLoad(getRecentEvents, mainReady, RECENT_EVENTS_POLL_MS)
  const activity = useKite((s) => s.activity)
  const events = useKite((s) => s.events)
  const gatewayUp = useKite((s) => s.gatewayUp)
  const chat = useDeferredLoad(getChatInfo, mainReady, CHAT_INFO_POLL_MS)
  // Làm mới theo sự kiện WS (Việc 4): chữ ký status đổi thật (worker lên/
  // xuống/bận/rảnh, gateway lên/xuống) thì tải lại dữ liệu chính + thẻ số
  // liệu ngay — văn phòng và số task đang chạy tươi trong ~2s thay vì chờ
  // poll; poll 30s/10s còn lại là lưới an toàn. WS nối lại sau đứt quãng:
  // tải lại cả sự kiện gieo hạt để bù khoảng mù.
  const liveStatus = useKite((s) => s.status)
  const liveConnected = useKite((s) => s.connected)
  const statusSig = gatewayStatusSignature(liveStatus, gatewayUp)
  const seenSigRef = useRef<string | null>(null)
  useEffect(() => {
    if (seenSigRef.current === null) {
      seenSigRef.current = statusSig
      return
    }
    if (seenSigRef.current !== statusSig) {
      seenSigRef.current = statusSig
      refreshMainNow()
    }
  }, [statusSig, refreshMainNow])
  const reloadRecentEvents = recentEvents.reload
  const wasConnectedRef = useRef(liveConnected)
  useEffect(() => {
    if (liveConnected && !wasConnectedRef.current) {
      refreshMainNow()
      reloadRecentEvents()
    }
    wasConnectedRef.current = liveConnected
  }, [liveConnected, refreshMainNow, reloadRecentEvents])
  const dark = useComputedColorScheme('dark') === 'dark'
  const small = useMediaQuery('(max-width: 48em)')
  const [webgl] = useState(hasWebGL)
  const workerStateLabel = useWorkerStateLabel()
  const office = useMemo<OfficeState | null>(() => {
    if (!data) return null
    const tasks = activity.map((a) => officeTask(a, t))
    return {
      workers: data.workers.map((w) =>
        officeWorker(w, taskLine(tasks.find((x) => x.worker === w.id)), gpuQuota.data, workerStateLabel),
      ),
      tasks,
      chatBusy: (chat.data?.busy ?? 0) > 0,
      leadTask: taskLine(tasks.find((a) => !a.worker)),
      dark,
    }
  }, [data, activity, chat.data?.busy, gpuQuota.data, dark, language])
  // Events to show: live WS events first, then the journal tail fetched on
  // load. A record already delivered live must not appear twice when the
  // tail also contains it — dedupe on the journal identity (ts + tag +
  // worker + outcome), then newest first, at most 14.
  const displayEvents = useMemo<LiveEvent[]>(() => {
    const seeded: LiveEvent[] = (recentEvents.data?.events ?? []).map((r) => ({
      file: 'gateway',
      record: r as unknown as Record<string, any>,
      at: typeof r.ts === 'number' ? r.ts * 1000 : Date.now(),
    }))
    const key = (e: LiveEvent) =>
      `${String(e.record.ts ?? '')}|${String(e.record.tag ?? '')}|${String(e.record.worker ?? '')}|${String(e.record.outcome ?? '')}`
    const seen = new Set<string>()
    const merged: LiveEvent[] = []
    for (const e of [...events, ...seeded]) {
      const k = key(e)
      if (seen.has(k)) continue
      seen.add(k)
      merged.push(e)
    }
    merged.sort((a, b) => eventTimeMs(b) - eventTimeMs(a))
    return merged.slice(0, 14)
  }, [events, recentEvents.data])
  if (!data || !office) {
    // Trang đầu tiên người dùng thấy: khung xương đúng bố cục trang thật
    // (OverviewSkeleton) thay vòng quay; lỗi tải vẫn là Alert như cũ,
    // tiêu đề trang hiện ngay ở cả hai trường hợp.
    return (
      <Page title={t('overview.title')}>
        {error ? <Loading error={error} onRetry={reloadOverview} /> : <OverviewSkeleton small={small} />}
      </Page>
    )
  }
  const quota = data.gpu_quota ?? {}
  // Spend totals come from GET /api/overview/cards (the store's ledger
  // totals, every ledger row) — GET /api/overview sums the worker rows
  // only and silently drops spend of a deleted worker, the same D-08 hole
  // the brand block just fixed (FIX-2). Fall back to /api/overview while
  // cards is still loading; cards lỗi hẳn thì hiện "—" (chưa có dữ liệu
  // thật) thay vì số dự phòng lặng lẽ có thể thiếu chi (Pha 3 Việc 4).
  const spendToday = cards.data?.spend_today_usd ?? (cards.error ? null : data.spend.today_usd)
  const spendMonth = cards.data?.spend_month_usd ?? (cards.error ? null : data.spend.month_usd)
  const endpointBrands = brandSpend.data?.brands
    .filter((b) => b.month_usd > 0)
    .map((b): [string, number] => [b.brand, b.month_usd])
  // null = endpoint chi-theo-hãng còn đang tải: khối hiện khung xương thay
  // vì tổng suy từ hàng worker (nguồn số sẽ đổi ngay khi endpoint về).
  // Endpoint lỗi (router chưa mount) thì quay về tổng hàng worker như cũ.
  const brandRows =
    endpointBrands ?? (brandSpend.error ? brandSpendTotals(data.workers).filter(([, total]) => total > 0) : null)
  const brandMax = brandRows?.length ? brandRows[0][1] : 0
  const quotaWorkers = gpuQuota.data?.workers ?? []
  const quotaLoading = gpuQuota.loading && gpuQuota.data === undefined
  // Sublines are real data: the workers behind the running tasks (first 3),
  // the current time for "tính đến …", the current month + worker count.
  const runningWorkers = [...new Set(activity.filter((a) => a.state === 'RUNNING' || a.state === 'LEASED').map((a) => a.worker).filter((w): w is string => !!w))].slice(0, 3)
  const pending = cards.data?.pending_approval ?? null
  const now = new Date()
  const todayAsOf = now.toLocaleTimeString(language === 'en' ? 'en-GB' : 'vi-VN', { hour: '2-digit', minute: '2-digit', hour12: false })
  const monthLabel = t('overview.stat.month-workers', { m: now.getMonth() + 1, y: now.getFullYear(), n: data.workers.length })
  return (
    <Page title={t('overview.title')}>
      <div className="overview-page">
        <Stack gap="md">
          <SimpleGrid cols={{ base: 2, md: 4 }}>
            <Stat
              label={t('overview.stat.running-tasks')}
              value={String(cards.data?.running_tasks ?? data.running_jobs)}
              sub={runningWorkers.join(' · ') || undefined}
              onClick={() => go('/tasks')}
            />
            <Stat
              label={t('overview.stat.pending-tasks')}
              value={pending === null ? '—' : String(pending)}
              sub={pending === null ? t('overview.stat.pending-nodata') : pending > 0 ? t('overview.stat.pending-has') : t('overview.stat.pending-none')}
              onClick={() => go('/tasks')}
            />
            <Stat label={t('overview.stat.spend-today')} value={money(spendToday)} sub={t('overview.stat.as-of', { time: todayAsOf })} onClick={() => go('/giam-sat')} />
            <Stat label={t('overview.stat.spend-month')} value={money(spendMonth)} sub={monthLabel} onClick={() => go('/workers')} />
          </SimpleGrid>
          <Grid>
            <Grid.Col span={{ base: 12, lg: 6 }}>
              <Stack gap="md">
                <OfficePanel office={office} workers={data.workers} quota={gpuQuota.data ?? null} activity={activity} webgl={webgl} small={small} onPick={onPick} />
                <HubBlock title={t('overview.running.title')} linkLabel={t('overview.link.open-chat')} linkHref="/chat" onLinkClick={() => go('/chat')} className="overview-hub">
                  {activity.length ? (
                    <Stack gap={0}>
                      {activity.map((a) => (
                        <div
                          key={a.task_id}
                          className="ov-row clickable"
                          role="button"
                          tabIndex={0}
                          onClick={() => go('/chat')}
                          onKeyDown={(e) => activateOnKey(e, () => go('/chat'))}
                        >
                          <span className="ov-dot" style={{ background: a.state === 'QUEUED' ? '#e0a63e' : '#3fb97c' }} />
                          <div className="ov-row-main">
                            <div className="ov-row-title">{a.goal ? `${a.task_id} — ${a.goal}` : a.task_id}</div>
                            <div className="ov-row-sub">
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
                              ]
                                .filter(Boolean)
                                .join(' · ') || t('overview.running.preparing')}
                            </div>
                          </div>
                          <span className="ov-row-side">{a.state === 'QUEUED' ? t('overview.running.queued') : t('overview.stat.gateway-on')}</span>
                        </div>
                      ))}
                    </Stack>
                  ) : (
                    <Empty>{t('overview.running.empty')}</Empty>
                  )}
                </HubBlock>
                <HubBlock title={t('overview.recent-tasks.title')} linkLabel={t('overview.link.open-chat')} linkHref="/chat" onLinkClick={() => go('/chat')} className="overview-hub">
                  {data.tasks.recent.length ? (
                    <Stack gap={0}>
                      {data.tasks.recent.map((row: TaskRow) => {
                        const oc = recentOutcome(row.state, t)
                        const repo = row.main_repo ?? row.environment_id ?? ''
                        return (
                          <div
                            key={row.task_id}
                            className="ov-row clickable"
                            role="button"
                            tabIndex={0}
                            onClick={() => go(`/tasks/${encodeURIComponent(row.task_id)}`)}
                            onKeyDown={(e) => activateOnKey(e, () => go(`/tasks/${encodeURIComponent(row.task_id)}`))}
                          >
                            <span className="ov-dot" style={{ background: oc.color }} />
                            <div className="ov-row-main">
                              <div className="ov-row-title">{row.goal ? `${row.task_id} — ${row.goal}` : row.task_id}</div>
                              {repo ? <div className="ov-row-sub">{repo}</div> : null}
                            </div>
                            <span className="ov-row-side">
                              {oc.label} {dayMonth(row.created)}
                            </span>
                          </div>
                        )
                      })}
                    </Stack>
                  ) : (
                    <Empty>{t('overview.recent-tasks.empty')}</Empty>
                  )}
                </HubBlock>
              </Stack>
            </Grid.Col>
            <Grid.Col span={{ base: 12, lg: 6 }}>
              <Stack gap="md">
                {brandRows === null ? (
                  <HubBlock title={t('overview.brand-spend.title')} linkLabel={t('overview.link.detail')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    <OvSkelRows rows={3} />
                  </HubBlock>
                ) : brandRows.length ? (
                  <HubBlock title={t('overview.brand-spend.title')} linkLabel={t('overview.link.detail')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    {brandRows.map(([brand, total]) => (
                      <div key={brand} className="ov-brand-row">
                        <span className="ov-brand-name">{brand}</span>
                        <span className="ov-brand-track">
                          <span className="ov-brand-fill" style={{ width: `${brandMax ? (total / brandMax) * 100 : 0}%` }} />
                        </span>
                        <span className="ov-brand-amount">{money(total)}</span>
                      </div>
                    ))}
                    <div className="ov-brand-total">
                      <span>{t('overview.brand.total')}</span>
                      <span>{money(spendMonth)}</span>
                    </div>
                  </HubBlock>
                ) : (
                  <HubBlock title={t('overview.brand-spend.title')} linkLabel={t('overview.link.detail')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    <Empty>{t('common.no-data')}</Empty>
                  </HubBlock>
                )}
                {quotaLoading ? (
                  <HubBlock title={t('overview.quota.title')} linkLabel={t('overview.link.open-workers')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    <OvSkelRows rows={2} />
                  </HubBlock>
                ) : quotaWorkers.length ? (
                  <HubBlock title={t('overview.quota.title')} linkLabel={t('overview.link.open-workers')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    {quotaWorkers.map((w) => {
                      const usedH = w.used_gpu_seconds / 3600
                      const maxH = w.quota_gpu_seconds / 3600
                      const frac = maxH > 0 ? Math.min(1, Math.max(0, usedH / maxH)) : 0
                      return (
                        <div key={w.worker_id} className="ov-quota-item">
                          <div className="ov-quota-line">
                            {w.worker_id} — {t('overview.quota.used-prefix')} <b>{hours(usedH)}</b> / {hours(maxH)} {t('overview.quota.hours-week')} <b>{hours(Math.max(0, maxH - usedH))} {t('overview.quota.hours-left')}</b>
                          </div>
                          <div className="ov-quota-track">
                            <span className="ov-quota-fill" style={{ width: `${frac * 100}%` }} />
                          </div>
                        </div>
                      )
                    })}
                    <div className="ov-note">{t('overview.quota.note')}</div>
                  </HubBlock>
                ) : Object.keys(quota).length ? (
                  <HubBlock title={t('overview.quota.title')} linkLabel={t('overview.link.open-workers')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    {Object.entries(quota).map(([worker, q]) => (
                      <Text key={worker} size="sm">
                        <b>{worker}</b>: {translateBeText(q.detail)}
                      </Text>
                    ))}
                    <div className="ov-note">{t('overview.quota.note')}</div>
                  </HubBlock>
                ) : (
                  <HubBlock title={t('overview.quota.title')} linkLabel={t('overview.link.open-workers')} linkHref="/workers" onLinkClick={() => go('/workers')} onClick={() => go('/workers')} className="overview-hub">
                    <Empty>{t('common.no-data')}</Empty>
                  </HubBlock>
                )}
                <HubBlock title={t('overview.recent-events.title')} linkLabel={t('overview.link.monitor')} linkHref="/giam-sat" onLinkClick={() => go('/giam-sat')} className="overview-hub">
                  {displayEvents.length ? (
                    <Stack gap={0}>
                      {displayEvents.map((e, i) => {
                        const taskId = typeof e.record.task_id === 'string' && e.record.task_id ? e.record.task_id : null
                        return (
                          <div
                            key={i}
                            className="ov-row clickable"
                            role="button"
                            tabIndex={0}
                            onClick={() => go(taskId ? `/tasks/${encodeURIComponent(taskId)}` : '/tasks')}
                            onKeyDown={(e) => activateOnKey(e, () => go(taskId ? `/tasks/${encodeURIComponent(taskId)}` : '/tasks'))}
                          >
                            <span className="ov-dot" style={{ background: eventDotColor(e.record) }} />
                            <div className="ov-row-main">
                              <div className="ov-row-title">{short(describe(e.record), 160)}</div>
                            </div>
                            <span className="ov-row-side mono">{eventTime(e, language)}</span>
                          </div>
                        )
                      })}
                    </Stack>
                  ) : recentEvents.loading ? (
                    <OvSkelRows rows={4} />
                  ) : (
                    <Empty>{t('overview.recent-events.empty')}</Empty>
                  )}
                </HubBlock>
                <InfoTab gatewayUp={gatewayUp ?? data.gateway_up} today={spendToday} month={spendMonth} />
              </Stack>
            </Grid.Col>
          </Grid>
        </Stack>
      </div>
    </Page>
  )
}

function describe(record: Record<string, any>): string {
  // Both the task id AND the tag: the tag is the human-readable title
  // ("runpod-qwen nhận task-821"), the task id is the click target. The old
  // `task_id ?? tag` dropped the title whenever a task id was present.
  const bits = [record.tool, record.event, record.worker, record.model, record.task_id, record.tag, record.outcome, record.detail]
  const text = bits.filter((b) => b !== undefined && b !== null && b !== '').join(' · ')
  return text || JSON.stringify(record)
}

function Stat({ label, value, sub, onClick }: { label: string; value: string; sub?: string; onClick?: () => void }) {
  // The demo's stat cards are real <button>s; a Mantine Card with
  // role="button" is not one. `component="button"` keeps the Card styles
  // and makes it a native button (keyboard + screen reader, no handler).
  return (
    <Card withBorder component="button" type="button" className="overview-hub ov-stat clickable" onClick={onClick}>
      <div className="ov-stat-label">{label}</div>
      <div className="ov-stat-value">{value}</div>
      {sub ? <div className="ov-stat-sub">{sub}</div> : null}
    </Card>
  )
}

// Gateway + spend live in this tab beside the office, not as pedestals in it.
function InfoTab({ gatewayUp, today, month }: { gatewayUp: boolean; today: number | null; month: number | null }) {
  const t = useT()
  return (
    <HubBlock title={t('overview.info.title')} className="overview-hub">
      <Stack gap={4}>
        <Group
          justify="space-between"
          wrap="nowrap"
          className="clickable ov-info-row"
          role="button"
          tabIndex={0}
          onClick={() => go('/giam-sat')}
          onKeyDown={(e) => activateOnKey(e, () => go('/giam-sat'))}
        >
          <Text size="sm">{t('overview.stat.gateway')}</Text>
          <Group gap={6} wrap="nowrap">
            <span className="ov-info-dot" style={{ background: gatewayUp ? '#3fb97c' : '#e05252' }} />
            <Text size="sm">{gatewayUp ? t('overview.stat.gateway-on') : t('overview.stat.gateway-off')}</Text>
          </Group>
        </Group>
        <Group
          justify="space-between"
          wrap="nowrap"
          className="clickable ov-info-row"
          role="button"
          tabIndex={0}
          onClick={() => go('/giam-sat')}
          onKeyDown={(e) => activateOnKey(e, () => go('/giam-sat'))}
        >
          <Text size="sm">{t('overview.stat.spend-today')}</Text>
          <Text size="sm" className="mono">
            {money(today)}
          </Text>
        </Group>
        <Group
          justify="space-between"
          wrap="nowrap"
          className="clickable ov-info-row"
          role="button"
          tabIndex={0}
          onClick={() => go('/workers')}
          onKeyDown={(e) => activateOnKey(e, () => go('/workers'))}
        >
          <Text size="sm">{t('overview.stat.spend-month')}</Text>
          <Text size="sm" className="mono">
            {money(month)}
          </Text>
        </Group>
      </Stack>
    </HubBlock>
  )
}
