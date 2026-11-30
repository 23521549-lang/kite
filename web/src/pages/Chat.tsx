// Chat page — Kite lead-agent chat, rebuilt to the approved demo layout:
// icon rail (64px collapsed, brand row with collapse toggle) | history
// column (270px, grouped by environment, right of the rail) | 768px chat
// | right rail (46px strip, opens to 326px, Kế hoạch / Báo cáo tabs).
// No secretary bubble on this page. No seeded sample messages: the empty
// state is real (intro + new session).
//
// The conversation engine is unchanged: messages stream from the real
// OpenCode server (/api/opencode/api), sessions live in /api/chat/sessions.
// Page-specific API contracts live in Chat.api.ts; shared styles stay in
// app.css — this file only imports its own Chat.css.
import './Chat.css'
import {
  ActionIcon,
  Alert,
  Badge,
  Box,
  Button,
  Card,
  Checkbox,
  Code,
  Collapse,
  Group,
  Loader,
  Menu,
  Paper,
  Popover,
  Radio,
  ScrollArea,
  Select,
  Stack,
  Text,
  TextInput,
  Textarea,
  Tooltip,
  UnstyledButton,
} from '@mantine/core'
import { useMediaQuery } from '@mantine/hooks'
import {
  IconActivity,
  IconAlertTriangle,
  IconArchive,
  IconBooks,
  IconBrandGithub,
  IconBrowser,
  IconCalendarClock,
  IconChartBar,
  IconCheck,
  IconChevronDown,
  IconChevronLeft,
  IconChevronRight,
  IconCpu,
  IconDots,
  IconFileReport,
  IconFolder,
  IconFolders,
  IconLayoutDashboard,
  IconLayoutSidebarRight,
  IconLock,
  IconMenu2,
  IconMessages,
  IconPencil,
  IconStack,
  IconPlayerStopFilled,
  IconPlus,
  IconPuzzle,
  IconSend,
  IconSettings,
  IconTool,
  IconTrash,
  IconX,
} from '@tabler/icons-react'
import { useCallback, useEffect, useMemo, useRef, useState, type ComponentType, type ReactNode } from 'react'
import {
  ApiError,
  archiveChatSession,
  createChatSession,
  createEnvironment,
  del,
  envDisplayName,
  get,
  getEnvContext,
  listChatSessions,
  listEnvironments,
  moveChatSession,
  patch,
  post,
  qs,
  type EnvironmentRow,
  type KiteChatSession,
} from '../api'
import {
  CONTEXT_TOKEN_BUDGET,
  LAYOUT_KEYS,
  WEEKDAYS,
  createPlan,
  createPlanSchedule,
  deletePlanSchedule,
  estimateTokens,
  getLeadAgent,
  getPlan,
  getSessionContext,
  isLeadAgentReady,
  leadAgentLabel,
  listLeadAgents,
  listPlans,
  listSchedules,
  listSecretaryReports,
  loadAskBeforeRun,
  loadBoolean,
  loadLeadWorker,
  loadNumber,
  loadSecretaryReport,
  plansFromFiles,
  saveAskBeforeRun,
  saveLeadWorker,
  scheduleSummary,
  setLeadAgent,
  updatePlanSchedule,
  type LeadAgent,
  type PlanFile,
  type PlanRow,
  type ScheduleRow,
  type SecretaryReport,
} from './Chat.api'
import { ConfirmButton, JsonView, Loading, Markdown } from '../components/common'
import { go } from '../router'
import { useT, type DictKey, type TFunction } from '../i18n'
import { ago, attempt, notifyError, short, useLoad } from '../util'

// ---------------------------------------------------------------- OpenCode 2 shapes (the parts used here)
type ChatInfo = {
  chat_dir: string | null
  ready: boolean
  tested_version: string
  opencode: { reachable: boolean; version: string | null; error: string | null }
}
type Session = {
  id: string
  parentID?: string
  title?: string
  agent?: string
  tokens?: { input: number; output: number; reasoning?: number }
  time: { created: number; updated: number; busy?: number; idle?: number; archived?: number }
  outcome?: string
}
type ToolState = {
  status: 'streaming' | 'running' | 'completed' | 'error'
  input?: any
  content?: { type: string; text?: string; [k: string]: any }[]
  error?: { type?: string; message: string }
  metadata?: Record<string, any>
}
type Part =
  | { type: 'text'; text: string }
  | { type: 'reasoning'; text: string }
  | { type: 'tool'; id: string; name: string; state: ToolState }
type Message = {
  id: string
  type: string
  time: { created: number; completed?: number }
  text?: string
  description?: string
  content?: Part[]
  error?: { type?: string; message: string }
  outcome?: string
  command?: string
  status?: string
  output?: { output: string; truncated: boolean }
  agent?: string
  model?: { id: string; providerID: string }
}
type Permission = { id: string; sessionID: string; action: string; resources: string[]; message?: string }
type FormField = {
  key: string
  title?: string
  description?: string
  type?: string
  options?: { value: string; label?: string; description?: string }[]
  custom?: boolean
  multiple?: boolean
}
type Form = { id: string; sessionID: string; title: string; fields: FormField[] }
type Live = { id: string; order: string[]; parts: Record<string, Part> }

const OC = '/api/opencode/api'

const KITE_TOOLS: Record<string, DictKey> = {
  start_task: 'chat.tool.start-task',
  task_status: 'chat.tool.task-status',
  wait_task: 'chat.tool.wait-task',
  task_log: 'chat.tool.task-log',
  task_result: 'chat.tool.task-result',
  apply_result: 'chat.tool.apply-result',
  commit_result: 'chat.tool.commit-result',
  repo_status: 'chat.tool.repo-status',
  run_command: 'chat.tool.run-command',
  send_instruction: 'chat.tool.send-instruction',
  pause_task: 'chat.tool.pause-task',
  resume_task: 'chat.tool.resume-task',
  cancel_task: 'chat.tool.cancel-task',
  list_tasks: 'chat.tool.list-tasks',
  worker_status: 'chat.tool.worker-status',
  note_task: 'chat.tool.note-task',
  remember: 'chat.tool.remember',
  memory_show: 'chat.tool.memory-show',
  memory_forget: 'chat.tool.memory-forget',
  repo_config: 'chat.tool.repo-config',
  doctor: 'chat.tool.doctor',
  cleanup: 'chat.tool.cleanup',
  worker_restart: 'chat.tool.worker-restart',
  update_kite: 'chat.tool.update-kite',
  bench_start: 'chat.tool.bench-start',
  bench_history: 'chat.tool.bench-history',
}
const OTHER_TOOLS: Record<string, DictKey> = { shell: 'chat.tool.shell', question: 'chat.tool.question', read: 'chat.tool.read', glob: 'chat.tool.glob', grep: 'chat.tool.grep' }

function toolLabel(name: string, t: TFunction): string {
  const kite = name.match(/^kite[_.:-](.+)$/)
  if (kite) {
    const key = KITE_TOOLS[kite[1]]
    return key ? t(key) : kite[1]
  }
  const other = OTHER_TOOLS[name]
  return other ? t(other) : name
}

function toolOutput(state: ToolState): string {
  return (state.content ?? [])
    .map((c) => (c.type === 'text' ? c.text ?? '' : JSON.stringify(c)))
    .join('\n')
    .trim()
}

function parseJson(text: string): any {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

function clamp(n: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, n))
}

// Drag a vertical divider; the width is stored in localStorage so it
// survives reloads. Pointer capture keeps the drag alive outside the bar.
function useResizable(key: string, fallback: number, min: number, max: number, dir: 1 | -1 = 1) {
  const [width, setWidth] = useState(() => loadNumber(key, fallback, min, max))
  const [dragging, setDragging] = useState(false)
  const drag = useRef<{ x: number; w: number } | null>(null)
  useEffect(() => {
    if (!dragging) return
    const move = (e: PointerEvent) => {
      if (drag.current) setWidth(clamp(drag.current.w + dir * (e.clientX - drag.current.x), min, max))
    }
    const up = () => {
      setDragging(false)
      if (drag.current) {
        try {
          localStorage.setItem(key, String(clamp(drag.current.w, min, max)))
        } catch {
          /* layout only */
        }
      }
      // The final width is the state value; persist it on the next tick.
      setWidth((w) => {
        try {
          localStorage.setItem(key, String(w))
        } catch {
          /* layout only */
        }
        return w
      })
      drag.current = null
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up, { once: true })
    return () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
    }
  }, [dragging, key, min, max, dir])
  const onPointerDown = (e: React.PointerEvent) => {
    e.preventDefault()
    drag.current = { x: e.clientX, w: width }
    setDragging(true)
  }
  return { width, dragging, onPointerDown }
}

// Minimal stingray mark for the brand row (no logo asset exists in the
// repo yet — see the final report; this is a placeholder, not the final art).
function KiteMark({ size = 26 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="chat-kite-mark">
      <path d="M16 5 C20 9 26 11 29 13 C25 15 21 16 18 18 L17 27 C16.6 29 15.4 29 15 27 L14 18 C11 16 7 15 3 13 C6 11 12 9 16 5 Z" fill="#6c6ce5" />
      <circle cx="16" cy="12" r="1.4" fill="#070709" />
    </svg>
  )
}

// ---------------------------------------------------------------- the page
export default function Chat({ parts }: { parts: string[] }) {
  const t = useT()
  // Route param is a Kite session id; legacy OpenCode ids still work because
  // the conversation falls back to using the id as the OpenCode id directly.
  const sessionId = parts[0] ?? null
  const wide = useMediaQuery('(min-width: 62em)')
  const { data: info, error: infoError, reload: reloadInfo } = useLoad(() => get<ChatInfo>('/api/chat/info'), [], 30000)
  const { data: kiteSessions, reload: reloadKite } = useLoad(() => listChatSessions().catch(() => [] as KiteChatSession[]), [])
  const { data: envs, reload: reloadEnvs } = useLoad(() => listEnvironments().catch(() => [] as EnvironmentRow[]), [])
  const [sessions, setSessions] = useState<Session[] | null>(null)

  const [railOpen, setRailOpen] = useState(() => loadBoolean(LAYOUT_KEYS.railOpen, false))
  const [rightOpen, setRightOpen] = useState(() => loadBoolean(LAYOUT_KEYS.rightOpen, false))
  const [rightTab, setRightTab] = useState<'plans' | 'reports'>(() => {
    try {
      return localStorage.getItem(LAYOUT_KEYS.rightTab) === 'reports' ? 'reports' : 'plans'
    } catch {
      return 'plans'
    }
  })
  const historySize = useResizable(LAYOUT_KEYS.historyWidth, 270, 200, 400)
  const rightSize = useResizable(LAYOUT_KEYS.rightWidth, 326, 260, 500, -1)
  const [mobileHistory, setMobileHistory] = useState(false)
  const [mobileRight, setMobileRight] = useState(false)
  // Environment picked before any session exists; new sessions start in it.
  const [pendingEnv, setPendingEnv] = useState('default')

  useEffect(() => {
    try {
      localStorage.setItem(LAYOUT_KEYS.railOpen, String(railOpen))
    } catch {
      /* layout only */
    }
  }, [railOpen])
  useEffect(() => {
    try {
      localStorage.setItem(LAYOUT_KEYS.rightOpen, String(rightOpen))
    } catch {
      /* layout only */
    }
  }, [rightOpen])
  useEffect(() => {
    try {
      localStorage.setItem(LAYOUT_KEYS.rightTab, rightTab)
    } catch {
      /* layout only */
    }
  }, [rightTab])

  const kiteById = useMemo(() => new Map((kiteSessions ?? []).map((s) => [s.kite_session_id, s])), [kiteSessions])
  const envById = useMemo(() => new Map((envs ?? []).map((e) => [e.id, e])), [envs])
  const currentKite = sessionId ? kiteById.get(sessionId) : undefined
  const opencodeId = currentKite?.opencode_session_id ?? sessionId

  const schedulesLoad = useLoad(() => listSchedules().catch(() => [] as ScheduleRow[]), [], 60000)
  const plansLoad = useLoad(() => listPlans().catch(() => [] as PlanFile[]), [], 60000)
  const reportsLoad = useLoad(() => listSecretaryReports().catch(() => [] as SecretaryReport[]), [], 60000)
  // Kế hoạch .md đọc từ máy chủ (/api/chat/plans), ghép với lịch chạy của nó.
  const plans = useMemo(
    () => plansFromFiles(plansLoad.data ?? [], schedulesLoad.data ?? []),
    [plansLoad.data, schedulesLoad.data],
  )
  const reloadPlans = () => {
    schedulesLoad.reload()
    plansLoad.reload()
  }
  const reports = reportsLoad.data ?? []

  const loadSessions = useCallback(async () => {
    if (!info?.chat_dir) return
    try {
      const res = await get<{ data: Session[] }>(`${OC}/session${qs({ directory: info.chat_dir, limit: 60 })}`)
      setSessions(res.data.filter((s) => !s.parentID && !s.time.archived).sort((a, b) => b.time.updated - a.time.updated))
    } catch (e) {
      notifyError(e, t('chat.sessions-load-error'))
      setSessions([])
    }
  }, [info?.chat_dir, t])

  const reloadAll = useCallback(() => {
    loadSessions()
    reloadKite()
  }, [loadSessions, reloadKite])

  useEffect(() => {
    if (info?.opencode.reachable && info.ready) loadSessions()
  }, [info?.opencode.reachable, info?.ready, loadSessions])

  async function newSession(envId: string = pendingEnv) {
    try {
      const created = await createChatSession({ environment_id: envId })
      if (created?.kite_session_id) {
        await reloadAll()
        go(`/chat/${created.kite_session_id}`)
        return
      }
    } catch {
      // Back end not there yet: fall back to a plain OpenCode session.
    }
    const res = await attempt(() => post<{ data: Session }>(`${OC}/session`, {}))
    if (res) {
      await loadSessions()
      go(`/chat/${res.data.id}`)
    }
  }

  // Trang Chat tự làm <main> (không có AppShell — quyết định D3): cả trạng
  // thái chờ/không sẵn sàng cũng phải render <main> để landmark luôn có.
  if (!info)
    return (
      <Box component="main" p="md">
        {<Loading error={infoError} />}
      </Box>
    )
  const problem = chatProblem(info, t)
  if (problem)
    return (
      <Box component="main" p="md">
        <Alert color="yellow" title={t('chat.not-ready')} icon={<IconAlertTriangle />}>
          {problem}
          <Group mt="sm">
            <Button size="xs" variant="light" onClick={reloadInfo}>
              {t('chat.check-again')}
            </Button>
          </Group>
        </Alert>
      </Box>
    )

  const versionNote =
    info.opencode.version && info.opencode.version.split('.')[0] !== info.tested_version.split('.')[0]
      ? t('chat.version-mismatch', { version: info.opencode.version, tested: info.tested_version })
      : null

  const history = (
    <SessionList
      sessions={sessions}
      kiteSessions={kiteSessions ?? []}
      envById={envById}
      current={sessionId}
      onNew={() => newSession()}
      onChanged={reloadAll}
    />
  )

  return (
    <Box component="main" className="chat-page">
      {wide ? <IconRail open={railOpen} onToggle={() => setRailOpen((o) => !o)} current="chat" /> : null}
      {wide || mobileHistory ? (
        <>
          {mobileHistory && !wide ? <Box className="chat-overlay-backdrop" onClick={() => setMobileHistory(false)} /> : null}
          <Box className={`chat-history${mobileHistory && !wide ? ' mobile-open' : ''}`} style={{ width: wide ? historySize.width : 300 }}>
            {history}
          </Box>
          {wide ? <Box className={`chat-resizer${historySize.dragging ? ' dragging' : ''}`} onPointerDown={historySize.onPointerDown} /> : null}
        </>
      ) : null}
      <Box className="chat-centre">
        {versionNote ? (
          <Alert color="yellow" py={6} radius={0}>
            {versionNote}
          </Alert>
        ) : null}
        {opencodeId ? (
          <Conversation
            key={opencodeId}
            sessionId={opencodeId}
            kiteSession={currentKite ?? null}
            envs={envs ?? []}
            chatDir={info.chat_dir!}
            wide={wide}
            onSessionsChanged={reloadAll}
            onKiteChanged={reloadKite}
            onEnvsChanged={reloadEnvs}
            onOpenHistory={() => setMobileHistory(true)}
            onOpenRight={() => setMobileRight(true)}
          />
        ) : (
          <EmptyChat
            envs={envs ?? []}
            pendingEnv={pendingEnv}
            onPickEnv={setPendingEnv}
            onNew={() => newSession()}
            onEnvsChanged={reloadEnvs}
            wide={wide}
            onOpenHistory={() => setMobileHistory(true)}
            onOpenRight={() => setMobileRight(true)}
          />
        )}
      </Box>
      {wide ? (
        rightOpen ? (
          <>
            <Box className={`chat-resizer${rightSize.dragging ? ' dragging' : ''}`} onPointerDown={rightSize.onPointerDown} />
            <RightPanel
              width={rightSize.width}
              tab={rightTab}
              onTab={setRightTab}
              plans={plans}
              reports={reports}
              onSchedulesChanged={reloadPlans}
              onClose={() => setRightOpen(false)}
            />
          </>
        ) : (
          <RightStrip planCount={plans.length} reportCount={reports.length} onOpen={(tab) => { setRightTab(tab); setRightOpen(true) }} />
        )
      ) : mobileRight ? (
        <>
          <Box className="chat-overlay-backdrop" onClick={() => setMobileRight(false)} />
          <RightPanel
            width={320}
            tab={rightTab}
            onTab={setRightTab}
            plans={plans}
            reports={reports}
            onSchedulesChanged={reloadPlans}
            onClose={() => setMobileRight(false)}
            mobile
          />
        </>
      ) : null}
    </Box>
  )
}

function chatProblem(info: ChatInfo, t: TFunction): ReactNode {
  if (!info.ready)
    return (
      <Text size="sm">
        {t('chat.no-chat-dir-prefix')}
        {info.chat_dir ?? '~/kite-chat'}). {t('chat.no-chat-dir-suffix')} <Code>kite chat setup</Code>.
      </Text>
    )
  if (!info.opencode.reachable)
    return (
      <Text size="sm">
        {t('chat.opencode-unreachable-prefix')}
        {info.opencode.error ?? t('chat.no-answer')}). {t('chat.opencode-unreachable-middle')} <Code>sudo systemctl enable --now kite-opencode</Code>, {t('chat.opencode-unreachable-after')} <Code>opencode</Code> {t('chat.opencode-unreachable-end')}
      </Text>
    )
  return null
}

// ---------------------------------------------------------------- left icon rail
type NavItem = { path: string; labelKey: DictKey; icon: ComponentType<{ size?: number; stroke?: number }> }

const NAV_ITEMS: NavItem[] = [
  { path: '', labelKey: 'nav.overview', icon: IconLayoutDashboard },
  { path: 'chat', labelKey: 'nav.chat', icon: IconMessages },
  { path: 'environments', labelKey: 'nav.environments', icon: IconFolders },
  { path: 'workers', labelKey: 'nav.workers', icon: IconCpu },
  { path: 'browser', labelKey: 'nav.browser', icon: IconBrowser },
  { path: 'connect', labelKey: 'nav.connect', icon: IconPuzzle },
  { path: 'knowledge', labelKey: 'nav.knowledge', icon: IconBooks },
  { path: 'bench', labelKey: 'nav.bench', icon: IconChartBar },
  { path: 'giam-sat', labelKey: 'nav.monitor', icon: IconActivity },
  { path: 'settings', labelKey: 'nav.settings', icon: IconSettings },
]

function IconRail({ open, onToggle, current }: { open: boolean; onToggle: () => void; current: string }) {
  const t = useT()
  return (
    <Box className="chat-rail" style={{ width: open ? 200 : 64 }}>
      <Box className="chat-rail-brand">
        <KiteMark />
        {open ? <span>Kite</span> : null}
        <ActionIcon variant="subtle" size="sm" onClick={onToggle} title={open ? 'Thu panel' : 'Mở panel'} style={{ marginLeft: 'auto' }}>
          {open ? <IconChevronLeft size={16} /> : <IconChevronRight size={16} />}
        </ActionIcon>
      </Box>
      <Box className="chat-rail-nav">
        {NAV_ITEMS.map((item) => (
          <Tooltip key={item.path} label={open ? '' : t(item.labelKey)} position="right" disabled={open}>
            <button
              type="button"
              className={`chat-rail-item${item.path === current ? ' active' : ''}`}
              onClick={() => go(`/${item.path}`)}
              aria-current={item.path === current ? 'page' : undefined}
            >
              <item.icon size={18} stroke={1.6} />
              {open ? <span>{t(item.labelKey)}</span> : null}
            </button>
          </Tooltip>
        ))}
      </Box>
      <Box className="chat-rail-foot">{open ? t('header.never-push') : ''}</Box>
    </Box>
  )
}

// ---------------------------------------------------------------- history column
type SessionRow = {
  key: string
  kiteId: string | null
  ocId: string | null
  title: string
  updated: number | null
  envId: string | null
}

function SessionList({
  sessions,
  kiteSessions,
  envById,
  current,
  onNew,
  onChanged,
}: {
  sessions: Session[] | null
  kiteSessions: KiteChatSession[]
  envById: Map<string, EnvironmentRow>
  current: string | null
  onNew: () => void
  onChanged: () => void
}) {
  const t = useT()
  // Union of the Kite registry (source of truth for environment + status)
  // and the OpenCode list (legacy sessions not in the registry yet).
  const rows: SessionRow[] = useMemo(() => {
    const byOc = new Map<string, SessionRow>()
    const list: SessionRow[] = (kiteSessions ?? [])
      .filter((k) => k.status !== 'archived')
      .map((k) => {
        const row: SessionRow = {
          key: k.kite_session_id,
          kiteId: k.kite_session_id,
          ocId: k.opencode_session_id ?? null,
          title: k.title || t('chat.untitled'),
          updated: k.updated_at ? new Date(k.updated_at).getTime() : null,
          envId: k.environment_id ?? 'default',
        }
        if (row.ocId) byOc.set(row.ocId, row)
        return row
      })
    for (const s of sessions ?? []) {
      if (s.parentID || s.time.archived || byOc.has(s.id)) continue
      list.push({ key: s.id, kiteId: null, ocId: s.id, title: s.title || t('chat.untitled'), updated: s.time.updated, envId: null })
    }
    return list.sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
  }, [sessions, kiteSessions, t])

  // Grouped by environment: Default first, then by environment name, then
  // sessions with no environment. No search box on this page by design.
  const groups = useMemo(() => {
    const map = new Map<string, SessionRow[]>()
    for (const r of rows) {
      const key = r.envId ?? ''
      if (!map.has(key)) map.set(key, [])
      map.get(key)!.push(r)
    }
    const label = (key: string) =>
      key === 'default' ? t('chat.environment-default') : key === '' ? 'Chưa gắn môi trường' : (envById.get(key) ? envDisplayName(envById.get(key)!) : key)
    return [...map.entries()]
      .sort(([a], [b]) => {
        if (a === 'default') return -1
        if (b === 'default') return 1
        if (a === '') return 1
        if (b === '') return -1
        return label(a).localeCompare(label(b), 'vi')
      })
      .map(([key, items]) => ({ key, label: label(key), items }))
  }, [rows, envById, t])

  return (
    <>
      <Box className="chat-history-head">
        <Button fullWidth leftSection={<IconPlus size={16} />} variant="light" onClick={onNew}>
          {t('chat.new-session')}
        </Button>
      </Box>
      <ScrollArea className="chat-history-list" px={0}>
        {sessions === null && kiteSessions.length === 0 ? (
          <Loading />
        ) : rows.length === 0 ? (
          <Text c="dimmed" size="sm" p="xs">
            {t('chat.no-sessions')}
          </Text>
        ) : (
          <Stack gap={0} pb="md">
            {groups.map((g) => (
              <Box key={g.key}>
                <Text className="chat-history-group">{g.label}</Text>
                {g.items.map((s) => (
                  <Box
                    key={s.key}
                    className={`chat-history-row${s.key === current ? ' active' : ''}`}
                    onClick={() => go(`/chat/${s.key}`)}
                  >
                    <Box style={{ flex: 1, minWidth: 0 }}>
                      <Text size="sm" truncate fw={s.key === current ? 600 : 400}>
                        {s.title}
                      </Text>
                      {s.updated ? (
                        <Text size="xs" c="dimmed">
                          {ago(s.updated)}
                        </Text>
                      ) : null}
                    </Box>
                    <SessionMenu row={s} onChanged={onChanged} />
                  </Box>
                ))}
              </Box>
            ))}
          </Stack>
        )}
      </ScrollArea>
    </>
  )
}

function SessionMenu({ row, onChanged }: { row: SessionRow; onChanged: () => void }) {
  const t = useT()
  const [renaming, setRenaming] = useState(false)
  const [title, setTitle] = useState(row.title)
  if (renaming)
    return (
      <TextInput
        size="xs"
        autoFocus
        value={title}
        onClick={(e) => e.stopPropagation()}
        onChange={(e) => setTitle(e.currentTarget.value)}
        onBlur={() => setRenaming(false)}
        onKeyDown={async (e) => {
          if (e.key === 'Enter' && row.ocId) {
            await attempt(() => patch(`${OC}/session/${row.ocId}`, { title }))
            setRenaming(false)
            onChanged()
          } else if (e.key === 'Escape') setRenaming(false)
        }}
      />
    )
  return (
    <Menu position="bottom-end" withinPortal>
      <Menu.Target>
        <ActionIcon variant="subtle" size="sm" onClick={(e) => e.stopPropagation()}>
          <IconDots size={14} />
        </ActionIcon>
      </Menu.Target>
      <Menu.Dropdown onClick={(e) => e.stopPropagation()}>
        {row.ocId ? (
          <Menu.Item leftSection={<IconPencil size={14} />} onClick={() => setRenaming(true)}>
            {t('chat.rename')}
          </Menu.Item>
        ) : null}
        {row.kiteId ? (
          <Menu.Item
            leftSection={<IconArchive size={14} />}
            onClick={async () => {
              const res = await attempt(() => archiveChatSession(row.kiteId!), t('chat.archived'))
              if (res !== undefined) {
                onChanged()
                go('/chat')
              }
            }}
          >
            {t('chat.archive')}
          </Menu.Item>
        ) : null}
        {row.ocId ? (
          <Menu.Item
            leftSection={<IconTrash size={14} />}
            color="red"
            onClick={async () => {
              if (!confirm(t('chat.delete-session-confirm-oc'))) return
              await attempt(() => del(`${OC}/session/${row.ocId}`))
              onChanged()
              go('/chat')
            }}
          >
            {t('chat.delete')}
          </Menu.Item>
        ) : null}
      </Menu.Dropdown>
    </Menu>
  )
}

// ---------------------------------------------------------------- empty state (real: no seeded messages)
function EmptyChat({
  envs,
  pendingEnv,
  onPickEnv,
  onNew,
  onEnvsChanged,
  wide,
  onOpenHistory,
  onOpenRight,
}: {
  envs: EnvironmentRow[]
  pendingEnv: string
  onPickEnv: (id: string) => void
  onNew: () => void
  onEnvsChanged: () => void
  wide: boolean
  onOpenHistory: () => void
  onOpenRight: () => void
}) {
  const t = useT()
  const [pickerOpen, setPickerOpen] = useState(false)
  const picked = envs.find((e) => e.id === pendingEnv)
  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
            {!wide ? (
              <ActionIcon variant="subtle" onClick={onOpenHistory} aria-label="Lịch sử chat">
                <IconMenu2 size={18} />
              </ActionIcon>
            ) : null}
            <Text fw={600} truncate>
              {t('chat.new-session-title')}
            </Text>
          </Group>
          {!wide ? (
            <ActionIcon variant="subtle" onClick={onOpenRight} aria-label="Kế hoạch và báo cáo">
              <IconLayoutSidebarRight size={18} />
            </ActionIcon>
          ) : null}
        </Group>
      </Box>
      <Stack align="center" justify="center" style={{ flex: 1 }} p="xl">
        <Text c="dimmed" ta="center">
          {t('chat.intro-1')}
          <br />
          {t('chat.intro-2')}
        </Text>
        <EnvPickerPopover
          envs={envs}
          selectedId={pendingEnv}
          locked={false}
          opened={pickerOpen}
          onOpenedChange={setPickerOpen}
          onSelect={(id) => {
            onPickEnv(id)
            setPickerOpen(false)
          }}
          onEnvsChanged={onEnvsChanged}
          trigger={
            <Button variant="default" leftSection={<IconFolders size={16} />} onClick={() => setPickerOpen((o) => !o)}>
              {pendingEnv === 'default' ? t('chat.environment-default') : (picked ? envDisplayName(picked) : pendingEnv)}
            </Button>
          }
        />
        <Button leftSection={<IconPlus size={16} />} onClick={onNew}>
          {t('chat.new-session-title')}
        </Button>
      </Stack>
    </Box>
  )
}

// ---------------------------------------------------------------- one conversation
function Conversation({
  sessionId,
  kiteSession,
  envs,
  chatDir,
  wide,
  onSessionsChanged,
  onKiteChanged,
  onEnvsChanged,
  onOpenHistory,
  onOpenRight,
}: {
  sessionId: string
  kiteSession: KiteChatSession | null
  envs: EnvironmentRow[]
  chatDir: string
  wide: boolean
  onSessionsChanged: () => void
  onKiteChanged: () => void
  onEnvsChanged: () => void
  onOpenHistory: () => void
  onOpenRight: () => void
}) {
  const t = useT()
  const envId = kiteSession?.environment_id ?? 'default'
  const env = envs.find((e) => e.id === envId)
  const isDefault = envId === 'default'
  const [pickedEnv, setPickedEnv] = useState(envId)
  useEffect(() => setPickedEnv(envId), [envId])
  const [session, setSession] = useState<Session | null>(null)
  const [messages, setMessages] = useState<Message[] | null>(null)
  const [live, setLive] = useState<Live | null>(null)
  const [busy, setBusy] = useState(false)
  const [permissions, setPermissions] = useState<Permission[]>([])
  const [forms, setForms] = useState<Form[]>([])
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [agents, setAgents] = useState<{ id: string; name: string; description?: string }[]>([])
  const [contextOpen, setContextOpen] = useState(false)
  const viewport = useRef<HTMLDivElement>(null)
  const nearBottom = useRef(true)

  // Lead agent (BE chuẩn, wave 2): danh sách từ GET /api/chat/lead-agents,
  // lựa chọn của session Kite từ GET .../lead-agent. CHỈ khi endpoint trả
  // 404 (router chat chưa mount) mới dùng lựa chọn đã lưu ở máy này và
  // hiện rõ "chỉ lưu ở máy này". Mặc định hiển thị: worker ready đầu tiên.
  // Danh sách chỉ có worker đang bật: worker tắt (enabled=false) KHÔNG
  // hiện trong menu (BE bỏ qua); worker chưa ready hiện "— chưa kết nối"
  // + disabled, không chọn được.
  const kiteSessionId = kiteSession?.kite_session_id ?? null
  const leadAgentsLoad = useLoad(
    () => listLeadAgents().catch(() => ({ gateway_up: false, lead_agents: [] as LeadAgent[], ready_count: 0 })),
    [],
    30000,
  )
  const leadAgents = leadAgentsLoad.data?.lead_agents ?? []
  const [leadWorkerId, setLeadWorkerId] = useState<string | null>(() => loadLeadWorker(kiteSessionId ?? sessionId))
  const [leadFallback, setLeadFallback] = useState(false)
  useEffect(() => {
    if (!kiteSessionId) return
    let cancelled = false
    getLeadAgent(kiteSessionId)
      .then((choice) => {
        if (cancelled) return
        setLeadFallback(false)
        if (choice.worker_id) setLeadWorkerId(choice.worker_id)
      })
      .catch((e) => {
        if (cancelled) return
        // 404 = router chat chưa mount: dùng lựa chọn lưu ở máy này.
        // Lỗi khác (401/500, lỗi shape) không nuốt vào fallback.
        if (e instanceof ApiError && e.status === 404) {
          setLeadFallback(true)
          setLeadWorkerId(loadLeadWorker(kiteSessionId))
        } else {
          notifyError(e, 'Không tải được Agent trưởng')
        }
      })
    return () => {
      cancelled = true
    }
  }, [kiteSessionId])
  useEffect(() => {
    if (!leadWorkerId && leadAgents.length > 0) {
      const first = leadAgents.find(isLeadAgentReady) ?? leadAgents[0]
      if (first) setLeadWorkerId(first.worker_id)
    }
  }, [leadAgents, leadWorkerId])
  const leadWorker = leadAgents.find((w) => w.worker_id === leadWorkerId) ?? leadAgents.find(isLeadAgentReady) ?? null
  const leadAvailable = leadWorker ? leadWorker.ready : false

  const loadMessages = useCallback(async () => {
    try {
      const res = await get<{ data: Message[] }>(`${OC}/session/${sessionId}/message${qs({ limit: 200 })}`)
      setMessages([...res.data].reverse())
      setLive(null)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [sessionId])

  const loadPending = useCallback(async () => {
    try {
      const [p, f] = await Promise.all([
        get<{ data: Permission[] }>(`${OC}/session/${sessionId}/permission`),
        get<{ data: Form[] }>(`${OC}/session/${sessionId}/form`),
      ])
      setPermissions(p.data)
      setForms(f.data)
    } catch {
      /* the history still shows; the stream brings new requests */
    }
  }, [sessionId])

  const loadSession = useCallback(async () => {
    try {
      const res = await get<{ data: Session }>(`${OC}/session/${sessionId}`)
      setSession(res.data)
      setBusy(!!res.data.time.busy && (!res.data.time.idle || res.data.time.busy > res.data.time.idle))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [sessionId])

  useEffect(() => {
    loadSession()
    loadMessages()
    loadPending()
    get<{ data: { id: string; name: string; description?: string; mode: string; hidden: boolean }[] }>(
      `${OC}/agent?${encodeURIComponent('location[directory]')}=${encodeURIComponent(chatDir)}`,
    )
      .then((res) => setAgents(res.data.filter((a) => a.mode !== 'subagent' && !a.hidden)))
      .catch(() => setAgents([]))
  }, [loadSession, loadMessages, loadPending, chatDir])

  // The server's event stream: every session's events; keep this one's.
  useEffect(() => {
    const source = new EventSource(`${OC}/event`)
    let reconnecting = false
    source.onerror = () => {
      reconnecting = true
    }
    source.onopen = () => {
      if (reconnecting) {
        reconnecting = false
        loadSession()
        loadMessages()
        loadPending()
      }
    }
    source.onmessage = (e) => {
      let event: { type: string; data: any }
      try {
        event = JSON.parse(e.data)
      } catch {
        return
      }
      const d = event.data ?? {}
      const sid = d.sessionID ?? d.form?.sessionID
      if (['session.created', 'session.renamed', 'session.deleted', 'session.archived'].includes(event.type)) {
        onSessionsChanged()
        if (sid === sessionId && event.type === 'session.renamed') setSession((s) => (s ? { ...s, title: d.title } : s))
      }
      if (sid !== sessionId) return
      switch (event.type) {
        case 'session.execution.started':
          setBusy(true)
          setNotice(null)
          break
        case 'session.execution.succeeded':
        case 'session.execution.failed':
        case 'session.execution.interrupted':
          setBusy(false)
          setNotice(null)
          loadMessages()
          loadPending()
          break
        case 'session.step.started':
          setLive({ id: d.assistantMessageID, order: [], parts: {} })
          break
        case 'session.step.ended':
        case 'session.step.failed':
          loadMessages()
          break
        case 'session.text.delta':
        case 'session.reasoning.delta': {
          const kind = event.type === 'session.text.delta' ? 'text' : 'reasoning'
          setLive((l) => appendText(l, d.assistantMessageID, `${kind}:${d.ordinal ?? 0}`, kind, d.delta ?? ''))
          break
        }
        case 'session.tool.input.started':
          setLive((l) => putTool(l, d.assistantMessageID, d.id, d.name, { status: 'streaming' }))
          break
        case 'session.tool.called':
          setLive((l) => putTool(l, d.assistantMessageID, d.id, undefined, { status: 'running', input: d.input }))
          break
        case 'session.tool.success':
          setLive((l) => putTool(l, d.assistantMessageID, d.id, undefined, { status: 'completed', content: d.content, metadata: d.metadata }))
          break
        case 'session.tool.failed':
          setLive((l) => putTool(l, d.assistantMessageID, d.id, undefined, { status: 'error', error: d.error ?? { message: t('chat.tool-error-fallback') } }))
          break
        case 'session.retry.scheduled':
          setNotice(t('chat.retry-notice'))
          break
        case 'session.usage.updated':
          setSession((s) => (s ? { ...s, tokens: d.tokens } : s))
          break
        case 'permission.asked':
          setPermissions((ps) => (ps.some((p) => p.id === d.id) ? ps : [...ps, d as Permission]))
          break
        case 'permission.replied':
          setPermissions((ps) => ps.filter((p) => p.id !== (d.id ?? d.requestID)))
          break
        case 'form.created':
          setForms((fs) => (fs.some((f) => f.id === d.form.id) ? fs : [...fs, d.form as Form]))
          break
        case 'form.replied':
        case 'form.cancelled':
          setForms((fs) => fs.filter((f) => f.id !== d.id))
          break
      }
    }
    return () => source.close()
  }, [sessionId, loadMessages, loadPending, loadSession, onSessionsChanged])

  // Follow the end of the conversation unless the owner scrolled up to read.
  useEffect(() => {
    const el = viewport.current
    if (el && nearBottom.current) el.scrollTop = el.scrollHeight
  }, [messages, live, permissions, forms])

  async function send(text: string): Promise<boolean> {
    try {
      await post(`${OC}/session/${sessionId}/prompt`, { text })
      nearBottom.current = true
      setBusy(true)
      setMessages((m) => [...(m ?? []), { id: `local-${Date.now()}`, type: 'user', text, time: { created: Date.now() } }])
      return true
    } catch (e) {
      notifyError(e, t('chat.send-error'))
      return false
    }
  }

  async function answerPermission(p: Permission, decision: 'once' | 'reject') {
    const ok = await attempt(() => post(`${OC}/session/${sessionId}/permission/${p.id}/reply`, { decision }))
    if (ok !== undefined) setPermissions((ps) => ps.filter((x) => x.id !== p.id))
  }

  // Environment move (Claude-app style): only Default sessions can move.
  // Picking a repo moves the session there for good (one-way, per contract).
  async function moveEnv(to: string) {
    if (!kiteSession || to === envId) return
    setPickedEnv(to)
    const res = await attempt(() => moveChatSession(kiteSession.kite_session_id, to))
    if (res === undefined) setPickedEnv(envId)
    else onKiteChanged()
  }

  async function changeLeadWorker(id: string) {
    setLeadWorkerId(id)
    if (!kiteSessionId) {
      // Session OpenCode cũ, không gắn session Kite: chỉ lưu ở máy này.
      saveLeadWorker(sessionId, id)
      setLeadFallback(true)
      return
    }
    try {
      await setLeadAgent(kiteSessionId, id)
      setLeadFallback(false)
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        // Router chat chưa mount: giữ lựa chọn ở máy này, hiện rõ.
        saveLeadWorker(kiteSessionId, id)
        setLeadFallback(true)
      } else {
        notifyError(e, 'Không đổi được Agent trưởng')
      }
    }
  }

  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0, flex: 1 }}>
            {!wide ? (
              <ActionIcon variant="subtle" onClick={onOpenHistory} aria-label="Lịch sử chat">
                <IconMenu2 size={18} />
              </ActionIcon>
            ) : null}
            <Box style={{ minWidth: 0, flex: 1 }}>
              <Group gap="xs" wrap="nowrap">
                <h1 style={{ flex: 1, minWidth: 0 }}>{session?.title || t('chat.untitled')}</h1>
                <Badge size="sm" variant="light" color={isDefault ? 'gray' : 'indigo'}>
                  {isDefault ? t('chat.environment-default') : env ? envDisplayName(env) : envId}
                </Badge>
              </Group>
              {/* D1 — the lead-agent indicator lives ONLY on this line. */}
              <div className="chat-head-line2">
                <span className={`chat-dot${busy ? ' busy' : leadAvailable ? '' : ' off'}`} />
                <span>
                  Agent trưởng · {leadWorker ? leadAgentLabel(leadWorker) : '—'}
                  {busy ? ' · đang làm việc' : leadWorker && !leadAvailable ? ' · chưa kết nối' : ''}
                  {leadFallback ? ' · chỉ lưu ở máy này' : ''}
                </span>
                {session?.tokens ? (
                  <span>
                    · {session.tokens.input.toLocaleString('vi-VN')} in / {session.tokens.output.toLocaleString('vi-VN')} out
                  </span>
                ) : null}
              </div>
            </Box>
          </Group>
          <Group gap="xs" wrap="nowrap">
            {agents.length > 1 ? (
              <Select
                size="xs"
                w={190}
                data={agents.map((a) => ({ value: a.id, label: a.name || a.id }))}
                value={session?.agent ?? agents[0]?.id}
                onChange={async (v) => {
                  if (!v) return
                  const ok = await attempt(() => post(`${OC}/session/${sessionId}/agent`, { agent: v }))
                  if (ok !== undefined) setSession((s) => (s ? { ...s, agent: v } : s))
                }}
                allowDeselect={false}
              />
            ) : null}
            <Tooltip label="Ngữ cảnh session">
              <ActionIcon variant="subtle" onClick={() => setContextOpen(true)} aria-label="Ngữ cảnh session">
                <IconStack size={18} />
              </ActionIcon>
            </Tooltip>
            {!wide ? (
              <ActionIcon variant="subtle" onClick={onOpenRight} aria-label="Kế hoạch và báo cáo">
                <IconLayoutSidebarRight size={18} />
              </ActionIcon>
            ) : null}
          </Group>
        </Group>
      </Box>
      <ScrollArea
        className="chat-scroll"
        viewportRef={viewport}
        onScrollPositionChange={({ y }) => {
          const el = viewport.current
          if (el) nearBottom.current = el.scrollHeight - y - el.clientHeight < 80
        }}
      >
        <Stack gap="md" className="chat-scroll-inner">
          {error ? <Alert color="red">{error}</Alert> : null}
          {messages === null ? (
            <Loading />
          ) : messages.length === 0 && !live ? (
            <ContextCard env={env ?? null} envId={envId} isDefault={isDefault} />
          ) : null}
          {(messages ?? []).map((m) => (
            <MessageView key={m.id} message={m} />
          ))}
          {live && !(messages ?? []).some((m) => m.id === live.id) ? (
            <AssistantParts parts={live.order.map((k) => live.parts[k])} streaming />
          ) : null}
          {busy && !live ? (
            <Group gap="xs" c="dimmed">
              <Loader size="xs" />
              <Text size="sm">{t('chat.agent-working')}</Text>
            </Group>
          ) : null}
          {notice ? (
            <Text size="sm" c="yellow.9">
              {notice}
            </Text>
          ) : null}
          {permissions.map((p) => (
            <PermissionCard key={p.id} permission={p} onAnswer={answerPermission} />
          ))}
          {forms.map((f) => (
            <FormCard key={f.id} form={f} sessionId={sessionId} onDone={() => setForms((fs) => fs.filter((x) => x.id !== f.id))} />
          ))}
        </Stack>
      </ScrollArea>
      <Composer
        busy={busy}
        envId={envId}
        pickedEnv={pickedEnv}
        envs={envs}
        kiteSession={kiteSession}
        leadAgents={leadAgents}
        leadWorkerId={leadWorker?.worker_id ?? null}
        leadFallback={leadFallback}
        sessionId={sessionId}
        onMoveEnv={moveEnv}
        onLeadWorker={changeLeadWorker}
        onEnvsChanged={onEnvsChanged}
        onSend={send}
        onStop={() => attempt(() => post(`${OC}/session/${sessionId}/interrupt`, {}))}
      />
      {contextOpen ? (
        <ContextPanel
          sessionId={kiteSession?.kite_session_id ?? sessionId}
          envId={envId}
          envName={isDefault ? t('chat.environment-default') : env ? envDisplayName(env) : envId}
          onClose={() => setContextOpen(false)}
        />
      ) : null}
    </Box>
  )
}

// Context card shown at the start of a session: which environment this
// session belongs to, what the agent knows about it, and a link to the
// environment's Context section. Real data only.
function ContextCard({ env, envId, isDefault }: { env: EnvironmentRow | null; envId: string; isDefault: boolean }) {
  const t = useT()
  const lessons = env?.lessons ?? env?.lesson_count ?? null
  return (
    <Card withBorder>
      <Text fw={600}>{t('chat.context-title')}</Text>
      {isDefault ? (
        <Text size="sm" c="dimmed" mt={4}>
          {t('chat.context-default')}
        </Text>
      ) : (
        <Stack gap={4} mt={4}>
          <Text size="sm">
            <b>{env ? envDisplayName(env) : envId}</b>
            {env?.description ? ` — ${env.description}` : ''}
          </Text>
          <Text size="sm" c="dimmed">
            {lessons !== null ? `${lessons} ${t('env.lessons')}` : ''}
            {env?.branch ? ` · ${t('env.branch')}: ${env.branch}` : ''}
          </Text>
          <Group>
            <Button size="xs" variant="light" onClick={() => go(`/environments/${encodeURIComponent(envId)}/context`)}>
              {t('chat.context-open')}
            </Button>
          </Group>
        </Stack>
      )}
    </Card>
  )
}

function appendText(live: Live | null, messageId: string, key: string, kind: 'text' | 'reasoning', delta: string): Live {
  const l = live && live.id === messageId ? live : { id: messageId, order: [], parts: {} }
  const existing = l.parts[key] as { type: 'text' | 'reasoning'; text: string } | undefined
  return {
    ...l,
    order: existing ? l.order : [...l.order, key],
    parts: { ...l.parts, [key]: { type: kind, text: (existing?.text ?? '') + delta } },
  }
}

function putTool(live: Live | null, messageId: string, id: string, name: string | undefined, state: Partial<ToolState>): Live {
  const l = live && live.id === messageId ? live : { id: messageId, order: [], parts: {} }
  const key = `tool:${id}`
  const existing = l.parts[key] as Extract<Part, { type: 'tool' }> | undefined
  const next: Part = {
    type: 'tool',
    id,
    name: name ?? existing?.name ?? '?',
    state: { ...(existing?.state ?? { status: 'streaming' }), ...state } as ToolState,
  }
  return { ...l, order: existing ? l.order : [...l.order, key], parts: { ...l.parts, [key]: next } }
}

// ---------------------------------------------------------------- composer + chips
function Composer({
  busy,
  envId,
  pickedEnv,
  envs,
  kiteSession,
  leadAgents,
  leadWorkerId,
  leadFallback,
  sessionId,
  onMoveEnv,
  onLeadWorker,
  onEnvsChanged,
  onSend,
  onStop,
}: {
  busy: boolean
  envId: string
  pickedEnv: string
  envs: EnvironmentRow[]
  kiteSession: KiteChatSession | null
  leadAgents: LeadAgent[]
  leadWorkerId: string | null
  leadFallback: boolean
  sessionId: string
  onMoveEnv: (to: string) => void
  onLeadWorker: (id: string) => void
  onEnvsChanged: () => void
  onSend: (text: string) => Promise<boolean>
  onStop: () => void
}) {
  const t = useT()
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [pickerOpen, setPickerOpen] = useState(false)
  // "Hỏi trước khi chạy lệnh": kept per session in this browser (see
  // Chat.api.ts — no back-end flag exists yet). The real enforcement is the
  // permission card the agent raises; this chip records the preference.
  const [askBeforeRun, setAskBeforeRun] = useState(() => loadAskBeforeRun(sessionId))
  const isDefault = envId === 'default'
  const envLocked = !!kiteSession && !isDefault
  const picked = envs.find((e) => e.id === pickedEnv)
  const leadWorker = leadAgents.find((w) => w.worker_id === leadWorkerId) ?? null

  async function submit() {
    const value = text.trim()
    if (!value || sending) return
    setSending(true)
    if (await onSend(value)) setText('')
    setSending(false)
  }

  function toggleAsk() {
    const next = !askBeforeRun
    setAskBeforeRun(next)
    saveAskBeforeRun(sessionId, next)
  }

  return (
    <Box className="chat-composer">
      <Box className="chat-composer-inner">
        <div className="chat-chips">
          <EnvPickerPopover
            envs={envs}
            selectedId={pickedEnv}
            locked={envLocked}
            opened={pickerOpen}
            onOpenedChange={setPickerOpen}
            onSelect={(id) => {
              setPickerOpen(false)
              if (kiteSession && isDefault) onMoveEnv(id)
            }}
            onEnvsChanged={onEnvsChanged}
            trigger={
              <button type="button" className="chat-chip" disabled={envLocked} onClick={() => setPickerOpen((o) => !o)} title={envLocked ? 'Môi trường đã khóa cho phiên này' : 'Chọn môi trường'}>
                {envLocked ? <IconLock size={13} /> : <IconFolders size={13} />}
                <span>{picked ? envDisplayName(picked) : isDefault ? t('chat.environment-default') : envId}</span>
                {envLocked ? null : <IconChevronDown size={13} />}
              </button>
            }
          />
          <Menu position="top-start" withinPortal>
            <Menu.Target>
              <button type="button" className="chat-chip" title="Agent trưởng">
                <IconCpu size={13} />
                <span>Agent trưởng · {leadWorker ? leadAgentLabel(leadWorker) : '—'}</span>
                <IconChevronDown size={13} />
              </button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Label>Agent trưởng chạy trên worker</Menu.Label>
              {leadFallback ? <Menu.Item disabled>Endpoint lead-agent chưa có trên máy chủ — lựa chọn chỉ lưu ở máy này.</Menu.Item> : null}
              {leadAgents.length === 0 ? <Menu.Item disabled>Chưa có worker nào</Menu.Item> : null}
              {leadAgents.map((w) => {
                const available = w.ready
                return (
                  <Menu.Item
                    key={w.worker_id}
                    disabled={!available}
                    leftSection={w.worker_id === leadWorkerId ? <IconCheck size={14} /> : undefined}
                    onClick={() => onLeadWorker(w.worker_id)}
                  >
                    {leadAgentLabel(w)}
                    {available ? '' : ' — chưa kết nối'}
                  </Menu.Item>
                )
              })}
            </Menu.Dropdown>
          </Menu>
          <button type="button" className="chat-chip" aria-pressed={askBeforeRun} onClick={toggleAsk} title="Agent hỏi trước khi chạy lệnh">
            <IconCheck size={13} />
            <span>Hỏi trước khi chạy lệnh</span>
          </button>
        </div>
        <Group gap="xs" align="flex-end" wrap="nowrap">
          <Textarea
            style={{ flex: 1 }}
            autosize
            minRows={1}
            maxRows={8}
            placeholder={busy ? t('chat.composer-busy') : t('chat.composer-placeholder')}
            value={text}
            onChange={(e) => setText(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                submit()
              }
            }}
          />
          {busy ? (
            <Tooltip label={t('chat.stop-turn')}>
              <ActionIcon size={36} color="red" variant="light" onClick={onStop}>
                <IconPlayerStopFilled size={18} />
              </ActionIcon>
            </Tooltip>
          ) : null}
          <ActionIcon size={36} onClick={submit} loading={sending} disabled={!text.trim()} title={t('chat.send')}>
            <IconSend size={18} />
          </ActionIcon>
        </Group>
      </Box>
    </Box>
  )
}

// ---------------------------------------------------------------- environment picker (340px, Claude style)
function envPathLabel(e: EnvironmentRow): string {
  return e.path ?? e.url ?? (e.owner && e.repo ? `${e.owner}/${e.repo}` : e.id)
}

function EnvPickerPopover({
  envs,
  selectedId,
  locked,
  opened,
  onOpenedChange,
  onSelect,
  onEnvsChanged,
  trigger,
}: {
  envs: EnvironmentRow[]
  selectedId: string
  locked: boolean
  opened: boolean
  onOpenedChange: (open: boolean) => void
  onSelect: (id: string) => void
  onEnvsChanged: () => void
  trigger: ReactNode
}) {
  const t = useT()
  const [showAdd, setShowAdd] = useState(false)
  useEffect(() => {
    if (!opened) setShowAdd(false)
  }, [opened])
  return (
    <Popover opened={opened} onChange={onOpenedChange} width={340} position="top-start" withinPortal>
      <Popover.Target>{trigger}</Popover.Target>
      <Popover.Dropdown p={6}>
        {locked ? (
          <Text size="xs" c="dimmed" px={8} py={6}>
            Môi trường đã khóa cho phiên này — không đổi được giữa chừng.
          </Text>
        ) : null}
        <Stack gap={0}>
          <EnvPickerRow
            name={t('chat.environment-default')}
            path="Phiên chưa gắn repo"
            selected={selectedId === 'default'}
            onClick={() => onSelect('default')}
          />
          {envs
            .filter((e) => e.id !== 'default')
            .map((e) => (
              <EnvPickerRow
                key={e.id}
                name={envDisplayName(e)}
                path={envPathLabel(e)}
                selected={selectedId === e.id}
                onClick={() => onSelect(e.id)}
              />
            ))}
        </Stack>
        <Box style={{ borderTop: '1px solid var(--mantine-color-default-border)', marginTop: 4, paddingTop: 4 }}>
          {showAdd ? (
            <AddEnvironmentForm
              onAdded={(created) => {
                onEnvsChanged()
                onSelect(created.id)
              }}
              onCancel={() => setShowAdd(false)}
            />
          ) : (
            <button type="button" className="chat-env-row" onClick={() => setShowAdd(true)}>
              <IconPlus size={15} />
              <span className="chat-env-name">Thêm môi trường</span>
            </button>
          )}
        </Box>
      </Popover.Dropdown>
    </Popover>
  )
}

function EnvPickerRow({ name, path, selected, onClick }: { name: string; path: string; selected: boolean; onClick: () => void }) {
  return (
    <button type="button" className="chat-env-row" onClick={onClick}>
      <Box style={{ flex: 1, minWidth: 0 }}>
        <span className="chat-env-name">{name}</span>
        <span className="chat-env-path">{path}</span>
      </Box>
      {selected ? <IconCheck size={15} color="var(--mantine-color-indigo-4)" /> : null}
    </button>
  )
}

// The same create-environment form as the Environments page (name, kind,
// path, GitHub URL). Creating here adds the environment to the picker,
// selects it, and the Environments page shows it too — one list, one
// back end (POST /api/environments).
function AddEnvironmentForm({ onAdded, onCancel }: { onAdded: (e: EnvironmentRow) => void; onCancel: () => void }) {
  const t = useT()
  const [kind, setKind] = useState<'github' | 'local'>('github')
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [path, setPath] = useState('')
  const [busy, setBusy] = useState(false)
  const valid = name.trim() && path.trim()
  return (
    <Stack gap="xs" p={8}>
      <Text fw={600} size="sm">
        {t('env.add-title')}
      </Text>
      <TextInput label={t('env.form-name')} placeholder={t('env.form-name-ph')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
      <Select
        label={t('env.form-kind')}
        data={[
          { value: 'github', label: t('env.kind-github') },
          { value: 'local', label: t('env.kind-local') },
        ]}
        value={kind}
        onChange={(v) => setKind(v === 'local' ? 'local' : 'github')}
        allowDeselect={false}
      />
      <TextInput
        label={t('env.form-path')}
        placeholder={t('env.form-path-ph')}
        description={kind === 'github' ? t('env.form-path-desc-github') : t('env.form-path-desc-local')}
        value={path}
        onChange={(e) => setPath(e.currentTarget.value)}
        leftSection={<IconFolder size={16} />}
        required
      />
      {kind === 'github' ? (
        <TextInput
          label={t('env.form-url')}
          placeholder={t('env.form-url-ph')}
          value={url}
          onChange={(e) => setUrl(e.currentTarget.value)}
          leftSection={<IconBrandGithub size={16} />}
        />
      ) : null}
      <Group justify="flex-end">
        <Button variant="default" size="xs" onClick={onCancel}>
          {t('env.form-cancel')}
        </Button>
        <Button
          size="xs"
          leftSection={<IconPlus size={14} />}
          loading={busy}
          disabled={!valid}
          onClick={async () => {
            setBusy(true)
            const res = await attempt(
              () =>
                createEnvironment({
                  name: name.trim(),
                  path: path.trim(),
                  url: kind === 'github' ? url.trim() || undefined : undefined,
                }),
              t('env.form-added'),
            )
            setBusy(false)
            if (res) onAdded(res)
          }}
        >
          {t('env.form-add')}
        </Button>
      </Group>
    </Stack>
  )
}

// ---------------------------------------------------------------- right rail
function RightStrip({ planCount, reportCount, onOpen }: { planCount: number; reportCount: number; onOpen: (tab: 'plans' | 'reports') => void }) {
  return (
    <Box className="chat-right-strip">
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('plans')} title="Kế hoạch" aria-label="Kế hoạch">
        <IconCalendarClock size={18} />
        {planCount > 0 ? <span className="chat-strip-count">{planCount}</span> : null}
      </button>
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('reports')} title="Báo cáo" aria-label="Báo cáo">
        <IconFileReport size={18} />
        {reportCount > 0 ? <span className="chat-strip-count">{reportCount}</span> : null}
      </button>
    </Box>
  )
}

function RightPanel({
  width,
  tab,
  onTab,
  plans,
  reports,
  onSchedulesChanged,
  onClose,
  mobile,
}: {
  width: number
  tab: 'plans' | 'reports'
  onTab: (tab: 'plans' | 'reports') => void
  plans: PlanRow[]
  reports: SecretaryReport[]
  onSchedulesChanged: () => void
  onClose: () => void
  mobile?: boolean
}) {
  return (
    <Box className={`chat-right${mobile ? ' mobile-open' : ''}`} style={{ width }}>
      <Box className="chat-right-head">
        <div className="chat-pill-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === 'plans'} className={`chat-pill-tab${tab === 'plans' ? ' active' : ''}`} onClick={() => onTab('plans')}>
            Kế hoạch
          </button>
          <button type="button" role="tab" aria-selected={tab === 'reports'} className={`chat-pill-tab${tab === 'reports' ? ' active' : ''}`} onClick={() => onTab('reports')}>
            Báo cáo
          </button>
        </div>
        <ActionIcon variant="subtle" size="sm" onClick={onClose} aria-label="Thu khung phải">
          <IconX size={16} />
        </ActionIcon>
      </Box>
      <Box className="chat-right-body">
        {tab === 'plans' ? <PlansTab plans={plans} onChanged={onSchedulesChanged} /> : <ReportsTab reports={reports} />}
      </Box>
    </Box>
  )
}

// ---------------------------------------------------------------- Kế hoạch tab
function WeekdayPicker({ value, onChange }: { value: number[]; onChange: (v: number[]) => void }) {
  return (
    <div className="chat-weekdays">
      {WEEKDAYS.map((d) => (
        <button
          key={d.value}
          type="button"
          className="chat-weekday"
          aria-pressed={value.includes(d.value)}
          onClick={() => onChange(value.includes(d.value) ? value.filter((v) => v !== d.value) : [...value, d.value].sort())}
        >
          {d.label}
        </button>
      ))}
    </div>
  )
}

function PlansTab({ plans, onChanged }: { plans: PlanRow[]; onChanged: () => void }) {
  const [editing, setEditing] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [openDraft, setOpenDraft] = useState<string | null>(null)
  // Nội dung .md đọc từ máy chủ (/api/chat/plans/{name}), không còn bản nháp localStorage.
  const [contents, setContents] = useState<Record<string, string>>({})
  const openPlan = async (name: string) => {
    setOpenDraft((o) => (o === name ? null : name))
    if (contents[name] === undefined) {
      try {
        const got = await getPlan(name)
        setContents((c) => ({ ...c, [name]: got.content }))
      } catch (e) {
        notifyError(e, 'Không tải được nội dung kế hoạch')
      }
    }
  }

  return (
    <Stack gap={0}>
      {plans.length === 0 && !adding ? (
        <Text size="sm" c="dimmed">
          Chưa có kế hoạch nào. Thêm kế hoạch để Agent trưởng chạy theo lịch.
        </Text>
      ) : null}
      {plans.map((plan) => (
        <Box key={plan.plan_path} className="chat-plan-row">
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm" fw={600} truncate style={{ cursor: 'pointer' }} onClick={() => void openPlan(plan.name)}>
              {plan.name}
            </Text>
            {editing === plan.plan_path ? null : (
              <button type="button" className="chat-link-btn" onClick={() => setEditing(plan.plan_path)}>
                Sửa
              </button>
            )}
          </Group>
          {editing === plan.plan_path ? (
            <ScheduleEditor
              planPath={plan.plan_path}
              schedule={plan.schedule}
              onDone={() => {
                setEditing(null)
                onChanged()
              }}
              onCancel={() => setEditing(null)}
            />
          ) : (
            <div className="chat-schedule-line">
              {plan.schedule ? (
                <>
                  Lịch chạy: {scheduleSummary(plan.schedule)} ·{' '}
                  <button type="button" className="chat-link-btn" onClick={() => setEditing(plan.plan_path)}>
                    Sửa
                  </button>
                </>
              ) : (
                <>
                  Chưa đặt lịch chạy ·{' '}
                  <button type="button" className="chat-link-btn" onClick={() => setEditing(plan.plan_path)}>
                    Đặt lịch
                  </button>
                </>
              )}
            </div>
          )}
          {openDraft === plan.name ? (
            <Text size="sm" c="dimmed" mt={6} style={{ whiteSpace: 'pre-wrap' }}>
              {contents[plan.name] === undefined ? 'Đang tải…' : contents[plan.name] || '(Kế hoạch chưa có nội dung.)'}
            </Text>
          ) : null}
        </Box>
      ))}
      {adding ? (
        <AddPlanForm onDone={() => { setAdding(false); onChanged() }} onCancel={() => setAdding(false)} />
      ) : (
        <Button variant="light" size="sm" leftSection={<IconPlus size={15} />} onClick={() => setAdding(true)}>
          Thêm kế hoạch
        </Button>
      )}
    </Stack>
  )
}

// Compact schedule editor: one line by default, the edit form only opens
// on "Sửa" / "Đặt lịch", and collapses again after save or delete.
function ScheduleEditor({ planPath, schedule, onDone, onCancel }: { planPath: string; schedule: ScheduleRow | null; onDone: () => void; onCancel: () => void }) {
  const [weekdays, setWeekdays] = useState<number[]>(schedule?.weekdays ?? [1, 3, 5])
  const [runAt, setRunAt] = useState(schedule?.run_at ?? '08:00')
  const [busy, setBusy] = useState(false)
  const valid = /^\d{2}:\d{2}$/.test(runAt) && weekdays.length > 0
  return (
    <Stack gap={6} mt={8}>
      <WeekdayPicker value={weekdays} onChange={setWeekdays} />
      <Group gap={6} wrap="nowrap">
        <TextInput type="time" value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label="Giờ chạy" />
        <Button
          size="xs"
          loading={busy}
          disabled={!valid}
          onClick={async () => {
            setBusy(true)
            const res = schedule
              ? await attempt(() => updatePlanSchedule(schedule.id, { run_at: runAt, weekdays }), 'Đã lưu lịch chạy')
              : await attempt(() => createPlanSchedule({ plan_path: planPath, run_at: runAt, weekdays }), 'Đã đặt lịch chạy')
            setBusy(false)
            if (res) onDone()
          }}
        >
          Lưu
        </Button>
        <button type="button" className="chat-link-btn" onClick={onCancel}>
          Hủy
        </button>
      </Group>
      {schedule ? (
        <Box>
          <button
            type="button"
            className="chat-link-btn danger"
            onClick={async () => {
              const done = await attempt(() => deletePlanSchedule(schedule.id), 'Đã xóa lịch chạy')
              if (done !== undefined) onDone()
            }}
          >
            Xóa lịch
          </button>
        </Box>
      ) : null}
    </Stack>
  )
}

function AddPlanForm({ onDone, onCancel }: { onDone: () => void; onCancel: () => void }) {
  const [name, setName] = useState('')
  const [content, setContent] = useState('')
  const [weekdays, setWeekdays] = useState<number[]>([1, 3, 5])
  const [runAt, setRunAt] = useState('08:00')
  const [busy, setBusy] = useState(false)
  const valid = name.trim() && /^\d{2}:\d{2}$/.test(runAt) && weekdays.length > 0
  return (
    <Card withBorder p="sm" mt={8}>
      <Stack gap="xs">
        <Text fw={600} size="sm">
          Thêm kế hoạch
        </Text>
        <TextInput label="Tên kế hoạch" placeholder="vd: dọn inbox cuối tuần" value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <Textarea label="Nội dung (.md)" placeholder="Mục tiêu, các bước, tiêu chí xong…" autosize minRows={3} maxRows={8} value={content} onChange={(e) => setContent(e.currentTarget.value)} />
        <Text size="xs" fw={500}>
          Lịch chạy lặp
        </Text>
        <WeekdayPicker value={weekdays} onChange={setWeekdays} />
        <TextInput type="time" value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label="Giờ chạy" />
        <Group justify="flex-end">
          <Button variant="default" size="xs" onClick={onCancel}>
            Hủy
          </Button>
          <Button
            size="xs"
            loading={busy}
            disabled={!valid}
            onClick={async () => {
              const planPath = name.trim().endsWith('.md') ? name.trim() : `${name.trim()}.md`
              setBusy(true)
              // Một lệnh tạo cả file .md lẫn lịch chạy trên máy chủ (/api/chat/plans).
              const res = await attempt(
                () => createPlan({ name: planPath, content, schedule: { weekdays, run_at: runAt } }),
                'Đã thêm kế hoạch',
              )
              setBusy(false)
              if (res) onDone()
            }}
          >
            Thêm kế hoạch
          </Button>
        </Group>
      </Stack>
    </Card>
  )
}

// ---------------------------------------------------------------- Báo cáo tab
function ReportsTab({ reports }: { reports: SecretaryReport[] }) {
  const [current, setCurrent] = useState<{ date: string; markdown: string } | null>(null)
  if (current)
    return (
      <Stack gap="xs">
        <Group gap="xs">
          <button type="button" className="chat-link-btn" onClick={() => setCurrent(null)}>
            ← Báo cáo
          </button>
          <Text size="sm" fw={600}>
            {current.date}
          </Text>
        </Group>
        <Markdown text={current.markdown} />
      </Stack>
    )
  return (
    <Stack gap={6}>
      {reports.length === 0 ? (
        <Text size="sm" c="dimmed">
          Chưa có báo cáo thư ký 00:00 nào.
        </Text>
      ) : (
        reports.map((r) => (
          <button
            key={r.date}
            type="button"
            className="chat-env-row"
            onClick={async () => {
              const data = await attempt(() => loadSecretaryReport(r.date))
              if (data) setCurrent(data)
            }}
          >
            <Box style={{ flex: 1, minWidth: 0 }}>
              <span className="chat-env-name">{r.title || `Báo cáo ${r.date}`}</span>
              <span className="chat-env-path">{r.date}</span>
            </Box>
            <IconChevronRight size={15} />
          </button>
        ))
      )}
    </Stack>
  )
}

// ---------------------------------------------------------------- session context panel (3 tiers)
function ContextPanel({ sessionId, envId, envName, onClose }: { sessionId: string; envId: string; envName: string; onClose: () => void }) {
  const [loading, setLoading] = useState(true)
  const [tiers, setTiers] = useState<{ key: string; label: string; tokens: number | null; detail: string | null; estimated?: boolean }[]>([])
  const [total, setTotal] = useState<number | null>(null)
  const [estimated, setEstimated] = useState(false)

  useEffect(() => {
    let cancelled = false
    ;(async () => {
      // Endpoint thật (shape chuẩn: tiers/total_tokens). CHỈ 404 (router
      // chưa mount) mới rơi về ngữ cảnh môi trường với nhãn "ước tính";
      // lỗi khác — kể cả lỗi shape — hiện thẳng, không nuốt vào fallback.
      try {
        const ctx = await getSessionContext(sessionId)
        if (cancelled) return
        setTiers(ctx.tiers.map((tier) => ({ ...tier, estimated: false })))
        setTotal(ctx.total_tokens)
        setEstimated(false)
      } catch (e) {
        if (cancelled) return
        if (!(e instanceof ApiError && e.status === 404)) {
          const message = e instanceof Error ? e.message : String(e)
          setTiers([
            { key: 'repo', label: 'Repo (.kite.md)', tokens: null, detail: `Không tải được ngữ cảnh: ${message}` },
            { key: 'session', label: 'Session', tokens: null, detail: `Không tải được ngữ cảnh: ${message}` },
            { key: 'task', label: 'Task', tokens: null, detail: `Không tải được ngữ cảnh: ${message}` },
          ])
          setTotal(null)
          return
        }
        try {
          const envCtx = await getEnvContext(envId)
          if (cancelled) return
          const chars =
            (envCtx.preview?.length ?? 0) + (envCtx.agents_md?.content?.length ?? 0) + (envCtx.description?.length ?? 0)
          const repoTokens = estimateTokens(chars)
          setTiers([
            { key: 'repo', label: 'Repo (.kite.md)', tokens: repoTokens, detail: envCtx.description ?? envName, estimated: true },
            { key: 'session', label: 'Session', tokens: null, detail: 'Chưa có dữ liệu — cần endpoint GET /api/chat/sessions/{id}/context.' },
            { key: 'task', label: 'Task', tokens: null, detail: 'Chưa có dữ liệu — cần endpoint GET /api/chat/sessions/{id}/context.' },
          ])
          setTotal(repoTokens)
          setEstimated(true)
        } catch {
          if (!cancelled) {
            setTiers([
              { key: 'repo', label: 'Repo (.kite.md)', tokens: null, detail: 'Không tải được ngữ cảnh môi trường.' },
              { key: 'session', label: 'Session', tokens: null, detail: 'Chưa có dữ liệu.' },
              { key: 'task', label: 'Task', tokens: null, detail: 'Chưa có dữ liệu.' },
            ])
            setTotal(null)
          }
        }
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [sessionId, envId, envName])

  const pct = total === null ? 0 : Math.min(100, Math.round((total / CONTEXT_TOKEN_BUDGET) * 100))
  return (
    <Box className="chat-context-panel">
      <Box className="chat-right-head">
        <Text fw={600} size="sm" style={{ flex: 1 }}>
          Ngữ cảnh session
        </Text>
        <ActionIcon variant="subtle" size="sm" onClick={onClose} aria-label="Đóng ngữ cảnh">
          <IconX size={16} />
        </ActionIcon>
      </Box>
      <Box className="chat-context-body">
        <Text size="sm" fw={600} mb={4}>
          {total === null ? '—' : `~${total.toLocaleString('vi-VN')}`} / {CONTEXT_TOKEN_BUDGET.toLocaleString('vi-VN')} token
        </Text>
        <Box className="chat-meter" mb={4}>
          <div style={{ width: `${pct}%` }} />
        </Box>
        {estimated ? (
          <Text size="xs" c="dimmed" mb="sm">
            Số token là ước tính (số ký tự ÷ 4) từ ngữ cảnh môi trường thật; Session và Task chưa có dữ liệu.
          </Text>
        ) : (
          <Text size="xs" c="dimmed" mb="sm">
            Tổng so với trần {CONTEXT_TOKEN_BUDGET.toLocaleString('vi-VN')} token.
          </Text>
        )}
        {loading ? (
          <Loading />
        ) : (
          tiers.map((tier) => (
            <Box key={tier.key} className="chat-tier">
              <Group justify="space-between" wrap="nowrap">
                <Text size="sm" fw={600}>
                  {tier.label}
                </Text>
                <Text size="sm" c="dimmed">
                  {tier.tokens === null ? '—' : `${tier.estimated ? '~' : ''}${tier.tokens.toLocaleString('vi-VN')} token`}
                </Text>
              </Group>
              {tier.detail ? (
                <Text size="xs" c="dimmed" mt={4} style={{ whiteSpace: 'pre-wrap' }}>
                  {tier.detail}
                </Text>
              ) : null}
            </Box>
          ))
        )}
      </Box>
    </Box>
  )
}

// ---------------------------------------------------------------- messages
function MessageView({ message: m }: { message: Message }) {
  const t = useT()
  switch (m.type) {
    case 'user':
      return (
        <Group justify="flex-end">
          <div className="bubble-user">{m.text}</div>
        </Group>
      )
    case 'assistant':
      return (
        <Stack gap={6}>
          <AssistantParts parts={m.content ?? []} />
          {m.error ? (
            <Alert color="red" py={6} title={t('chat.model-error')}>
              {m.error.message}
            </Alert>
          ) : null}
        </Stack>
      )
    case 'shell':
      return (
        <Card withBorder p="xs">
          <Text size="xs" c="dimmed">
            shell ({m.status})
          </Text>
          <Code block>{`$ ${m.command}\n${m.output?.output ?? ''}`}</Code>
        </Card>
      )
    case 'idle':
      if (m.outcome === 'failed' && m.error)
        return (
          <Alert color="red" py={6} title={t('chat.turn-error')}>
            {m.error.message}
          </Alert>
        )
      if (m.outcome === 'interrupted')
        return (
          <Text size="xs" c="dimmed" ta="center">
            {t('chat.stopped')}
          </Text>
        )
      return null
    case 'synthetic':
    case 'system':
    case 'skill':
      return <Fold label={m.description || (m.type === 'skill' ? 'skill' : t('chat.system-note'))} text={m.text ?? ''} />
    case 'agent-switched':
      return (
        <Text size="xs" c="dimmed" ta="center">
          {t('chat.agent-switched', { agent: m.agent ?? '' })}
        </Text>
      )
    case 'model-switched':
      return (
        <Text size="xs" c="dimmed" ta="center">
          {t('chat.model-switched', { model: m.model?.id ?? '' })}
        </Text>
      )
    default:
      if (m.type.startsWith('compaction'))
        return (
          <Text size="xs" c="dimmed" ta="center">
            {t('chat.compaction')}
          </Text>
        )
      return null
  }
}

function Fold({ label, text }: { label: string; text: string }) {
  const [open, setOpen] = useState(false)
  return (
    <Box>
      <UnstyledButton onClick={() => setOpen((o) => !o)}>
        <Group gap={4} c="dimmed">
          {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          <Text size="xs">{label}</Text>
        </Group>
      </UnstyledButton>
      <Collapse expanded={open}>
        <Text size="sm" c="dimmed" style={{ whiteSpace: 'pre-wrap' }} pl="md">
          {text}
        </Text>
      </Collapse>
    </Box>
  )
}

function AssistantParts({ parts, streaming }: { parts: Part[]; streaming?: boolean }) {
  const t = useT()
  return (
    <Stack gap={6}>
      {parts.map((p, i) => {
        if (p.type === 'text') return p.text.trim() ? <Markdown key={i} text={p.text} /> : null
        if (p.type === 'reasoning') return p.text.trim() ? <Fold key={i} label={t('chat.thinking')} text={p.text} /> : null
        return <ToolCard key={p.id} name={p.name} state={p.state} />
      })}
      {streaming && parts.length === 0 ? (
        <Group gap="xs" c="dimmed">
          <Loader size="xs" />
          <Text size="sm">{t('chat.writing')}</Text>
        </Group>
      ) : null}
    </Stack>
  )
}

function ToolCard({ name, state }: { name: string; state: ToolState }) {
  const t = useT()
  const [open, setOpen] = useState(false)
  const output = toolOutput(state)
  const result = useMemo(() => parseJson(output), [output])
  const isKite = /^kite[_.:-]/.test(name)
  const tool = name.replace(/^kite[_.:-]/, '')
  const summary = toolSummary(tool, state.input)
  const color = state.status === 'error' ? 'red' : state.status === 'completed' ? 'teal' : 'blue'
  return (
    <Paper withBorder p={8} radius="md">
      <Group gap={8} wrap="nowrap" className="clickable" onClick={() => setOpen((o) => !o)} style={{ borderRadius: 6 }}>
        {state.status === 'completed' ? (
          <IconCheck size={16} color={`var(--mantine-color-${color}-5)`} />
        ) : state.status === 'error' ? (
          <IconAlertTriangle size={16} color="var(--mantine-color-red-5)" />
        ) : (
          <Loader size={14} />
        )}
        <IconTool size={14} color="var(--mantine-color-dimmed)" />
        <Text size="sm" fw={600}>
          {toolLabel(name, t)}
        </Text>
        <Text size="sm" c="dimmed" truncate style={{ flex: 1 }}>
          {summary}
        </Text>
        {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
      </Group>
      {state.status === 'error' && state.error ? (
        <Text size="sm" c="red" mt={4}>
          {state.error.message}
        </Text>
      ) : null}
      {isKite && result ? <KiteActions tool={tool} result={result} /> : null}
      <Collapse expanded={open}>
        <Stack gap={6} mt={6}>
          {state.input !== undefined ? (
            <>
              <Text size="xs" c="dimmed">
                {t('chat.tool-input')}
              </Text>
              <JsonView data={state.input} maxHeight={220} />
            </>
          ) : null}
          {output ? (
            <>
              <Text size="xs" c="dimmed">
                {t('chat.tool-output')}
              </Text>
              <JsonView data={result ?? output} maxHeight={320} />
            </>
          ) : null}
        </Stack>
      </Collapse>
    </Paper>
  )
}

function toolSummary(tool: string, input: any): string {
  if (!input || typeof input !== 'object') return typeof input === 'string' ? short(input, 90) : ''
  if (tool === 'start_task') return short(`${input.goal ?? ''}${input.repo ? ` · ${input.repo}` : ''}`, 110)
  if (input.command) return short(input.command, 110)
  if (input.task_id) return input.task_id
  if (input.repo) return input.repo
  if (input.questions?.[0]?.question) return short(input.questions[0].question, 110)
  return short(JSON.stringify(input), 110)
}

/** Buttons under Kite's tool results: open the task; apply and commit are the owner's clicks. */
function KiteActions({ tool, result }: { tool: string; result: any }) {
  const t = useT()
  const taskId: string | undefined = result?.task_id
  if (!taskId) return null
  const ready = tool === 'task_result' && result.ready && result.patch
  const applied = tool === 'apply_result' && result.applied
  return (
    <Group gap="xs" mt={6}>
      <Button size="compact-xs" variant="light" onClick={() => go(`/tasks/${encodeURIComponent(taskId)}`)}>
        {t('chat.open-task')}
      </Button>
      {ready ? (
        <ConfirmButton
          size="compact-xs"
          color="teal"
          label={t('chat.apply-patch')}
          title={t('chat.apply-patch-title')}
          message={<Text size="sm">{t('chat.apply-patch-message', { task: taskId })}</Text>}
          confirmLabel={t('chat.apply')}
          onConfirm={() => attempt(() => post(`/api/tasks/${encodeURIComponent(taskId)}/apply`), t('chat.applied'))}
        />
      ) : null}
      {ready || applied ? (
        <ConfirmButton
          size="compact-xs"
          variant="light"
          label={t('chat.commit')}
          title={t('chat.commit-title')}
          askText
          textLabel={t('chat.commit-message-label')}
          message={<Text size="sm">{t('chat.commit-explain')}</Text>}
          confirmLabel={t('chat.tool.commit-result')}
          onConfirm={(message) => attempt(() => post(`/api/tasks/${encodeURIComponent(taskId)}/commit`, { message }), t('chat.committed'))}
        />
      ) : null}
    </Group>
  )
}

function PermissionCard({ permission: p, onAnswer }: { permission: Permission; onAnswer: (p: Permission, d: 'once' | 'reject') => void }) {
  const t = useT()
  return (
    <Alert color="yellow" title={p.action === 'shell' ? t('chat.permission-shell') : t('chat.permission-other', { action: p.action })}>
      <Stack gap="xs">
        {p.message ? <Text size="sm">{p.message}</Text> : null}
        <Code block>{p.resources.join('\n')}</Code>
        <Group gap="xs">
          <Button size="xs" color="yellow" onClick={() => onAnswer(p, 'once')}>
            {t('chat.allow-once')}
          </Button>
          <Button size="xs" variant="default" onClick={() => onAnswer(p, 'reject')}>
            {t('chat.reject')}
          </Button>
        </Group>
      </Stack>
    </Alert>
  )
}

function FormCard({ form, sessionId, onDone }: { form: Form; sessionId: string; onDone: () => void }) {
  const t = useT()
  const [answer, setAnswer] = useState<Record<string, string | string[]>>({})
  const [custom, setCustom] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const complete = form.fields.every((f) => {
    const v = custom[f.key]?.trim() || answer[f.key]
    return Array.isArray(v) ? v.length > 0 : !!v
  })
  return (
    <Card withBorder>
      <Text fw={600} mb="xs">
        {t('chat.agent-asks')}
      </Text>
      <Stack gap="md">
        {form.fields.map((f) => (
          <Stack key={f.key} gap={6}>
            <Text size="sm" fw={500}>
              {f.description || f.title}
            </Text>
            {f.options?.length ? (
              f.multiple || f.type === 'array' ? (
                <Checkbox.Group value={(answer[f.key] as string[]) ?? []} onChange={(v) => setAnswer((a) => ({ ...a, [f.key]: v }))}>
                  <Stack gap={4}>
                    {f.options.map((o) => (
                      <Checkbox key={o.value} value={o.value} label={o.label ?? o.value} description={o.description} />
                    ))}
                  </Stack>
                </Checkbox.Group>
              ) : (
                <Radio.Group value={(answer[f.key] as string) ?? ''} onChange={(v) => setAnswer((a) => ({ ...a, [f.key]: v }))}>
                  <Stack gap={4}>
                    {f.options.map((o) => (
                      <Radio key={o.value} value={o.value} label={o.label ?? o.value} description={o.description} />
                    ))}
                  </Stack>
                </Radio.Group>
              )
            ) : null}
            {f.custom || !f.options?.length ? (
              <TextInput
                size="sm"
                placeholder={f.options?.length ? t('chat.answer-custom') : t('chat.answer-placeholder')}
                value={custom[f.key] ?? ''}
                onChange={(e) => {
                  const value = e.currentTarget.value
                  setCustom((c) => ({ ...c, [f.key]: value }))
                }}
              />
            ) : null}
          </Stack>
        ))}
        <Group>
          <Button
            size="xs"
            loading={busy}
            disabled={!complete}
            onClick={async () => {
              setBusy(true)
              const body: Record<string, string | string[]> = {}
              for (const f of form.fields) body[f.key] = custom[f.key]?.trim() || answer[f.key]
              const ok = await attempt(() => post(`${OC}/session/${sessionId}/form/${form.id}/reply`, { answer: body }))
              setBusy(false)
              if (ok !== undefined) onDone()
            }}
          >
            {t('chat.answer')}
          </Button>
        </Group>
      </Stack>
    </Card>
  )
}
