import {
  Alert,
  Badge,
  Box,
  Button,
  Code,
  Group,
  Modal,
  ScrollArea,
  Stack,
  Text,
  Textarea,
  TextInput,
  Title,
  type ButtonProps,
} from '@mantine/core'
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useT, type DictKey } from '../i18n'
import {
  clampSkeletonHeight,
  clampSkeletonRows,
  isLoadingError,
  loadingErrorText,
  loadingRetryVisible,
  resolveLoadingVariant,
  skeletonLabelText,
  type LoadingVariant,
} from '../loadingLogic'
import { createBusyGuard } from '../pollLogic'
import { taskState, type WorkerStateKey } from '../util'

export type { LoadingVariant } from '../loadingLogic'

export function Page({ title, actions, children }: { title: ReactNode; actions?: ReactNode; children: ReactNode }) {
  return (
    <Stack gap="md">
      <Group justify="space-between" align="center" wrap="wrap">
        {/* G8: H1 từng trang 27px / weight 800 (demo). */}
        <Title order={1} style={{ fontSize: 27, fontWeight: 800, letterSpacing: '-0.01em', lineHeight: 1.5 }}>
          {title}
        </Title>
        {actions ? <Group gap="xs">{actions}</Group> : null}
      </Group>
      {children}
    </Stack>
  )
}

/** Hình khung xương khớp nội dung sắp hiện (Việc 4 vòng 3): chờ dữ liệu là
 * hiện khung xương, không vòng quay. `label` chỉ truyền khi nó mang thông
 * tin quá trình thật (vd "Đang tạo bản đồ code…") — hiện thành dòng chú
 * thích nhỏ dưới khung xương; không có label thì khung xương tự nói qua
 * aria-label, không thêm chữ trang trí. Kiểu ở components/skeleton.css.
 * Quyết định thuần (variant lạ → lines, kẹp rows/height, label/error rỗng)
 * ở loadingLogic.ts, khóa bằng web/tests/loading-poll-busy.test.ts. */

const SKEL_LINE_WIDTHS = ['92%', '78%', '85%', '64%', '88%', '72%']

function SkeletonLines({ rows }: { rows: number }) {
  return (
    <>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="kite-skel-line" style={{ width: SKEL_LINE_WIDTHS[i % SKEL_LINE_WIDTHS.length] }} aria-hidden="true" />
      ))}
    </>
  )
}

function SkeletonBody({ variant, rows, height }: { variant: LoadingVariant; rows: number; height: number }) {
  switch (variant) {
    case 'table':
      return (
        <>
          <div className="kite-skel-line kite-skel-table-head" aria-hidden="true" />
          {Array.from({ length: rows }, (_, i) => (
            <div key={i} className="kite-skel-flexrow" aria-hidden="true">
              <div className="kite-skel-cell" style={{ flex: 2 }} />
              <div className="kite-skel-cell" />
              <div className="kite-skel-cell" />
              <div className="kite-skel-cell" style={{ flex: 0.6 }} />
            </div>
          ))}
        </>
      )
    case 'cards':
      return (
        <div className="kite-skel-cards" aria-hidden="true">
          {Array.from({ length: rows }, (_, i) => (
            <div key={i} className="kite-skel-card">
              <div className="kite-skel-line" style={{ width: '58%' }} />
              <div className="kite-skel-line kite-skel-line-sm" style={{ width: '84%' }} />
              <div className="kite-skel-line kite-skel-line-sm" style={{ width: '70%' }} />
              <div className="kite-skel-input" />
            </div>
          ))}
        </div>
      )
    case 'detail':
      return (
        <>
          <div className="kite-skel-line kite-skel-line-title" style={{ width: '46%' }} aria-hidden="true" />
          {Array.from({ length: rows }, (_, i) => (
            <div key={i} className="kite-skel-flexrow" aria-hidden="true">
              <div className="kite-skel-line kite-skel-kv-label" />
              <div className="kite-skel-line" style={{ width: SKEL_LINE_WIDTHS[(i + 2) % SKEL_LINE_WIDTHS.length] }} />
            </div>
          ))}
        </>
      )
    case 'form':
      return (
        <>
          {Array.from({ length: rows }, (_, i) => (
            <div key={i} aria-hidden="true">
              <div className="kite-skel-line kite-skel-line-sm" style={{ width: '34%', marginBottom: 6 }} />
              <div className="kite-skel-input" />
            </div>
          ))}
          <div className="kite-skel-input" style={{ width: 160 }} aria-hidden="true" />
        </>
      )
    case 'block':
      return <div className="kite-skel-block-lg" style={{ height }} aria-hidden="true" />
    case 'page':
      return (
        <>
          <div className="kite-skel-line kite-skel-line-title" style={{ width: 220 }} aria-hidden="true" />
          <div className="kite-skel-page-row" aria-hidden="true">
            <div className="kite-skel-block-lg" style={{ height: 180 }} />
            <div className="kite-skel-block-lg" style={{ height: 180 }} />
          </div>
          <div className="kite-skel-block-lg" style={{ height: 240 }} aria-hidden="true" />
        </>
      )
    default:
      return <SkeletonLines rows={rows} />
  }
}

export function Loading({
  error,
  label,
  variant = 'lines',
  rows = 3,
  height = 220,
  onRetry,
}: {
  error?: string | null
  label?: string
  variant?: LoadingVariant
  rows?: number
  height?: number
  /** Đường nạp lại khi lỗi (Pha 3 Việc 4): có onRetry thì thẻ lỗi có
   * nút Thử lại — lỗi tải không còn là ngõ cụt phải tải lại trang tay. */
  onRetry?: () => void
}) {
  const t = useT()
  if (isLoadingError(error)) {
    const text = loadingErrorText(error)
    return (
      <Alert color="red" title={t('common.load-error')}>
        {text ?? undefined}
        {loadingRetryVisible(error, !!onRetry) ? (
          <div style={{ marginTop: 8 }}>
            <Button size="xs" variant="default" onClick={onRetry}>
              {t('common.retry')}
            </Button>
          </div>
        ) : null}
      </Alert>
    )
  }
  const labelText = skeletonLabelText(label)
  return (
    <div className="kite-skel-wrap" role="status" aria-label={labelText ?? t('common.loading')}>
      <SkeletonBody variant={resolveLoadingVariant(variant)} rows={clampSkeletonRows(rows)} height={clampSkeletonHeight(height)} />
      {labelText ? (
        <Text size="sm" c="dimmed">
          {labelText}
        </Text>
      ) : null}
    </div>
  )
}

export function Empty({ children }: { children: ReactNode }) {
  return (
    <Text c="dimmed" size="sm" py="sm">
      {children}
    </Text>
  )
}

export function JsonView({ data, maxHeight = 360 }: { data: unknown; maxHeight?: number }) {
  const text = useMemo(() => (typeof data === 'string' ? data : JSON.stringify(data, null, 2)), [data])
  return (
    <ScrollArea.Autosize mah={maxHeight} type="auto">
      <Code block className="pre">
        {text}
      </Code>
    </ScrollArea.Autosize>
  )
}

// marked + dompurify (~79KB) chỉ nạp khi có Markdown thật sự hiện (Chat /
// Kiến thức / Workspace) — chunk đầu không còn mang chúng (Việc 8, perf-fe).
// Nạp một lần rồi giữ trong module: các lần render sau đồng bộ như cũ.
// Trong lúc chờ nạp (một vòng tải chunk), hiện nguyên văn text dạng
// pre-wrap để nội dung vẫn đọc được, không thêm chữ trang trí.
type MarkdownLib = {
  marked: typeof import('marked').marked
  DOMPurify: typeof import('dompurify').default
}
let markdownLib: MarkdownLib | null = null
let markdownLibPromise: Promise<MarkdownLib> | null = null

function loadMarkdownLib(): Promise<MarkdownLib> {
  if (!markdownLibPromise) {
    markdownLibPromise = Promise.all([import('marked'), import('dompurify')]).then(([m, d]) => {
      m.marked.setOptions({ gfm: true, breaks: true })
      markdownLib = { marked: m.marked, DOMPurify: d.default }
      return markdownLib
    })
  }
  return markdownLibPromise
}

export function Markdown({ text }: { text: string }) {
  const [ready, setReady] = useState(markdownLib !== null)
  useEffect(() => {
    if (ready) return
    let alive = true
    void loadMarkdownLib().then(() => {
      if (alive) setReady(true)
    })
    return () => {
      alive = false
    }
  }, [ready])
  const html = useMemo(() => {
    if (!markdownLib) return null
    const raw = markdownLib.marked.parse(text ?? '', { async: false }) as string
    return markdownLib.DOMPurify.sanitize(raw, { USE_PROFILES: { html: true }, FORBID_TAGS: ['style', 'form', 'input'] })
  }, [text, ready])
  if (html === null) {
    return (
      <div className="md" style={{ whiteSpace: 'pre-wrap' }}>
        {text}
      </div>
    )
  }
  return <div className="md" dangerouslySetInnerHTML={{ __html: html }} />
}

export function DiffView({ patch, maxHeight = 520 }: { patch: string; maxHeight?: number }) {
  const lines = useMemo(() => patch.split('\n'), [patch])
  return (
    <ScrollArea.Autosize mah={maxHeight} type="auto">
      <pre className="diff">
        {lines.map((line, i) => {
          const kind = line.startsWith('+++') || line.startsWith('---')
            ? 'file'
            : line.startsWith('@@')
              ? 'hunk'
              : line.startsWith('diff ')
                ? 'head'
                : line.startsWith('+')
                  ? 'add'
                  : line.startsWith('-')
                    ? 'del'
                    : ''
          return (
            <div key={i} className={kind ? `d-${kind}` : undefined}>
              {line || ' '}
            </div>
          )
        })}
      </pre>
    </ScrollArea.Autosize>
  )
}

const TASK_STATE_KEYS: Record<string, DictKey> = {
  QUEUED: 'common.task-state.queued',
  LEASED: 'common.task-state.leased',
  COMPLETED: 'common.task-state.completed',
  FAILED: 'common.task-state.failed',
  CANCELLED: 'common.task-state.cancelled',
  RUNNING: 'common.task-state.running',
  TERMINATED: 'common.task-state.terminated',
  TIMED_OUT: 'common.task-state.timed-out',
}

export function StateBadge({ state }: { state: string }) {
  const t = useT()
  const s = taskState(state)
  const key = TASK_STATE_KEYS[state]
  return (
    <Badge color={s.color} variant="light" size="sm" style={{ whiteSpace: 'nowrap' }}>
      {key ? t(key) : s.label}
    </Badge>
  )
}

const WORKER_STATE_KEYS: Record<WorkerStateKey, DictKey> = {
  disabled: 'workers.state.disabled',
  'switch-off': 'workers.state.switch-off',
  stopping: 'workers.state.stopping',
  busy: 'workers.state.busy',
  idle: 'workers.state.idle',
  starting: 'workers.state.starting',
  offline: 'workers.state.offline',
}

/** Translate a workerState() key (shared by Overview + Workers). */
export function useWorkerStateLabel(): (key: WorkerStateKey) => string {
  const t = useT()
  return (key) => t(WORKER_STATE_KEYS[key])
}

export { Dot } from './dot'

/** A button that asks before it acts. With `askText`, the dialog also takes a text (a commit message...).
With `askCode`, it also takes a one-time confirmation code (apply/commit); the code is passed as the
second argument of `onConfirm` and the confirm button stays disabled until it is filled in.
Busy state (chuẩn vòng 3, V4-10): while `onConfirm` runs the confirm button is disabled and its
label switches to `busyLabel` (the running action, e.g. "Đang áp…") — never a spinning circle.
A `loading` prop passed by a caller is treated as `disabled` + `aria-busy` for the trigger button,
so no call site can bring the spinner back; callers that track their own busy state pass `loading`
(or `disabled` plus a busy `label`) instead. Cancel, the text/code fields and modal close are
locked while busy. A synchronous busy guard (pollLogic.createBusyGuard) makes a fast second
activation run nothing — one confirm, one action — and a failed `onConfirm` keeps the modal open
with busy cleared (the caller surfaces the error via attempt()/toast; nothing rejects unhandled). */
export function ConfirmButton({
  label,
  title,
  message,
  confirmLabel,
  busyLabel,
  onConfirm,
  askText,
  textLabel,
  textDefault = '',
  textRequired = true,
  askCode,
  codeLabel,
  codePlaceholder,
  codeDefault = '',
  codeRequired = true,
  color,
  loading: loadingProp,
  disabled: disabledProp,
  'aria-busy': ariaBusyProp,
  ...props
}: {
  label: ReactNode
  title: string
  message?: ReactNode
  confirmLabel?: string
  busyLabel?: string
  onConfirm: (text: string, code?: string) => Promise<unknown> | unknown
  askText?: boolean
  textLabel?: string
  textDefault?: string
  textRequired?: boolean
  askCode?: boolean
  codeLabel?: string
  codePlaceholder?: string
  codeDefault?: string
  codeRequired?: boolean
  // Nút ngoài đang bận vì hành động ngoài modal (vd restart đang chạy):
  // nơi gọi truyền aria-busy/loading, nút ngoài hiện đúng chuẩn busy.
  'aria-busy'?: boolean
} & ButtonProps) {
  const t = useT()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [text, setText] = useState(textDefault)
  const [code, setCode] = useState('')
  const guardRef = useRef<ReturnType<typeof createBusyGuard> | null>(null)
  if (guardRef.current === null) guardRef.current = createBusyGuard()
  return (
    <>
      <Button
        color={color}
        {...props}
        disabled={disabledProp || loadingProp}
        aria-busy={ariaBusyProp ?? !!loadingProp}
        onClick={() => {
          setText(textDefault)
          setCode(codeDefault)
          setOpen(true)
        }}
      >
        {label}
      </Button>
      <Modal
        opened={open}
        onClose={() => {
          if (!busy) setOpen(false)
        }}
        title={title}
        centered
      >
        <Stack>
          {message ? <Box style={{ overflowWrap: 'anywhere' }}>{message}</Box> : null}
          {askText ? (
            <Textarea label={textLabel} value={text} onChange={(e) => setText(e.currentTarget.value)} autosize minRows={2} required={textRequired} disabled={busy} />
          ) : null}
          {askCode ? (
            <TextInput
              label={codeLabel}
              placeholder={codePlaceholder}
              value={code}
              onChange={(e) => setCode(e.currentTarget.value)}
              autoComplete="off"
              required={codeRequired}
              disabled={busy}
              styles={{ input: { fontFamily: 'monospace' } }}
            />
          ) : null}
          <Group justify="flex-end">
            <Button variant="default" disabled={busy} onClick={() => setOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button
              color={color}
              disabled={busy || (askText && !text.trim()) || (askCode && !code.trim())}
              aria-busy={busy}
              onClick={() => {
                void guardRef.current!.tryRun(async () => {
                  setBusy(true)
                  try {
                    await onConfirm(text, code)
                    setOpen(false)
                  } catch {
                    // Giữ modal mở để thử lại; lỗi do nơi gọi hiện
                    // (attempt/toast) — không để rejection rơi tự do.
                  } finally {
                    setBusy(false)
                  }
                })
              }}
            >
              {busy ? (busyLabel ?? t('common.working')) : (confirmLabel ?? t('common.confirm'))}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  )
}

/** Simple bar chart in SVG: one bar per item, the value on hover. */
export function Bars({
  items,
  height = 120,
  color = 'indigo',
  format = (v: number) => String(v),
}: {
  items: { label: string; value: number }[]
  height?: number
  color?: string
  format?: (v: number) => string
}) {
  const t = useT()
  if (!items.length) return <Empty>{t('common.no-data')}</Empty>
  const max = Math.max(...items.map((i) => i.value), 1)
  const w = 100 / items.length
  return (
    <Box>
      <svg viewBox={`0 0 100 ${height}`} preserveAspectRatio="none" width="100%" height={height} role="img">
        {items.map((item, i) => {
          const h = (item.value / max) * (height - 4)
          return (
            <rect
              key={item.label}
              x={i * w + w * 0.12}
              y={height - h}
              width={w * 0.76}
              height={Math.max(h, item.value ? 1 : 0)}
              rx={0.6}
              fill={`var(--mantine-color-${color}-5)`}
            >
              <title>{`${item.label}: ${format(item.value)}`}</title>
            </rect>
          )
        })}
      </svg>
      <Group justify="space-between" gap={0}>
        <Text size="xs" c="dimmed">
          {items[0].label}
        </Text>
        <Text size="xs" c="dimmed">
          {t('common.highest', { value: format(max) })}
        </Text>
        <Text size="xs" c="dimmed">
          {items[items.length - 1].label}
        </Text>
      </Group>
    </Box>
  )
}

export function KeyValue({ rows }: { rows: [ReactNode, ReactNode][] }) {
  return (
    <Stack gap={4}>
      {rows.map(([k, v], i) => (
        <Group key={i} gap="xs" wrap="nowrap" align="flex-start">
          <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
            {k}
          </Text>
          <Box style={{ minWidth: 0, flex: 1 }}>{typeof v === 'string' || typeof v === 'number' ? <Text size="sm">{v}</Text> : v}</Box>
        </Group>
      ))}
    </Stack>
  )
}
