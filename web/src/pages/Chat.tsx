// Chat page — Kite lead-agent chat, rebuilt to the approved demo layout:
// icon rail (panel tokens 232px/64px, brand row with collapse toggle) |
// history column (250px desktop, grouped by environment, right of the
// rail) | full-width chat | right rail (46px strip, opens to 326px,
// Kế hoạch / Báo cáo tabs). Mobile stacks: history on top (max 220px),
// chat below, right strip as a bottom row. No secretary bubble on this
// page. No seeded sample messages: the empty state is real (intro + new
// session).
//
// Điểm 6 (03/12/2026): the shell renders immediately with skeletons (no
// spinning indicators anywhere on this page); history rows appear as soon
// as the Kite registry answers, the OpenCode ensure runs in the background
// without blocking saved history, and non-urgent fetches (right-panel
// plans/reports, session-context chip, agent list) wait for idle time.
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
  IconAlertTriangle,
  IconArchive,
  IconArrowUp,
  IconBrandGithub,
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconCpu,
  IconDots,
  IconFileText,
  IconFolder,
  IconFolders,
  IconList,
  IconLock,
  IconPencil,
  IconPlayerStopFilled,
  IconPlus,
  IconTool,
  IconTrash,
  IconX,
} from '@tabler/icons-react'
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  ApiError,
  archiveChatSession,
  createChatSession,
  createEnvironment,
  del,
  deleteChatSession,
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
  deletePlan,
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
import { chatInfoSignal, chatNotReadyKind, isChatReady, notReadyTextKeys, type NotReadyKind } from './chatReady'
import { planFileName, planTitle } from './planName'
import { ConfirmButton, JsonView, Markdown } from '../components/common'
import { KiteMark, Sidebar, useNavCollapsed } from '../components/Sidebar'
import { go } from '../router'
import { translate, useLanguage, useT, type DictKey, type TFunction } from '../i18n'
import { chatComposerDraftKey, formDrafts } from '../formDraft'
import { ago, attempt, notifyError, short, useLoad } from '../util'
import { afterIdle } from '../idle'
import { createBusyGuard } from '../pollLogic'

// ---------------------------------------------------------------- OpenCode 2 shapes (the parts used here)
type ChatInfo = {
  chat_dir: string | null
  ready: boolean
  // Lý do chưa sẵn sàng từ máy chủ (V1-3): no_worker | gateway_pending |
  // gateway_down | chat_setup_failed | config_error. Thiếu trường này
  // (máy chủ cũ) thì !ready vẫn hiểu là cần tạo worker như trước.
  reason?: string | null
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

// Idle scheduling (afterIdle) lives in ../idle: non-urgent fetches wait for
// browser idle so they do not compete with the frame/history/messages on
// mount; the returned cancel runs on effect cleanup (UNIT U6).

// Skeleton placeholders (Điểm 6): pure-CSS shimmer bars shaped like the
// content they stand in for. The bars are decorative (aria-hidden); the
// container carries role="status" so assistive tech still hears that the
// page is loading. Shimmer stops under prefers-reduced-motion (Chat.css).
function HistorySkeleton() {
  const t = useT()
  return (
    <div className="chat-history-skeleton" role="status" aria-label={t('common.loading')}>
      <span className="chat-skel chat-skel-group" aria-hidden="true" />
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div key={i} className="chat-skel-row" aria-hidden="true">
          <span className="chat-skel chat-skel-row-title" style={{ width: `${72 - (i % 3) * 14}%` }} />
          <span className="chat-skel chat-skel-row-meta" />
        </div>
      ))}
    </div>
  )
}

function MessageSkeleton() {
  const t = useT()
  // Không dòng chữ "Đang tải…" hiện dưới skeleton (Điểm 6, Pha 2 Việc 4):
  // khung xương tự nói qua aria-label của container; chữ hiện chỉ thêm
  // khi mang thông tin quá trình thật (mẫu label của Loading chung).
  return (
    <div className="chat-msg-skeleton" role="status" aria-label={t('common.loading')}>
      <div className="chat-skel-bubble" aria-hidden="true">
        <span className="chat-skel" style={{ width: '92%' }} />
        <span className="chat-skel" style={{ width: '68%' }} />
        <span className="chat-skel" style={{ width: '41%' }} />
      </div>
      <div className="chat-skel-bubble user" aria-hidden="true">
        <span className="chat-skel" style={{ width: '86%' }} />
        <span className="chat-skel" style={{ width: '52%' }} />
      </div>
      <div className="chat-skel-bubble" aria-hidden="true">
        <span className="chat-skel" style={{ width: '78%' }} />
        <span className="chat-skel" style={{ width: '57%' }} />
      </div>
    </div>
  )
}

// Logo Kite dùng chung với panel (components/Sidebar.tsx KiteMark); trạng
// thái chưa sẵn sàng hiện nó lớn hơn (72px qua CSS .chat-notready).

// Số token theo ngôn ngữ giao diện (VI: 12.030 · EN: 12,030) — không ghim
// vi-VN nữa (Pha 2, Việc 1).
function fmtCount(value: number, language: string): string {
  return value.toLocaleString(language === 'en' ? 'en-US' : 'vi-VN')
}

// Ngày báo cáo thư ký (YYYY-MM-DD) hiển thị theo ngôn ngữ, không qua Date
// để tránh lệch múi giờ: VI dd/mm/yyyy, EN mm/dd/yyyy.
function fmtReportDate(iso: string, language: string): string {
  const [y, m, d] = iso.split('-')
  if (!y || !m || !d) return iso
  return language === 'en' ? `${m}/${d}/${y}` : `${d}/${m}/${y}`
}

// ---------------------------------------------------------------- the page
export default function Chat({ parts }: { parts: string[] }) {
  const t = useT()
  // Route param is a Kite session id; legacy OpenCode ids still work because
  // the conversation falls back to using the id as the OpenCode id directly.
  const sessionId = parts[0] ?? null
  const wide = useMediaQuery('(min-width: 62em)')
  const { data: info, error: infoError, reload: reloadInfo } = useLoad(() => get<ChatInfo>('/api/chat/info', chatInfoSignal()), [], 30000)
  // Lỗi sổ phiên/môi trường hiện thành trạng thái lỗi + nút thử lại
  // (Pha 3 Việc 4): catch thành [] từng biến lỗi máy chủ thành "Chưa
  // có phiên nào" / picker trống giả.
  const { data: kiteSessions, error: kiteError, reload: reloadKite } = useLoad(() => listChatSessions(), [])
  const { data: envs, error: envsError, reload: reloadEnvs } = useLoad(() => listEnvironments(), [])
  const [sessions, setSessions] = useState<Session[] | null>(null)
  const [sessionsFailed, setSessionsFailed] = useState(false)

  // Panel xổ/thu: hook dùng chung với shell cấp App (cùng khóa
  // kite-nav-collapsed, mặc định thu 64px) để trạng thái panel không đổi
  // khi chuyển trang.
  const [navCollapsed, toggleNavCollapsed] = useNavCollapsed()
  const [rightOpen, setRightOpen] = useState(() => loadBoolean(LAYOUT_KEYS.rightOpen, false))
  const [rightTab, setRightTab] = useState<'plans' | 'reports'>(() => {
    try {
      return localStorage.getItem(LAYOUT_KEYS.rightTab) === 'reports' ? 'reports' : 'plans'
    } catch {
      return 'plans'
    }
  })
  // Demo history column is ~250px (catalog §3); a stored drag width still wins.
  const historySize = useResizable(LAYOUT_KEYS.historyWidth, 250, 200, 400)
  const rightSize = useResizable(LAYOUT_KEYS.rightWidth, 326, 260, 500, -1)
  const [mobileRight, setMobileRight] = useState(false)
  // Overlay frame phải mobile: Esc đóng + trả focus về nút strip của tab
  // đang xem (Pha 3 Việc 1 mảng B — trước đây Esc không đóng, focus rơi
  // về body, người dùng bàn phím chỉ thoát được bằng chuột).
  useEffect(() => {
    if (!mobileRight) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      setMobileRight(false)
      requestAnimationFrame(() => {
        const btns = document.querySelectorAll<HTMLElement>('.chat-strip-btn')
        btns[rightTab === 'reports' ? 1 : 0]?.focus()
      })
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [mobileRight, rightTab])
  // Environment picked before any session exists; new sessions start in it.
  const [pendingEnv, setPendingEnv] = useState('default')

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
  // Hai tab cùng lúc: khung phải mở/đóng hay đổi tab ở tab kia thì tab
  // này theo ngay qua sự kiện storage, không lệch trạng thái (V1-9b).
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === LAYOUT_KEYS.rightOpen) setRightOpen(e.newValue === 'true')
      if (e.key === LAYOUT_KEYS.rightTab) setRightTab(e.newValue === 'reports' ? 'reports' : 'plans')
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])

  const kiteById = useMemo(() => new Map((kiteSessions ?? []).map((s) => [s.kite_session_id, s])), [kiteSessions])
  const envById = useMemo(() => new Map((envs ?? []).map((e) => [e.id, e])), [envs])
  const currentKite = sessionId ? kiteById.get(sessionId) : undefined
  const opencodeId = currentKite?.opencode_session_id ?? sessionId

  // Right-panel data (Kế hoạch/Báo cáo) is not needed for the frame, the
  // history or the messages: fetch it at idle time so mount bandwidth goes
  // to /api/chat/info + the session registry first (Điểm 6). Badges on the
  // strip fill in when the data lands; opening the panel before that shows
  // the same empty states as a slow load did before.
  const [sideReady, setSideReady] = useState(false)
  useEffect(() => afterIdle(() => setSideReady(true)), [])
  const schedulesLoad = useLoad(
    () => (sideReady ? listSchedules().catch(() => [] as ScheduleRow[]) : Promise.resolve([] as ScheduleRow[])),
    [sideReady],
    60000,
  )
  const plansLoad = useLoad(
    () => (sideReady ? listPlans().catch(() => [] as PlanFile[]) : Promise.resolve([] as PlanFile[])),
    [sideReady],
    60000,
  )
  const reportsLoad = useLoad(
    () => (sideReady ? listSecretaryReports().catch(() => [] as SecretaryReport[]) : Promise.resolve([] as SecretaryReport[])),
    [sideReady],
    60000,
  )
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

  // F2: this callback MUST stay referentially stable, or the effect below
  // re-runs on every render (fetch -> setSessions -> render -> ...), and
  // reloadAll/onSessionsChanged change with it, which tears down and
  // recreates the Conversation's EventSource on every render (~4-13
  // reconnects/second, UAT 01/12). useT() returns a fresh function on every
  // render, so it must NOT be a dependency: the module-level translate()
  // returns the same string and is stable.
  const loadSessions = useCallback(async () => {
    if (!info?.chat_dir) return
    try {
      const res = await get<{ data: Session[] }>(`${OC}/session${qs({ directory: info.chat_dir, limit: 60 })}`)
      setSessionsFailed(false)
      setSessions(res.data.filter((s) => !s.parentID && !s.time.archived).sort((a, b) => b.time.updated - a.time.updated))
    } catch (e) {
      // Lỗi ở lại trong cột lịch sử kèm nút thử lại (Pha 3 Việc 4) thay
      // toast thoáng qua + danh sách trống giả.
      setSessionsFailed(true)
      setSessions([])
    }
  }, [info?.chat_dir])

  const reloadAll = useCallback(() => {
    loadSessions()
    reloadKite()
  }, [loadSessions, reloadKite])

  useEffect(() => {
    if (info?.opencode?.reachable && info.ready) loadSessions()
  }, [info?.opencode?.reachable, info?.ready, loadSessions])

  async function newSession(envId: string = pendingEnv) {
    // Chưa biết chắc chat sẵn sàng thì không gọi tạo phiên (nút đã khóa;
    // đây là chốt thứ hai cho mọi đường gọi khác): info chưa về (đang
    // tải) hoặc info nói chưa sẵn sàng đều dừng — trước đây cửa sổ tải
    // info vẫn lọt qua chốt này và POST tạo phiên bị máy chủ từ chối
    // thành toast lỗi (V1-9b). Một vòng poll info lỗi trong khi info cũ
    // còn sẵn sàng thì vẫn thử tạo: máy chủ là cổng cuối (409 đúng lý do
    // nếu trạng thái đã đổi), không khóa nút theo lỗi tải thoáng qua.
    if (!isChatReady(info)) return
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

  // Trang Chat tự làm <main> (không có AppShell — quyết định D3). Điểm 6:
  // khung trang (rail + lịch sử + dải phải) hiện NGAY với skeleton, không
  // chờ /api/chat/info — chỉ cột giữa đổi theo trạng thái info (skeleton /
  // lỗi / chưa sẵn sàng / hội thoại thật). Lịch sử lấy hàng từ sổ Kite
  // ngay khi sổ về, không chờ danh sách OpenCode.
  // Chat chưa sẵn sàng không phá khung demo: cột giữa hiện trạng thái
  // trống (logo + thông báo gọn + composer khóa), lịch sử + panel giữ
  // nguyên. /api/chat/info tự kiểm tra lại mỗi 30s (useLoad ở trên) nên
  // khi worker sẵn sàng, khung tự chuyển sang luồng chat thật.
  // Ghép ready + reachable như máy chủ quy định, và dùng `reason` để hiện
  // đúng hướng dẫn: chưa có worker thì hướng tạo worker; gateway đang nạp
  // worker mới thì chờ (trang tự kiểm tra lại); lỗi khởi tạo/gateway thì
  // thử lại. !ready mà không có reason (máy chủ cũ) giữ hướng tạo worker.
  const notReadyKind: NotReadyKind | null = chatNotReadyKind(info, !!infoError)
  const historyLoading =
    (kiteSessions === undefined && !kiteError) || (sessions === null && !sessionsFailed && !notReadyKind)
  // Chat chưa sẵn sàng (chưa có worker/OpenCode chưa lên) thì danh
  // sách phiên OpenCode hỏng là hệ quả đã được khung giữa giải thích —
  // lịch sử hiện sổ Kite/trạng thái trống thay vì kẹt lỗi không thử
  // lại được. Chat sẵn sàng mà danh sách hỏng mới là lỗi lịch sử.
  const historyError = kiteError || (sessionsFailed && !notReadyKind) ? t('chat.sessions-load-error') : null
  const newSessionReason = notReadyKind ? t(notReadyTextKeys(notReadyKind).newSession) : undefined

  const versionNote =
    info?.opencode?.version && info.opencode.version.split('.')[0] !== info.tested_version.split('.')[0]
      ? t('chat.version-mismatch', { version: info.opencode.version, tested: info.tested_version })
      : null

  const history = (
    <SessionList
      sessions={sessions}
      kiteSessions={kiteSessions ?? []}
      pending={historyLoading}
      error={historyError}
      onRetry={() => {
        reloadInfo()
        reloadAll()
      }}
      envById={envById}
      current={sessionId}
      // Đang tải /api/chat/info cũng khóa: chưa biết chat có sẵn sàng
      // không thì nút Phiên mới không được bấm (lý do chỉ hiện khi đã
      // biết trạng thái chưa sẵn sàng; lúc tải lịch sử đang skeleton).
      newDisabled={!!notReadyKind || !info}
      newDisabledReason={newSessionReason}
      onNew={() => newSession()}
      onChanged={reloadAll}
    />
  )

  // The conversation mounts immediately, in parallel with /api/chat/info:
  // saved messages load as soon as the registry row is known instead of
  // waiting for info first (Điểm 6). Only the ensure waits for info to
  // confirm OpenCode is ready (infoReady), and a not-ready verdict from
  // info replaces the conversation with the alert below.
  const infoReady = isChatReady(info)
  // Deep-link tới một id không có trong sổ Kite (phiên đã xóa / link cũ)
  // lúc chat chưa sẵn sàng: đầu khung phải nói đúng "không tìm thấy"
  // thay vì "Phiên chat mới". Id legacy "ses…" vẫn tra tiêu đề trong danh
  // sách OpenCode; sổ chưa về thì chưa kết luận (tránh nháy sai).
  const notReadyTitle =
    sessionId && kiteSessions !== undefined && !currentKite && !sessionId.startsWith('ses')
      ? t('chat.unknown-session')
      : (currentKite?.title ?? (sessionId?.startsWith('ses') ? sessions?.find((s) => s.id === sessionId)?.title : undefined))
  const centre = notReadyKind ? (
    <NotReadyChat
      kind={notReadyKind}
      title={notReadyTitle}
      envs={envs ?? []}
      envsError={envsError}
      onRetryEnvs={reloadEnvs}
      pendingEnv={pendingEnv}
      onPickEnv={setPendingEnv}
      onEnvsChanged={reloadEnvs}
      onRetry={reloadInfo}
    />
  ) : !info && !opencodeId ? (
    // Đang tải /api/chat/info: cột giữa là skeleton, không phải khung
    // sẵn sàng bấm được (trước đây EmptyChat hiện ngay trong cửa sổ tải
    // nên Phiên mới bấm được rồi ăn toast 409, V1-9b). Deep-link có
    // opencodeId vẫn mount Conversation song song như cũ.
    <ChatInfoSkeleton envs={envs ?? []} envsError={envsError} onRetryEnvs={reloadEnvs} pendingEnv={pendingEnv} onPickEnv={setPendingEnv} onEnvsChanged={reloadEnvs} />
  ) : opencodeId ? (
    <Conversation
      // Keyed by the route param, not by the mapped OpenCode id: when the
      // mapping lands (F1 ensure), the id changes but the conversation
      // must NOT remount (that would tear down the EventSource again).
      key={sessionId}
      sessionId={opencodeId}
      kiteSession={currentKite ?? null}
      envs={envs ?? []}
      envsError={envsError}
      onRetryEnvs={reloadEnvs}
      chatDir={info?.chat_dir ?? ''}
      infoReady={infoReady}
      onSessionsChanged={reloadAll}
      onKiteChanged={reloadKite}
      onEnvsChanged={reloadEnvs}
    />
  ) : (
    <EmptyChat
      envs={envs ?? []}
      envsError={envsError}
      onRetryEnvs={reloadEnvs}
      pendingEnv={pendingEnv}
      onPickEnv={setPendingEnv}
      onNew={() => newSession()}
      onEnvsChanged={reloadEnvs}
    />
  )

  return (
    <Box component="main" className={`chat-page${navCollapsed ? ' kite-shell-collapsed' : ''}`}>
      {/* Panel dùng chung hiện ở mọi bề rộng như các trang khác: desktop là
          cột trái, mobile thành hàng trên (CSS .chat-page .kite-sidebar) —
          trước đây mobile Chat không có panel nên không điều hướng đi đâu
          được. Class chat-rail giữ cho test e2e đo bề rộng panel. */}
      <Sidebar collapsed={navCollapsed} onToggle={toggleNavCollapsed} activePath="chat" extraClassName="chat-rail" />
      {/* Lịch sử luôn hiện: desktop là cột trái, mobile xếp lên trên khung
          chat (CSS .chat-history, max-height 220px) — không còn overlay. */}
      <Box className="chat-history" style={{ width: wide ? historySize.width : undefined }}>
        {history}
      </Box>
      {wide ? <Box className={`chat-resizer${historySize.dragging ? ' dragging' : ''}`} onPointerDown={historySize.onPointerDown} /> : null}
      <Box className="chat-centre">
        {versionNote ? (
          <Alert color="yellow" py={6} radius={0}>
            {versionNote}
          </Alert>
        ) : null}
        {centre}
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
      ) : (
        /* Mobile: dải phải thành hàng ngang ở đáy (CSS .chat-right-strip). */
        <RightStrip planCount={plans.length} reportCount={reports.length} onOpen={(tab) => { setRightTab(tab); setMobileRight(true) }} />
      )}
    </Box>
  )
}

// ---------------------------------------------------------------- not-ready state
// Chat chưa sẵn sàng (chưa có worker / máy chủ chat chưa nối được / chưa
// tải được trạng thái): khung demo vẫn đầy đủ — đầu trang, logo Kite ở
// giữa, thông báo gọn hướng bước tiếp theo, composer ở đáy nhưng khóa
// kèm lý do. Không đường dẫn file, không lệnh CLI. Trạng thái tự chuyển
// thành sẵn sàng qua vòng kiểm tra 30s của /api/chat/info; nút "Kiểm tra
// lại" kiểm ngay.
// NotReadyKind + logic ghép ready/reason/reachable nằm ở ./chatReady
// (module thuần, test bằng node ở web/tests/chat-ready.test.ts).

// Đang tải /api/chat/info: khung demo đầy đủ với skeleton ở cột giữa và
// composer khóa (chưa biết chat có sẵn sàng không nên không có nút nào
// bấm được); info về thì cột giữa chuyển sang khung thật tương ứng.
function ChatInfoSkeleton({
  envs,
  envsError,
  onRetryEnvs,
  pendingEnv,
  onPickEnv,
  onEnvsChanged,
}: {
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
  pendingEnv: string
  onPickEnv: (id: string) => void
  onEnvsChanged: () => void
}) {
  const t = useT()
  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
            <h1>{t('chat.new-session-title')}</h1>
          </Group>
        </Group>
      </Box>
      <Box className="chat-loading-centre">
        <MessageSkeleton />
      </Box>
      <Composer
        busy={false}
        disabled
        envId={pendingEnv}
        pickedEnv={pendingEnv}
        envs={envs}
        envsError={envsError}
        onRetryEnvs={onRetryEnvs}
        kiteSession={null}
        leadAgents={[]}
        leadWorkerId={null}
        leadFallback={false}
        sessionId="new"
        onMoveEnv={onPickEnv}
        onLeadWorker={() => {}}
        onEnvsChanged={onEnvsChanged}
        onSend={async () => false}
        onStop={() => {}}
      />
    </Box>
  )
}

function NotReadyChat({
  kind,
  title,
  envs,
  envsError,
  onRetryEnvs,
  pendingEnv,
  onPickEnv,
  onEnvsChanged,
  onRetry,
}: {
  kind: NotReadyKind
  // Deep-link vào một phiên có thật trong lúc chat chưa sẵn sàng: đầu
  // trang vẫn ghi tên phiên đó thay vì "Phiên mới".
  title?: string | null
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
  pendingEnv: string
  onPickEnv: (id: string) => void
  onEnvsChanged: () => void
  onRetry: () => void
}) {
  const t = useT()
  const textKeys = notReadyTextKeys(kind)
  const lockedReason = t(textKeys.locked)
  // Chi tiết lỗi thô (setup_error, lỗi tải info) không hiện ra đây: nó có
  // thể chứa đường dẫn/lỗi kỹ thuật — chỉ hiện câu hướng dẫn gọn theo kind.
  const bodyText = t(textKeys.body)
  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
            <h1>{title || t('chat.new-session-title')}</h1>
          </Group>
        </Group>
      </Box>
      <Stack align="center" className="chat-notready" p="xl">
        <KiteMark size={72} />
        <Text fw={700} size="lg" ta="center">
          {kind === 'load-error' ? t('common.load-error') : t('chat.not-ready')}
        </Text>
        <Text c="dimmed" ta="center" className="chat-notready-text">
          {bodyText}
        </Text>
        <Group justify="center">
          {kind === 'need-worker' ? (
            <Button leftSection={<IconCpu size={16} />} onClick={() => go('/workers')}>
              {t('chat.not-ready-create-worker')}
            </Button>
          ) : null}
          <Button variant={kind === 'need-worker' ? 'default' : 'filled'} onClick={onRetry}>
            {t('chat.check-again')}
          </Button>
        </Group>
        <Text size="xs" c="dimmed" ta="center">
          {t('chat.not-ready-auto-recheck')}
        </Text>
      </Stack>
      <Composer
        busy={false}
        disabled
        disabledReason={lockedReason}
        envId={pendingEnv}
        pickedEnv={pendingEnv}
        envs={envs}
        envsError={envsError}
        onRetryEnvs={onRetryEnvs}
        kiteSession={null}
        leadAgents={[]}
        leadWorkerId={null}
        leadFallback={false}
        sessionId="new"
        onMoveEnv={onPickEnv}
        onLeadWorker={() => {}}
        onEnvsChanged={onEnvsChanged}
        onSend={async () => false}
        onStop={() => {}}
      />
    </Box>
  )
}

// Panel trái: component Sidebar dùng chung (components/Sidebar.tsx, V1-2)
// — Chat không còn rail riêng nên panel giống hệt mọi trang theo cấu trúc.

// ---------------------------------------------------------------- history column
type SessionRow = {
  key: string
  kiteId: string | null
  ocId: string | null
  title: string
  updated: number | null
  created: number | null
  envId: string | null
}

function SessionList({
  sessions,
  kiteSessions,
  pending,
  error,
  onRetry,
  envById,
  current,
  newDisabled,
  newDisabledReason,
  onNew,
  onChanged,
}: {
  sessions: Session[] | null
  kiteSessions: KiteChatSession[]
  pending: boolean
  error: string | null
  onRetry: () => void
  envById: Map<string, EnvironmentRow>
  current: string | null
  newDisabled?: boolean
  newDisabledReason?: string
  onNew: () => void
  onChanged: () => void
}) {
  const t = useT()
  // Union of the Kite registry (source of truth for environment + status)
  // and the OpenCode list (legacy sessions not in the registry yet).
  const rows: SessionRow[] = useMemo(() => {
    const byOc = new Map<string, SessionRow>()
    const list: SessionRow[] = (kiteSessions ?? [])
      // Phiên đã lưu trữ (status "archived", hàng vẫn còn trong DB) không
      // hiện trong lịch sử. Xóa phiên Kite là xóa cứng (3d): hàng mất hẳn
      // khỏi API nên không cần lọc trạng thái "deleted" nữa.
      .filter((k) => k.status !== 'archived')
      .map((k) => {
        const row: SessionRow = {
          key: k.kite_session_id,
          kiteId: k.kite_session_id,
          ocId: k.opencode_session_id ?? null,
          title: k.title || t('chat.untitled'),
          updated: k.updated_at ? new Date(k.updated_at).getTime() : null,
          created: k.created_at ? new Date(k.created_at).getTime() : null,
          envId: k.environment_id ?? 'default',
        }
        if (row.ocId) byOc.set(row.ocId, row)
        return row
      })
    for (const s of sessions ?? []) {
      if (s.parentID || s.time.archived || byOc.has(s.id)) continue
      list.push({ key: s.id, kiteId: null, ocId: s.id, title: s.title || t('chat.untitled'), updated: s.time.updated, created: s.time.created, envId: null })
    }
    // Mới nhất lên đầu. updated_at của Kite là giây nên hai phiên trong
    // cùng một giây sẽ hòa: hòa thì phiên tạo sau đứng trước (created giảm
    // dần); hòa cả created thì sort ổn định giữ thứ tự API — BE đã xếp
    // updated/created giảm dần rồi rowid giảm dần (phiên chèn sau trước).
    return list.sort((a, b) => ((b.updated ?? 0) - (a.updated ?? 0)) || ((b.created ?? 0) - (a.created ?? 0)))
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
      key === 'default' ? t('chat.environment-default') : key === '' ? t('chat.env-none') : (envById.get(key) ? envDisplayName(envById.get(key)!) : key)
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
        <button
          type="button"
          className="chat-new-session"
          onClick={onNew}
          disabled={newDisabled}
          title={newDisabled ? newDisabledReason : undefined}
        >
          <span aria-hidden="true">+ </span>
          {t('chat.new-session')}
        </button>
        {newDisabled && newDisabledReason ? (
          <Text size="xs" c="dimmed" mt={6} px={2}>
            {newDisabledReason}
          </Text>
        ) : null}
      </Box>
      <ScrollArea className="chat-history-list" px={0}>
        {pending && rows.length === 0 ? (
          <HistorySkeleton />
        ) : error && rows.length === 0 ? (
          <Stack gap="xs" p="xs">
            <Text c="red" size="sm">
              {error}
            </Text>
            <Button size="xs" variant="default" onClick={onRetry}>
              {t('common.retry')}
            </Button>
          </Stack>
        ) : rows.length === 0 ? (
          <Text c="dimmed" size="sm" p="xs">
            {t('chat.no-sessions')}
          </Text>
        ) : (
          <Stack gap={0} pb="md">
            {groups.map((g) => (
              <Box key={g.key}>
                <div className="chat-history-group">
                  <span>{g.label}</span>
                  <IconChevronDown size={13} />
                </div>
                {g.items.map((s) => (
                  <Box
                    key={s.key}
                    className={`chat-history-row${s.key === current ? ' active' : ''}`}
                    onClick={() => go(`/chat/${s.key}`)}
                  >
                    {/* Phần mở phiên là nút bấm thật (cùng mẫu tiêu đề kế
                        hoạch C15): Tab tới được, Enter/Space mở phiên; bấm
                        chuột vào phần đệm của hàng vẫn mở qua onClick của
                        hàng như cũ. */}
                    <button
                      type="button"
                      className="chat-history-open"
                      aria-current={s.key === current ? 'page' : undefined}
                      onClick={(e) => {
                        e.stopPropagation()
                        go(`/chat/${s.key}`)
                      }}
                    >
                      <Text component="span" size="sm" truncate fw={s.key === current ? 600 : 400} style={{ display: 'block' }}>
                        {s.title}
                      </Text>
                      {s.updated ? (
                        <Text component="span" size="xs" c="dimmed" style={{ display: 'block' }}>
                          {ago(s.updated)}
                        </Text>
                      ) : null}
                    </button>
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
        {row.kiteId ? (
          <Menu.Item
            leftSection={<IconTrash size={14} />}
            color="red"
            onClick={async () => {
              if (!confirm(t('chat.delete-session-confirm-kite'))) return
              const res = await attempt(() => deleteChatSession(row.kiteId!), t('chat.deleted'))
              if (res !== undefined) {
                onChanged()
                go('/chat')
              }
            }}
          >
            {t('chat.delete-kite')}
          </Menu.Item>
        ) : null}
        {row.ocId ? (
          <Menu.Item
            leftSection={<IconTrash size={14} />}
            color="red"
            onClick={async () => {
              if (!confirm(t('chat.delete-session-confirm-oc'))) return
              // s3b-fix: a 404 means OpenCode already lost the session — the
              // back end drops the dangling mapping either way, so treat it
              // as deleted instead of showing a confusing error. Any other
              // failure keeps the mapping and surfaces through attempt().
              await attempt(async () => {
                try {
                  await del(`${OC}/session/${row.ocId}`)
                } catch (e) {
                  if (!(e instanceof ApiError && e.status === 404)) throw e
                }
              })
              onChanged()
              go('/chat')
            }}
          >
            {t('chat.delete-oc')}
          </Menu.Item>
        ) : null}
      </Menu.Dropdown>
    </Menu>
  )
}

// ---------------------------------------------------------------- empty state (real: no seeded messages)
function EmptyChat({
  envs,
  envsError,
  onRetryEnvs,
  pendingEnv,
  onPickEnv,
  onNew,
  onEnvsChanged,
}: {
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
  pendingEnv: string
  onPickEnv: (id: string) => void
  onNew: () => void
  onEnvsChanged: () => void
}) {
  const t = useT()
  const [pickerOpen, setPickerOpen] = useState(false)
  const picked = envs.find((e) => e.id === pendingEnv)
  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0 }}>
            <h1>{t('chat.new-session-title')}</h1>
          </Group>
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
          envsError={envsError}
          onRetryEnvs={onRetryEnvs}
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
  envsError,
  onRetryEnvs,
  chatDir,
  infoReady,
  onSessionsChanged,
  onKiteChanged,
  onEnvsChanged,
}: {
  sessionId: string
  kiteSession: KiteChatSession | null
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
  chatDir: string
  infoReady: boolean
  onSessionsChanged: () => void
  onKiteChanged: () => void
  onEnvsChanged: () => void
}) {
  const t = useT()
  const { language } = useLanguage()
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
  // Cờ lỗi tải hội thoại (banner dịch lúc vẽ theo ngôn ngữ hiện tại;
  // lỗi thô không hiện ra UI — xem loadMessages/loadSession).
  const [error, setError] = useState(false)
  const [agents, setAgents] = useState<{ id: string; name: string; description?: string }[]>([])
  const [contextOpen, setContextOpen] = useState(false)
  // Tổng token ngữ cảnh cho chip header (gap 3.6, demo "Ngữ cảnh session ·
  // 12.030 token"): cùng endpoint với ContextPanel; 404 thì ước tính từ
  // ngữ cảnh môi trường như panel; lỗi khác thì chip chỉ hiện chữ.
  const [ctxTotal, setCtxTotal] = useState<number | null>(null)
  useEffect(() => {
    // Chip number only — fetch at idle time so it never competes with the
    // message history on mount (Điểm 6). The chip shows its label first.
    let cancelled = false
    const ctxId = kiteSession?.kite_session_id ?? sessionId
    const cancelIdle = afterIdle(() => {
      void (async () => {
      try {
        const ctx = await getSessionContext(ctxId)
        if (!cancelled) setCtxTotal(ctx.total_tokens)
      } catch (e) {
        if (cancelled) return
        if (e instanceof ApiError && e.status === 404) {
          try {
            const envCtx = await getEnvContext(envId)
            if (cancelled) return
            const chars =
              (envCtx.preview?.length ?? 0) + (envCtx.agents_md?.content?.length ?? 0) + (envCtx.description?.length ?? 0)
            setCtxTotal(estimateTokens(chars))
          } catch {
            if (!cancelled) setCtxTotal(null)
          }
        } else if (!cancelled) setCtxTotal(null)
      }
      })()
    })
    return () => {
      cancelled = true
      cancelIdle()
    }
  }, [kiteSession?.kite_session_id, sessionId, envId])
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

  // F1 — the id OpenCode may be called with. A Kite session has no OpenCode
  // session until one is created in its folder: the Kite uuid is NOT a valid
  // OpenCode sessionID (OpenCode 2.4.3 answers 400 'Expected a string
  // starting with "ses"'), so no OpenCode call is ever made with it.
  // Điểm 6: when the parent's registry row for this route id is already
  // here (the normal case — opening a session from the history), use it
  // directly: a mapped row lets the message history load at once, an
  // unmapped row lets the ensure start at once, both without a second
  // /api/chat/sessions round-trip. Only when the parent has no row yet
  // (right after "+ Phiên mới", whose reloadAll is fire-and-forget) fetch
  // the registry fresh here and let that answer decide — deciding from a
  // missing row would call OpenCode with the raw Kite uuid. While the row
  // is unknown, loaders below are no-ops (no red banner, skeleton shows).
  // Once the row is known, ensure one real OpenCode session and use its
  // id for every OpenCode call below; the proxy records the id on the
  // Kite row, so the next visit finds it and skips this step. Legacy
  // sessions (no Kite row, id already starting with "ses") use the id
  // as-is. The route id is stable across the mapping landing (the
  // sessionId prop flips to the mapped id then); kiteSession's id is the
  // same route id once the parent's row arrives.
  const routeId = kiteSession?.kite_session_id ?? sessionId
  const propRow = kiteSession && kiteSession.kite_session_id === routeId ? kiteSession : null
  const [fetchedRow, setFetchedRow] = useState<KiteChatSession | null | undefined>(undefined)
  useEffect(() => {
    if (propRow) return
    if (routeId.startsWith('ses')) {
      setFetchedRow(null)
      return
    }
    let cancelled = false
    setFetchedRow(undefined)
    listChatSessions()
      .then((rows) => {
        if (cancelled) return
        const row = rows.find((r) => r.kite_session_id === routeId) ?? null
        setFetchedRow(row)
        // Definitively no Kite row for a non-"ses" id: not a session at
        // all (a stale list can no longer explain it) — show the error
        // instead of a stuck skeleton, and never call OpenCode with it.
        if (!row) setMessages([])
      })
      .catch(() => {
        if (!cancelled) setFetchedRow(null)
      })
    return () => {
      cancelled = true
    }
  }, [routeId, propRow])
  const kiteRow = propRow ?? fetchedRow
  const unknownSession = kiteRow === null && !routeId.startsWith('ses')
  const [ensuredId, setEnsuredId] = useState<string | null>(null)
  const [ensureError, setEnsureError] = useState(false)
  const ensuringRef = useRef(false)
  const ensurePromiseRef = useRef<Promise<string | null> | null>(null)
  // A loader response that started before a local write (optimistic send,
  // agent change) must not overwrite the newer local state: the write is
  // the truth until the next server event resyncs.
  const localWriteRef = useRef(0)
  const mappedId = kiteRow?.opencode_session_id ?? kiteSession?.opencode_session_id ?? null
  const ocId =
    mappedId ?? ensuredId ?? (kiteRow ? null : routeId.startsWith('ses') ? routeId : null)
  useEffect(() => {
    // The ensure creates a real OpenCode session, so it waits until info
    // confirms OpenCode is ready; saved-message loads above do not wait.
    if (!infoReady || kiteRow === undefined || !kiteRow || mappedId || ensuredId || ensuringRef.current) return
    ensuringRef.current = true
    let cancelled = false
    // Kept in a ref so an outgoing call (send, agent change) issued while
    // the session is still being created can wait for this id instead of
    // being silently dropped — the composer is already visible during the
    // ensure, so a fast send right after "+ Phiên mới" hits exactly here.
    ensurePromiseRef.current = (async (): Promise<string | null> => {
      try {
        const res = await post<{ data: Session }>(`${OC}/session`, { kite_session_id: kiteRow.kite_session_id })
        if (!cancelled) {
          setEnsuredId(res.data.id)
          onKiteChanged()
        }
        return res.data.id
      } catch (e) {
        ensuringRef.current = false
        if (!cancelled) {
          // Banner hiện câu hướng dẫn theo ngôn ngữ giao diện (dịch lúc
          // vẽ); lỗi thô (có thể tiếng Việt/đường dẫn) chỉ vào console.
          console.error('chat session ensure failed', e)
          setEnsureError(true)
          setMessages([])
        }
        return null
      }
    })()
    return () => {
      cancelled = true
    }
  }, [infoReady, kiteRow, mappedId, ensuredId, onKiteChanged])

  // The OpenCode id for an outgoing call: the mapped/ensured id when known,
  // else the id the in-flight ensure is creating (awaited by the caller).
  // The conversation now mounts before /api/chat/info lands, so a fast
  // send can arrive before the ensure has even started: wait briefly for
  // the mapping or the ensure instead of silently refusing the send.
  const ocIdRef = useRef<string | null>(null)
  ocIdRef.current = ocId
  const getOcId = useCallback(async (): Promise<string | null> => {
    const deadline = Date.now() + 15000
    while (Date.now() < deadline) {
      if (ocIdRef.current) return ocIdRef.current
      if (ensurePromiseRef.current) return ensurePromiseRef.current
      await new Promise((r) => setTimeout(r, 100))
    }
    return ocIdRef.current
  }, [])

  // Load errors stay hidden until info confirms OpenCode is ready: before
  // that, a not-ready verdict replaces this whole column with the setup
  // alert, so a red banner here would only flash and mislead.
  const bannerError =
    infoReady && error
      ? t('chat.conversation-load-error')
      : ensureError
        ? t('chat.session-start-error')
        : unknownSession
          ? t('chat.unknown-session')
          : null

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
          notifyError(e, t('chat.lead-load-error'))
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
    if (!ocId) return // F1: no OpenCode id yet (ensuring) — never call with the Kite uuid
    const v = localWriteRef.current
    try {
      const res = await get<{ data: Message[] }>(`${OC}/session/${ocId}/message${qs({ limit: 200 })}`)
      if (v !== localWriteRef.current) return // a send landed meanwhile — keep the optimistic bubble
      setMessages([...res.data].reverse())
      setLive(null)
      setError(false)
    } catch (e) {
      if (v !== localWriteRef.current) return
      console.error('chat messages load failed', e)
      setError(true)
    }
  }, [ocId])

  const loadPending = useCallback(async () => {
    if (!ocId) return
    try {
      const [p, f] = await Promise.all([
        get<{ data: Permission[] }>(`${OC}/session/${ocId}/permission`),
        get<{ data: Form[] }>(`${OC}/session/${ocId}/form`),
      ])
      setPermissions(p.data)
      setForms(f.data)
    } catch {
      /* the history still shows; the stream brings new requests */
    }
  }, [ocId])

  const loadSession = useCallback(async () => {
    if (!ocId) return
    const v = localWriteRef.current
    try {
      const res = await get<{ data: Session }>(`${OC}/session/${ocId}`)
      if (v !== localWriteRef.current) return // an agent change landed meanwhile
      setSession(res.data)
      // time có thể thiếu ở server OpenCode cũ/lạ: đọc phòng thủ, không để
      // TypeError rơi vào banner lỗi đỏ (probe stub trả data [] từng lộ ra).
      const t = res.data.time
      setBusy(!!t?.busy && (!t.idle || t.busy > t.idle))
    } catch (e) {
      if (v !== localWriteRef.current) return
      console.error('chat session load failed', e)
      setError(true)
    }
  }, [ocId])

  // Session + saved messages + pending cards load in parallel the moment
  // the OpenCode id is known — the ensure above never blocks them for a
  // mapped session (Điểm 6).
  useEffect(() => {
    loadSession()
    loadMessages()
    loadPending()
  }, [loadSession, loadMessages, loadPending])

  // The agent picker only appears when OpenCode reports more than one
  // agent; fetch that list at idle time, off the critical path. chatDir
  // is empty until /api/chat/info lands — the effect reruns then.
  useEffect(() => {
    if (!chatDir) return
    let cancelled = false
    const cancelIdle = afterIdle(() => {
      get<{ data: { id: string; name: string; description?: string; mode: string; hidden: boolean }[] }>(
        `${OC}/agent?${encodeURIComponent('location[directory]')}=${encodeURIComponent(chatDir)}`,
      )
        .then((res) => {
          if (!cancelled) setAgents(res.data.filter((a) => a.mode !== 'subagent' && !a.hidden))
        })
        .catch(() => {
          if (!cancelled) setAgents([])
        })
    })
    return () => {
      cancelled = true
      cancelIdle()
    }
  }, [chatDir])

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
        if (sid === ocId && event.type === 'session.renamed') setSession((s) => (s ? { ...s, title: d.title } : s))
      }
      if (sid !== ocId) return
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
  }, [ocId, loadMessages, loadPending, loadSession, onSessionsChanged])

  // Follow the end of the conversation unless the owner scrolled up to read.
  useEffect(() => {
    const el = viewport.current
    if (el && nearBottom.current) el.scrollTop = el.scrollHeight
  }, [messages, live, permissions, forms])

  async function send(text: string): Promise<boolean> {
    // F1: wait for the in-flight ensure when the id is not known yet (fast
    // send right after "+ Phiên mới"); only a failed ensure refuses it.
    const id = await getOcId()
    if (!id) return false
    try {
      await post(`${OC}/session/${id}/prompt`, { text })
      nearBottom.current = true
      setBusy(true)
      localWriteRef.current += 1
      setMessages((m) => [...(m ?? []), { id: `local-${Date.now()}`, type: 'user', text, time: { created: Date.now() } }])
      return true
    } catch (e) {
      notifyError(e, t('chat.send-error'))
      return false
    }
  }

  async function answerPermission(p: Permission, decision: 'once' | 'reject') {
    if (!ocId) return
    const ok = await attempt(() => post(`${OC}/session/${ocId}/permission/${p.id}/reply`, { decision }))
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
        notifyError(e, t('chat.lead-change-error'))
      }
    }
  }

  return (
    <Box className="chat-body">
      <Box className="chat-head">
        <Group justify="space-between" wrap="wrap" className="chat-head-main">
          <Group gap="xs" wrap="nowrap" style={{ minWidth: 0, flex: 1 }}>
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
                  {t('chat.lead-agent')} · {leadWorker ? leadAgentLabel(leadWorker) : '—'}
                  {busy ? ` · ${t('chat.lead-busy')}` : leadWorker && !leadAvailable ? ` · ${t('chat.lead-offline')}` : ''}
                  {leadFallback ? ` · ${t('chat.lead-local-only')}` : ''}
                </span>
                {session?.tokens ? (
                  <span>
                    · {fmtCount(session.tokens.input, language)} in / {fmtCount(session.tokens.output, language)} out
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
                  const id = await getOcId()
                  if (!id) return
                  const ok = await attempt(() => post(`${OC}/session/${id}/agent`, { agent: v }))
                  if (ok !== undefined) {
                    localWriteRef.current += 1
                    setSession((s) => (s ? { ...s, agent: v } : s))
                  }
                }}
                allowDeselect={false}
              />
            ) : null}
            <button type="button" className="chat-ctx-chip" onClick={() => setContextOpen(true)} aria-label={t('chat.context-session')}>
              {ctxTotal === null ? t('chat.context-session') : t('chat.context-session-tokens', { count: fmtCount(ctxTotal, language) })}
            </button>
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
        <Stack gap={14} className="chat-scroll-inner">
          {bannerError ? <Alert color="red">{bannerError}</Alert> : null}
          {messages === null ? (
            // While the OpenCode session is still being ensured (new Kite
            // session) the message skeleton stands in (aria-label only,
            // no visible "loading" line); the composer below is already
            // usable and a fast send waits for the ensure via getOcId,
            // exactly as before.
            <MessageSkeleton />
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
            <div className="chat-bubble-agent chat-typing" role="status">
              <span className="chat-typing-dots" aria-hidden="true">
                <span />
                <span />
                <span />
              </span>
              <span>{t('chat.agent-working')}</span>
            </div>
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
            <FormCard key={f.id} form={f} sessionId={ocId ?? ''} onDone={() => setForms((fs) => fs.filter((x) => x.id !== f.id))} />
          ))}
        </Stack>
      </ScrollArea>
      <Composer
        busy={busy}
        envId={envId}
        pickedEnv={pickedEnv}
        envs={envs}
        envsError={envsError}
        onRetryEnvs={onRetryEnvs}
        kiteSession={kiteSession}
        leadAgents={leadAgents}
        leadWorkerId={leadWorker?.worker_id ?? null}
        leadFallback={leadFallback}
        // Composer keeps the "Hỏi trước khi chạy lệnh" preference per Kite
        // session in this browser, so it gets the Kite id (stable), not the
        // OpenCode id (which only exists after the F1 ensure above).
        sessionId={kiteSession?.kite_session_id ?? sessionId}
        onMoveEnv={moveEnv}
        onLeadWorker={changeLeadWorker}
        onEnvsChanged={onEnvsChanged}
        onSend={send}
        onStop={() => {
          if (ocId) void attempt(() => post(`${OC}/session/${ocId}/interrupt`, {}))
        }}
      />
      {contextOpen ? (
        <ContextPanel
          sessionId={kiteSession?.kite_session_id ?? sessionId}
          sessionTitle={session?.title || t('chat.untitled')}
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
  disabled,
  disabledReason,
  envId,
  pickedEnv,
  envs,
  envsError,
  onRetryEnvs,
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
  // Chat chưa sẵn sàng: composer vẫn hiện đủ khung demo nhưng khóa, kèm
  // lý do ngay trên ô soạn. Mặc định tắt — luồng sẵn sàng không đổi.
  disabled?: boolean
  disabledReason?: string
  envId: string
  pickedEnv: string
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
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
  // Bản nháp ô soạn theo từng phiên (fix-draft-language): rời trang Chat
  // đổi ngôn ngữ rồi quay lại, hoặc chuyển phiên qua lại, chữ đã gõ dở
  // còn nguyên theo đúng phiên; gửi thành công mới xóa nháp của phiên đó.
  const [text, setText] = useState(() => formDrafts.get<{ text: string }>(chatComposerDraftKey(sessionId))?.text ?? '')
  const draftSessionRef = useRef(sessionId)
  useEffect(() => {
    draftSessionRef.current = sessionId
    setText(formDrafts.get<{ text: string }>(chatComposerDraftKey(sessionId))?.text ?? '')
  }, [sessionId])
  useEffect(() => {
    formDrafts.set(chatComposerDraftKey(draftSessionRef.current), { text })
  }, [text])
  const clearComposerDraft = () => formDrafts.clear(chatComposerDraftKey(draftSessionRef.current))
  const [sending, setSending] = useState(false)
  const sendGuardRef = useRef<ReturnType<typeof createBusyGuard> | null>(null)
  if (sendGuardRef.current === null) sendGuardRef.current = createBusyGuard()
  const [pickerOpen, setPickerOpen] = useState(false)
  // Mở picker môi trường thẳng vào form "Thêm môi trường" (nút "+" trong
  // ô soạn — demo mở overlay "Tạo môi trường", xem openAddEnv).
  const [pickerAdd, setPickerAdd] = useState(false)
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
    if (!value || disabled) return
    // Chốt busy đồng bộ + finally: onSend có thể ném (ensure phiên lỗi
    // trước khi vào try của send) — sending phải tắt trong mọi trường hợp,
    // không kẹt khóa ô soạn vĩnh viễn; Enter đôi chỉ gửi một lần.
    await sendGuardRef.current!.tryRun(async () => {
      setSending(true)
      try {
        if (await onSend(value)) { clearComposerDraft(); setText('') }
      } catch {
        // Lỗi gửi đã hiện qua toast của send() / banner ensureError;
        // ở đây chỉ cần tắt sending, không để rejection rơi tự do.
      } finally {
        setSending(false)
      }
    })
  }

  // "Hỏi trước khi chạy lệnh": menu 2 lựa chọn theo demo (ASK_OPTS), giữ
  // theo session ở máy này như trước (load/saveAskBeforeRun).
  function setAsk(value: boolean) {
    setAskBeforeRun(value)
    saveAskBeforeRun(sessionId, value)
  }

  // Composer bị khóa (chat chưa sẵn sàng) thì picker phải đóng hẳn:
  // click ẩn (dispatch sự kiện thẳng vào nút disabled) không được để lại
  // pickerOpen=true rồi tự mở khi chat chuyển sang sẵn sàng (V1-9b).
  useEffect(() => {
    if (disabled) {
      setPickerOpen(false)
      setPickerAdd(false)
    }
  }, [disabled])

  // Nút "+" trong ô soạn (demo: mở "Tạo môi trường"): mở picker môi trường
  // thẳng vào form thêm môi trường mới.
  function openAddEnv() {
    if (disabled) return
    setPickerAdd(true)
    setPickerOpen(true)
  }

  return (
    <Box className="chat-composer">
      <Box className="chat-composer-inner">
        {disabled && disabledReason ? (
          <div className="chat-composer-reason" role="status">
            <IconLock size={14} aria-hidden="true" />
            <span>{disabledReason}</span>
          </div>
        ) : null}
        <div className="chat-composer-box">
          <button type="button" className="chat-comp-plus" title={disabled ? disabledReason : t('env.add-title')} aria-label={t('env.add-title')} onClick={openAddEnv} disabled={disabled}>
            <IconPlus size={18} />
          </button>
          <Textarea
            style={{ flex: 1 }}
            autosize
            minRows={1}
            maxRows={8}
            placeholder={busy ? t('chat.composer-busy') : t('chat.composer-placeholder')}
            value={text}
            disabled={disabled}
            onChange={(e) => setText(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                submit()
              }
            }}
          />
          {busy && !disabled ? (
            <Tooltip label={t('chat.stop-turn')}>
              <ActionIcon size={36} color="red" variant="light" onClick={onStop}>
                <IconPlayerStopFilled size={18} />
              </ActionIcon>
            </Tooltip>
          ) : null}
          <ActionIcon size={36} className="chat-comp-send" onClick={submit} disabled={!text.trim() || sending || disabled} aria-busy={sending} title={disabled ? disabledReason : t('chat.send')} aria-label={t('chat.send')}>
            <IconArrowUp size={17} />
          </ActionIcon>
        </div>
        <div className="chat-chips">
          <EnvPickerPopover
            envs={envs}
            envsError={envsError}
            onRetryEnvs={onRetryEnvs}
            selectedId={pickedEnv}
            locked={envLocked}
            opened={pickerOpen && !disabled}
            onOpenedChange={(open) => {
              setPickerOpen(open)
              if (!open) setPickerAdd(false)
            }}
            startAdd={pickerAdd}
            onSelect={(id) => {
              setPickerOpen(false)
              if (kiteSession && isDefault) onMoveEnv(id)
            }}
            onEnvsChanged={onEnvsChanged}
            trigger={
              <button type="button" className="chat-chip" disabled={envLocked || disabled} onClick={() => { if (!disabled && !envLocked) setPickerOpen((o) => !o) }} title={disabled ? disabledReason : envLocked ? t('chat.env-locked-session') : t('chat.env-pick')}>
                {envLocked ? <IconLock size={13} /> : <IconFolders size={13} />}
                <span>{picked ? envDisplayName(picked) : isDefault ? t('chat.environment-default') : envId}</span>
                {envLocked ? null : <IconChevronDown size={13} />}
              </button>
            }
          />
          <span className="chat-chips-spacer" />
          <Menu position="top-start" withinPortal>
            <Menu.Target>
              <button type="button" className="chat-chip" title={disabled ? disabledReason : t('chat.lead-agent')} disabled={disabled}>
                <IconCpu size={13} />
                <span className="chat-chip-muted">{t('chat.lead-agent')}</span>
                <span>· {leadWorker ? leadAgentLabel(leadWorker) : '—'}</span>
                <IconChevronDown size={13} />
              </button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Label>{t('chat.lead-menu-label')}</Menu.Label>
              {leadFallback ? <Menu.Item disabled>{t('chat.lead-fallback-note')}</Menu.Item> : null}
              {leadAgents.length === 0 ? <Menu.Item disabled>{t('chat.lead-no-workers')}</Menu.Item> : null}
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
                    {available ? '' : ` — ${t('chat.lead-offline')}`}
                  </Menu.Item>
                )
              })}
            </Menu.Dropdown>
          </Menu>
          <Menu position="top-end" withinPortal>
            <Menu.Target>
              <button type="button" className="chat-chip" title={disabled ? disabledReason : t('chat.shell-chip')} disabled={disabled}>
                <span>{askBeforeRun ? t('chat.shell-ask') : t('chat.shell-always')}</span>
                <IconChevronDown size={13} />
              </button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Label>{t('chat.shell-chip')}</Menu.Label>
              <Menu.Item leftSection={askBeforeRun ? <IconCheck size={14} /> : undefined} onClick={() => setAsk(true)}>
                {t('chat.shell-ask')}
              </Menu.Item>
              <Menu.Item leftSection={!askBeforeRun ? <IconCheck size={14} /> : undefined} onClick={() => setAsk(false)}>
                {t('chat.shell-always')}
              </Menu.Item>
            </Menu.Dropdown>
          </Menu>
        </div>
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
  envsError,
  onRetryEnvs,
  selectedId,
  locked,
  opened,
  onOpenedChange,
  startAdd,
  onSelect,
  onEnvsChanged,
  trigger,
}: {
  envs: EnvironmentRow[]
  envsError?: string | null
  onRetryEnvs?: () => void
  selectedId: string
  locked: boolean
  opened: boolean
  onOpenedChange: (open: boolean) => void
  startAdd?: boolean
  onSelect: (id: string) => void
  onEnvsChanged: () => void
  trigger: ReactNode
}) {
  const t = useT()
  const [showAdd, setShowAdd] = useState(false)
  useEffect(() => {
    if (!opened) setShowAdd(false)
  }, [opened])
  // Nút "+" trong ô soạn mở picker thẳng vào form thêm môi trường.
  useEffect(() => {
    if (opened && startAdd) setShowAdd(true)
  }, [opened, startAdd])
  return (
    <Popover opened={opened} onChange={onOpenedChange} width={340} position="top-start" withinPortal>
      <Popover.Target>{trigger}</Popover.Target>
      <Popover.Dropdown p={6}>
        {envsError ? (
          <Stack gap={6} px={8} py={6}>
            <Text size="xs" c="red">
              {t('chat.context-env-load-error')}
            </Text>
            {onRetryEnvs ? (
              <Button size="xs" variant="default" onClick={onRetryEnvs}>
                {t('common.retry')}
              </Button>
            ) : null}
          </Stack>
        ) : null}
        {locked ? (
          <Text size="xs" c="dimmed" px={8} py={6}>
            {t('chat.env-locked-note')}
          </Text>
        ) : null}
        <Stack gap={0}>
          <EnvPickerRow
            name={t('chat.environment-default')}
            path={t('chat.session-no-repo')}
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
              <span className="chat-env-name">{t('env.add-title')}</span>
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
      {selected ? <IconCheck size={15} color="#6c6ce5" /> : null}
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
    <Stack gap="xs" p={8} className="chat-env-form">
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
          disabled={!valid || busy}
          aria-busy={busy}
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
  const t = useT()
  return (
    <Box className="chat-right-strip">
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('plans')} title={t('chat.plans')} aria-label={t('chat.plans')}>
        <IconList size={18} />
        {planCount > 0 ? <span className="chat-strip-count">{planCount}</span> : null}
      </button>
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('reports')} title={t('chat.reports')} aria-label={t('chat.reports')}>
        <IconFileText size={18} />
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
  const t = useT()
  return (
    <Box className={`chat-right${mobile ? ' mobile-open' : ''}`} style={{ width }}>
      <Box className="chat-right-head">
        <div className="chat-right-title-row">
          <span className="chat-right-title">{t('chat.right-title')}</span>
          <ActionIcon variant="subtle" size="sm" onClick={onClose} aria-label={t('chat.right-collapse')}>
            <IconX size={16} />
          </ActionIcon>
        </div>
        <div className="chat-pill-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === 'plans'} className={`chat-pill-tab${tab === 'plans' ? ' active' : ''}`} onClick={() => onTab('plans')}>
            <IconList size={16} />
            {t('chat.plans')}
            <span className="chat-pill-count">{plans.length}</span>
          </button>
          <span className="chat-pill-sep" aria-hidden="true" />
          <button type="button" role="tab" aria-selected={tab === 'reports'} className={`chat-pill-tab${tab === 'reports' ? ' active' : ''}`} onClick={() => onTab('reports')}>
            <IconFileText size={16} />
            {t('chat.reports')}
            <span className="chat-pill-count">{reports.length}</span>
          </button>
        </div>
      </Box>
      <Box className="chat-right-body">
        {tab === 'plans' ? <PlansTab plans={plans} onChanged={onSchedulesChanged} /> : <ReportsTab reports={reports} />}
      </Box>
    </Box>
  )
}

// ---------------------------------------------------------------- Kế hoạch tab
const WEEKDAY_KEYS: Record<number, DictKey> = {
  1: 'chat.weekday.mon',
  2: 'chat.weekday.tue',
  3: 'chat.weekday.wed',
  4: 'chat.weekday.thu',
  5: 'chat.weekday.fri',
  6: 'chat.weekday.sat',
  7: 'chat.weekday.sun',
}

function WeekdayPicker({ value, onChange }: { value: number[]; onChange: (v: number[]) => void }) {
  const t = useT()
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
          {t(WEEKDAY_KEYS[d.value])}
        </button>
      ))}
    </div>
  )
}

function PlansTab({ plans, onChanged }: { plans: PlanRow[]; onChanged: () => void }) {
  const t = useT()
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
        notifyError(e, t('chat.plan-load-error'))
      }
    }
  }

  // C15(b): xóa hẳn kế hoạch (DELETE /api/chat/plans/{name} đã có từ BE,
  // xóa luôn lịch chạy của nó) — khác "Xóa lịch" trong form Sửa (chỉ gỡ lịch).
  const deletePlanRow = async (plan: PlanRow) => {
    if (!confirm(t('chat.delete-plan-confirm', { name: plan.name }))) return
    const res = await attempt(() => deletePlan(plan.name), t('chat.plan-deleted'))
    if (res !== undefined) {
      setContents((c) => {
        const next = { ...c }
        delete next[plan.name]
        return next
      })
      setOpenDraft((o) => (o === plan.name ? null : o))
      onChanged()
    }
  }

  return (
    <Stack gap={0}>
      {plans.length === 0 && !adding ? (
        <Text size="sm" c="dimmed">
          {t('chat.plans-empty')}
        </Text>
      ) : null}
      {plans.map((plan) => {
        const file = plan.plan_path.split('/').pop() ?? plan.plan_path
        return (
          <Box key={plan.plan_path} className="chat-plan-row">
            <Group justify="space-between" wrap="nowrap">
              {/* C15(a): tiêu đề là nút bấm thật (trước đây chỉ là Text có
                  onClick — probe tìm button theo tên file không thấy, bàn
                  phím cũng không bấm được); bấm để mở/đóng nội dung đọc. */}
              <button
                type="button"
                className="chat-plan-title"
                aria-expanded={openDraft === plan.name}
                onClick={() => void openPlan(plan.name)}
              >
                {planTitle(plan.name)}
              </button>
              <Group gap={8} wrap="nowrap">
                {editing === plan.plan_path ? null : (
                  <button type="button" className="chat-link-btn" onClick={() => setEditing(plan.plan_path)}>
                    {t('chat.plan-edit')}
                  </button>
                )}
                <button type="button" className="chat-link-btn danger" onClick={() => void deletePlanRow(plan)}>
                  {t('chat.plan-delete')}
                </button>
              </Group>
            </Group>
            <div className="chat-plan-meta">
              <span className="chat-plan-file">{file}</span>
              <span className="chat-plan-sched">{plan.schedule ? scheduleSummary(plan.schedule) : t('chat.plan-no-schedule')}</span>
            </div>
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
            ) : null}
            {openDraft === plan.name ? (
              contents[plan.name] === undefined ? (
                // Nội dung kế hoạch đang nạp: thanh mờ đúng hình đoạn văn
                // sắp hiện (mẫu .chat-skel của trang), không chữ chờ trơ.
                <div role="status" aria-label={t('common.loading')} style={{ marginTop: 6 }}>
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '92%' }} aria-hidden="true" />
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '78%' }} aria-hidden="true" />
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '64%' }} aria-hidden="true" />
                </div>
              ) : (
                <Text size="sm" c="dimmed" mt={6} style={{ whiteSpace: 'pre-wrap' }}>
                  {contents[plan.name] || `(${t('chat.plan-empty')})`}
                </Text>
              )
            ) : null}
          </Box>
        )
      })}
      {adding ? (
        <AddPlanForm onDone={() => { setAdding(false); onChanged() }} onCancel={() => setAdding(false)} />
      ) : (
        <button type="button" className="chat-plan-add" onClick={() => setAdding(true)}>
          + {t('chat.plan-add')}
        </button>
      )}
    </Stack>
  )
}

// Compact schedule editor: one line by default, the edit form only opens
// on "Sửa" / "Đặt lịch", and collapses again after save or delete.
function ScheduleEditor({ planPath, schedule, onDone, onCancel }: { planPath: string; schedule: ScheduleRow | null; onDone: () => void; onCancel: () => void }) {
  const t = useT()
  const { language } = useLanguage()
  const [weekdays, setWeekdays] = useState<number[]>(schedule?.weekdays ?? [1, 3, 5])
  const [runAt, setRunAt] = useState(schedule?.run_at ?? '08:00')
  const [busy, setBusy] = useState(false)
  const valid = /^\d{2}:\d{2}$/.test(runAt) && weekdays.length > 0
  return (
    <Stack gap={6} mt={8}>
      <WeekdayPicker value={weekdays} onChange={setWeekdays} />
      <Group gap={6} wrap="nowrap">
        <TextInput type="time" lang={language === 'en' ? 'en-US' : 'vi-VN'} value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label={t('chat.plan-run-time')} />
        <Button
          size="xs"
          disabled={!valid || busy}
          aria-busy={busy}
          onClick={async () => {
            setBusy(true)
            const res = schedule
              ? await attempt(() => updatePlanSchedule(schedule.id, { run_at: runAt, weekdays }), t('chat.plan-schedule-saved'))
              : await attempt(() => createPlanSchedule({ plan_path: planPath, run_at: runAt, weekdays }), t('chat.plan-schedule-set'))
            setBusy(false)
            if (res) onDone()
          }}
        >
          {t('chat.plan-save')}
        </Button>
        <button type="button" className="chat-link-btn" onClick={onCancel}>
          {t('chat.plan-cancel')}
        </button>
      </Group>
      {schedule ? (
        <Box>
          <button
            type="button"
            className="chat-link-btn danger"
            onClick={async () => {
              const done = await attempt(() => deletePlanSchedule(schedule.id), t('chat.plan-schedule-deleted'))
              if (done !== undefined) onDone()
            }}
          >
            {t('chat.plan-schedule-delete')}
          </button>
        </Box>
      ) : null}
    </Stack>
  )
}

function AddPlanForm({ onDone, onCancel }: { onDone: () => void; onCancel: () => void }) {
  const t = useT()
  const { language } = useLanguage()
  const [name, setName] = useState('')
  const [content, setContent] = useState('')
  // Lịch chạy là tùy chọn (demo có kế hoạch "Chưa đặt lịch"; BE nhận
  // schedule vắng mặt): mặc định không chọn thứ nào = chưa đặt lịch,
  // không tự gán lịch T2/4/6 khi người dùng không chọn.
  const [weekdays, setWeekdays] = useState<number[]>([])
  const [runAt, setRunAt] = useState('08:00')
  const [busy, setBusy] = useState(false)
  // Tên gõ tự nhiên được slugify thành tên file ASCII máy chủ nhận
  // (planName.ts); slug rỗng (tên toàn ký tự lạ) là lỗi trường, không
  // để máy chủ trả 400 thành toast khó hiểu.
  const fileName = planFileName(name)
  const valid = fileName !== null && (weekdays.length === 0 || /^\d{2}:\d{2}$/.test(runAt))
  return (
    <Card withBorder p="sm" mt={8}>
      <Stack gap="xs">
        <Text fw={600} size="sm">
          {t('chat.plan-add')}
        </Text>
        <TextInput label={t('chat.plan-name')} placeholder={t('chat.plan-name-placeholder')} value={name} onChange={(e) => setName(e.currentTarget.value)} required error={name.trim() && fileName === null ? t('chat.plan-name-invalid') : undefined} />
        <Textarea label={t('chat.plan-content')} placeholder={t('chat.plan-content-placeholder')} autosize minRows={3} maxRows={8} value={content} onChange={(e) => setContent(e.currentTarget.value)} />
        <Text size="xs" fw={500}>
          {t('chat.plan-schedule-repeat')}
        </Text>
        <WeekdayPicker value={weekdays} onChange={setWeekdays} />
        {weekdays.length === 0 ? (
          <Text size="xs" c="dimmed">
            {t('chat.plan-no-schedule')}
          </Text>
        ) : (
          <TextInput type="time" lang={language === 'en' ? 'en-US' : 'vi-VN'} value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label={t('chat.plan-run-time')} />
        )}
        <Group justify="flex-end">
          <Button variant="default" size="xs" onClick={onCancel}>
            {t('chat.plan-cancel')}
          </Button>
          <Button
            size="xs"
            disabled={!valid || busy}
            aria-busy={busy}
            onClick={async () => {
              const planPath = fileName as string
              setBusy(true)
              // Một lệnh tạo file .md trên máy chủ (/api/chat/plans), kèm
              // lịch chạy chỉ khi người dùng đã chọn thứ.
              const res = await attempt(
                () => createPlan({ name: planPath, content, ...(weekdays.length > 0 ? { schedule: { weekdays, run_at: runAt } } : {}) }),
                t('chat.plan-added'),
              )
              setBusy(false)
              if (res) onDone()
            }}
          >
            {t('chat.plan-add')}
          </Button>
        </Group>
      </Stack>
    </Card>
  )
}

// ---------------------------------------------------------------- Báo cáo tab
function ReportsTab({ reports }: { reports: SecretaryReport[] }) {
  const t = useT()
  const { language } = useLanguage()
  const [current, setCurrent] = useState<{ date: string; markdown: string } | null>(null)
  if (current)
    return (
      <Stack gap="xs">
        <Group gap="xs">
          <button type="button" className="chat-link-btn" onClick={() => setCurrent(null)}>
            ← {t('chat.reports')}
          </button>
          <Text size="sm" fw={600}>
            {fmtReportDate(current.date, language)}
          </Text>
        </Group>
        <Markdown text={current.markdown} />
      </Stack>
    )
  return (
    <Stack gap={6}>
      {reports.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t('chat.reports-empty')}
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
              <span className="chat-env-name">{r.title || t('chat.report-title', { date: fmtReportDate(r.date, language) })}</span>
              {/* Dòng phụ như demo: tên file + giờ ghi 00:00, không lặp
                  ngày ISO thô đã có trong tiêu đề. */}
              <span className="chat-env-path">{r.date}.md · 00:00</span>
            </Box>
            <IconChevronRight size={15} />
          </button>
        ))
      )}
    </Stack>
  )
}

// ---------------------------------------------------------------- session context panel (3 tiers)
// Modal "Ngữ cảnh session" (gap 3.12, theo demo): overlay giữa màn hình, 3 tầng
// mỗi tầng 1 card + thanh tiến độ màu riêng (tím Repo / xanh Session / vàng
// Task), thanh tổng 3 màu + "Tổng N / 32.000 token", footer nút "Đóng".
// Màu từng tầng theo đúng demo (layer(repo,'#6c6ce5'), layer(session,'#3fb97c'),
// layer(task,'#e0a63e')).
const TIER_COLORS: Record<string, string> = { repo: '#6c6ce5', session: '#3fb97c', task: '#e0a63e' }

function ContextPanel({ sessionId, sessionTitle, envId, envName, onClose }: { sessionId: string; sessionTitle: string; envId: string; envName: string; onClose: () => void }) {
  const t = useT()
  const { language } = useLanguage()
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
            { key: 'repo', label: translate('chat.context-tier-repo'), tokens: null, detail: translate('chat.context-load-error', { message }) },
            { key: 'session', label: translate('chat.context-tier-session'), tokens: null, detail: translate('chat.context-load-error', { message }) },
            { key: 'task', label: translate('chat.context-tier-task'), tokens: null, detail: translate('chat.context-load-error', { message }) },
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
            { key: 'repo', label: translate('chat.context-tier-repo'), tokens: repoTokens, detail: envCtx.description ?? envName, estimated: true },
            { key: 'session', label: translate('chat.context-tier-session'), tokens: null, detail: translate('chat.context-no-data') },
            { key: 'task', label: translate('chat.context-tier-task'), tokens: null, detail: translate('chat.context-no-data') },
          ])
          setTotal(repoTokens)
          setEstimated(true)
        } catch {
          if (!cancelled) {
            setTiers([
              { key: 'repo', label: translate('chat.context-tier-repo'), tokens: null, detail: translate('chat.context-env-load-error') },
              { key: 'session', label: translate('chat.context-tier-session'), tokens: null, detail: translate('chat.context-no-data') },
              { key: 'task', label: translate('chat.context-tier-task'), tokens: null, detail: translate('chat.context-no-data') },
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

  const tierPct = (tokens: number | null) => (tokens === null ? 0 : Math.min(100, Math.round((tokens / CONTEXT_TOKEN_BUDGET) * 100)))
  return (
    <div
      className="chat-ctx-overlay"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="chat-ctx-modal" role="dialog" aria-label={t('chat.context-session')}>
        <button type="button" className="chat-ctx-x" onClick={onClose} aria-label={t('chat.context-close-aria')}>
          <IconX size={16} />
        </button>
        <h2>
          {t('chat.context-session')} — {sessionTitle}
        </h2>
        <p className="chat-ctx-sub">{t('chat.context-env-line', { name: envName })}</p>
        {loading ? (
          <div className="chat-ctx-skeleton" role="status" aria-label={t('chat.context-loading')}>
            {[0, 1, 2].map((i) => (
              <div key={i} className="chat-ctx-layer" aria-hidden="true">
                <span className="chat-skel chat-skel-ctx-head" style={{ width: `${46 - i * 6}%` }} />
                <span className="chat-skel chat-skel-ctx-bar" />
                <span className="chat-skel chat-skel-ctx-line" style={{ width: `${88 - i * 9}%` }} />
                <span className="chat-skel chat-skel-ctx-line" style={{ width: `${64 - i * 7}%` }} />
              </div>
            ))}
          </div>
        ) : (
          <>
            {tiers.map((tier, i) => (
              <div key={tier.key} className="chat-ctx-layer">
                <div className="chat-ctx-layer-head">
                  <span>
                    {i + 1} · {tier.label}
                  </span>
                  <span>{tier.tokens === null ? '—' : `${tier.estimated ? '~' : ''}${t('chat.context-token-count', { count: fmtCount(tier.tokens, language) })}`}</span>
                </div>
                <div className="chat-ctx-bar">
                  <div style={{ width: `${tierPct(tier.tokens)}%`, background: TIER_COLORS[tier.key] ?? '#6c6ce5' }} />
                </div>
                {tier.detail ? <div className="chat-ctx-layer-detail">{tier.detail}</div> : null}
              </div>
            ))}
            {total !== null ? (
              <>
                <div className="chat-ctx-total">
                  {tiers.map((tier) => (
                    <div
                      key={tier.key}
                      style={{ width: `${tierPct(tier.tokens)}%`, background: TIER_COLORS[tier.key] ?? '#6c6ce5' }}
                    />
                  ))}
                </div>
                <p className="chat-ctx-total-line">
                  {t('chat.context-total', { total: fmtCount(total, language), budget: fmtCount(CONTEXT_TOKEN_BUDGET, language) })}
                </p>
              </>
            ) : null}
            {estimated ? (
              <Text size="xs" c="dimmed" mt="sm">
                {t('chat.context-estimate-note')}
              </Text>
            ) : null}
          </>
        )}
        <div className="chat-ctx-foot">
          <button type="button" className="chat-ctx-close-btn" onClick={onClose}>
            {t('chat.context-close')}
          </button>
        </div>
      </div>
    </div>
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
        if (p.type === 'text')
          return p.text.trim() ? (
            <div key={i} className="chat-bubble-agent">
              <Markdown text={p.text} />
            </div>
          ) : null
        if (p.type === 'reasoning') return p.text.trim() ? <Fold key={i} label={t('chat.thinking')} text={p.text} /> : null
        return <ToolCard key={p.id} name={p.name} state={p.state} />
      })}
      {streaming && parts.length === 0 ? (
        <div className="chat-bubble-agent chat-typing" role="status">
          <span className="chat-typing-dots" aria-hidden="true">
            <span />
            <span />
            <span />
          </span>
          <span>{t('chat.writing')}</span>
        </div>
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
          <span className="chat-tool-dot" role="img" aria-label={t('common.loading')} />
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

// Apply/commit clicks use the shared ConfirmButton (V4-10): one busy
// standard app-wide — confirm disabled with the running action as its
// label ("Đang áp…"/"Đang commit…"), never a spinning circle.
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
          busyLabel={t('chat.applying')}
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
          busyLabel={t('chat.committing')}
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
            disabled={!complete || busy}
            aria-busy={busy}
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
