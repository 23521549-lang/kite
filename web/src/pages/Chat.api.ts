// Chat page API (web/src/pages/Chat.api.ts).
//
// Real back-end endpoints (read from src/kite/web/app.py,
// web/schedules_api.py and web/secretary_api.py on 2026-11-29) are used
// through the shared helpers in ../api (imported, never copied). Anything
// the back end does NOT provide yet is declared here as a typed contract
// with the exact method + path the back end must add; the UI degrades
// honestly (shows "chưa có dữ liệu") instead of inventing numbers.
//
// Real endpoints used by this page:
//   GET  /api/chat/info, /api/chat/sessions, POST /api/chat/sessions,
//   POST /api/chat/sessions/{id}/move|archive, DELETE /api/chat/sessions/{id}
//   GET  /api/environments, POST /api/environments {name, path, url},
//   GET  /api/environments/{id}/context
//   GET  /api/chat/lead-agents -> {gateway_up, lead_agents, ready_count}
//   GET / POST / DELETE /api/chat/sessions/{id}/lead-agent
//   GET  /api/chat/sessions/{id}/context -> {tiers, total_tokens, token_cap}
//   GET  /api/chat/plans, POST /api/chat/plans, GET/PATCH/DELETE /api/chat/plans/{name}
//   GET  /api/chat/d2/{task_id}, GET /api/chat/secretary/reports[/{date}]
//   GET  /api/schedules, POST /api/schedules {plan_path, kind, run_at, weekdays},
//   PATCH /api/schedules/{id}, DELETE /api/schedules/{id}
//   GET  /api/secretary/reports, GET /api/secretary/reports/{date}
//   OpenCode proxy /api/opencode/api/... (sessions, messages, events)
import { del, get, patch, post, type EnvironmentRow, type ScheduleRow, type SecretaryReport } from '../api'
import { translate, type DictKey } from '../i18n'

export type { EnvironmentRow, ScheduleRow, SecretaryReport }

// ---------------------------------------------------------------- lead agent (BE chuẩn, wave 2)
// Contract BE lead-agent (src/kite/web/chat_api.py) làm chuẩn:
// Agent trưởng = 1 worker, chọn theo tên worker, lưu trên máy chủ theo
// session Kite. FE không còn contract lead-worker POST riêng.
export type LeadAgent = {
  worker_id: string
  name: string
  label: string | null
  type?: string | null
  brand?: string | null
  models: string[]
  ready: boolean
  alive: boolean
  in_gateway: boolean
  busy: boolean
  loaded_model?: string | null
  draining: boolean
  seconds_since_heartbeat?: number | null
}

export type LeadAgentsResponse = { gateway_up: boolean; lead_agents: LeadAgent[]; ready_count: number }

export async function listLeadAgents(): Promise<LeadAgentsResponse> {
  return get<LeadAgentsResponse>('/api/chat/lead-agents')
}

/** Lựa chọn Agent trưởng của một session Kite (worker_id null = chưa chọn). */
export type LeadAgentChoice = {
  kite_session_id: string
  environment_id?: string | null
  worker_id: string | null
  worker_name: string | null
  label: string | null
  ready: boolean | null
  note: string | null
}

export async function getLeadAgent(sessionId: string): Promise<LeadAgentChoice> {
  return get<LeadAgentChoice>(`/api/chat/sessions/${encodeURIComponent(sessionId)}/lead-agent`)
}

export async function setLeadAgent(sessionId: string, workerId: string): Promise<LeadAgentChoice> {
  return post<LeadAgentChoice>(`/api/chat/sessions/${encodeURIComponent(sessionId)}/lead-agent`, { worker_id: workerId })
}

export async function clearLeadAgent(sessionId: string): Promise<{ kite_session_id: string; worker_id: null; cleared: boolean }> {
  return del(`/api/chat/sessions/${encodeURIComponent(sessionId)}/lead-agent`)
}

/** Label hiển thị: label thật của worker, nếu không có thì worker_id (không bao giờ rỗng). */
export function leadAgentLabel(a: LeadAgent | LeadAgentChoice): string {
  const label = a.label?.trim()
  if (label) return label
  return a.worker_id ?? ('name' in a ? a.name : '') ?? ''
}

/** Agent trưởng có chạy được không: ready = gateway alive trong 90s + không draining. */
export function isLeadAgentReady(a: LeadAgent): boolean {
  return a.ready
}

// ---------------------------------------------------------------- plans + schedules
// Kế hoạch .md sống trên máy chủ: GET/POST/PATCH/DELETE /api/chat/plans
// (chat_api.py) — tạo kèm ``schedule`` thì đặt luôn lịch chạy lặp theo thứ +
// giờ, không cần gọi /api/schedules riêng. Lịch của kế hoạch vẫn đọc/sửa/xóa
// qua /api/schedules (ScheduleRow.plan_path = đường dẫn file .md trên máy chủ).
export type PlanFile = { name: string; path: string; chars: number; updated_at: number; schedules: string[] }

export async function listPlans(): Promise<PlanFile[]> {
  const data = await get<{ plans: PlanFile[] }>('/api/chat/plans')
  return data.plans ?? []
}

export async function getPlan(name: string): Promise<PlanFile & { content: string }> {
  return get<PlanFile & { content: string }>(`/api/chat/plans/${encodeURIComponent(name)}`)
}

export async function createPlan(body: {
  name: string
  content: string
  schedule?: { weekdays: number[]; run_at: string }
}): Promise<PlanFile & { schedule?: ScheduleRow | null }> {
  return post<PlanFile & { schedule?: ScheduleRow | null }>('/api/chat/plans', body)
}

export async function updatePlan(name: string, content: string): Promise<PlanFile & { content: string }> {
  return patch<PlanFile & { content: string }>(`/api/chat/plans/${encodeURIComponent(name)}`, { content })
}

export async function deletePlan(name: string): Promise<{ deleted: boolean; name: string; schedules_deleted: number }> {
  return del<{ deleted: boolean; name: string; schedules_deleted: number }>(`/api/chat/plans/${encodeURIComponent(name)}`)
}

/** One plan row: a distinct plan_path with its (at most one) schedule. */
export type PlanRow = { name: string; plan_path: string; schedule: ScheduleRow | null }

/** Ghép file .md trên máy chủ với lịch chạy của nó (khớp plan_path, hoặc id lịch). */
export function plansFromFiles(plans: PlanFile[], schedules: ScheduleRow[]): PlanRow[] {
  return plans
    .map((p) => ({
      name: p.name,
      plan_path: p.path,
      schedule: schedules.find((s) => s.plan_path === p.path || p.schedules.includes(s.id)) ?? null,
    }))
    .sort((a, b) => a.name.localeCompare(b.name, 'vi'))
}

export const WEEKDAYS = [
  { value: 1, label: 'T2' },
  { value: 2, label: 'T3' },
  { value: 3, label: 'T4' },
  { value: 4, label: 'T5' },
  { value: 5, label: 'T6' },
  { value: 6, label: 'T7' },
  { value: 7, label: 'CN' },
] as const

const WEEKDAY_KEYS: Record<number, DictKey> = {
  1: 'chat.weekday.mon',
  2: 'chat.weekday.tue',
  3: 'chat.weekday.wed',
  4: 'chat.weekday.thu',
  5: 'chat.weekday.fri',
  6: 'chat.weekday.sat',
  7: 'chat.weekday.sun',
}

export function weekdayLabel(value: number): string {
  const key = WEEKDAY_KEYS[value]
  return key ? translate(key) : `T${value}`
}

/** "08:00 thứ 2/4/6" — the one-line schedule summary; null when unscheduled. */
export function scheduleSummary(s: ScheduleRow | null): string | null {
  if (!s) return null
  if (s.kind === 'weekly' && (s.weekdays?.length ?? 0) > 0)
    return translate('chat.plan-schedule-weekly', {
      time: s.run_at,
      days: (s.weekdays ?? []).map(weekdayLabel).join('/').replaceAll('T', ''),
    })
  if (s.kind === 'daily') return translate('chat.plan-schedule-daily', { time: s.run_at })
  return `${s.run_at} · ${s.kind}`
}

export async function listSchedules(): Promise<ScheduleRow[]> {
  const data = await get<{ schedules: ScheduleRow[] }>('/api/schedules')
  return data.schedules ?? []
}

export async function createPlanSchedule(body: { plan_path: string; run_at: string; weekdays: number[] }): Promise<ScheduleRow> {
  return post<ScheduleRow>('/api/schedules', { plan_path: body.plan_path, kind: 'weekly', run_at: body.run_at, weekdays: body.weekdays })
}

export async function updatePlanSchedule(id: string, body: { run_at: string; weekdays: number[] }): Promise<ScheduleRow> {
  return patch<ScheduleRow>(`/api/schedules/${encodeURIComponent(id)}`, { kind: 'weekly', run_at: body.run_at, weekdays: body.weekdays })
}

export async function deletePlanSchedule(id: string): Promise<unknown> {
  return del(`/api/schedules/${encodeURIComponent(id)}`)
}

// ---------------------------------------------------------------- secretary reports
export async function listSecretaryReports(): Promise<SecretaryReport[]> {
  const data = await get<{ reports: SecretaryReport[] }>('/api/secretary/reports')
  return data.reports ?? []
}

export async function loadSecretaryReport(date: string): Promise<{ date: string; markdown: string }> {
  return get<{ date: string; markdown: string }>(`/api/secretary/reports/${encodeURIComponent(date)}`)
}

// ---------------------------------------------------------------- session context (3 tiers)
// Endpoint thật (BE chat_api.py): GET /api/chat/sessions/{id}/context ->
//   { kite_session_id, tiers: [{key: 'repo'|'session'|'task', label, tokens,
//     detail, ...}], total_tokens, token_cap, over_cap, ... }
// Shape chuẩn (wave 2): FE đọc tiers/total_tokens. BE giữ thêm alias cũ
// layers/total_tokens_estimate (cùng giá trị) để tương thích, không phải
// shape FE đọc. Khi endpoint trả 404 (router chưa mount) thì UI rơi về
// ngữ cảnh môi trường với nhãn "ước tính" — xem ContextPanel trong Chat.tsx.
export const CONTEXT_TOKEN_BUDGET = 32000

export type ContextTier = {
  key: 'repo' | 'session' | 'task'
  label: string
  tokens: number | null
  detail: string | null
  name?: string
  present?: boolean
  chars?: number
  note?: string | null
}

export type SessionContext = {
  kite_session_id: string
  tiers: ContextTier[]
  total_tokens: number
  token_cap: number
  over_cap: boolean
  token_note?: string
  // Alias tương thích do BE giữ lại (cùng giá trị với tiers/total_tokens).
  layers?: ContextTier[]
  total_tokens_estimate?: number
}

export async function getSessionContext(sessionId: string): Promise<SessionContext> {
  return get<SessionContext>(`/api/chat/sessions/${encodeURIComponent(sessionId)}/context`)
}

/** Characters -> tokens, rough estimate (÷4). Only used with the "ước tính" label. */
export function estimateTokens(chars: number): number {
  return Math.ceil(chars / 4)
}

// ---------------------------------------------------------------- lead-agent fallback (chỉ khi endpoint 404)
// Lựa chọn Agent trưởng sống trên máy chủ (GET/POST/DELETE lead-agent).
// CHỈ khi endpoint trả 404 (router chat chưa mount) thì lựa chọn mới giữ
// ở máy này (localStorage) và UI phải hiện rõ "chỉ lưu ở máy này" — xem
// Conversation trong Chat.tsx. Mọi lỗi khác (401/409/500, lỗi shape)
// không rơi về fallback này.
export const LEAD_WORKER_KEY = 'kite.chat.leadWorker'
export const ASK_BEFORE_RUN_KEY = 'kite.chat.askBeforeRun'

export function loadLeadWorker(sessionId: string): string | null {
  try {
    const all = JSON.parse(localStorage.getItem(LEAD_WORKER_KEY) ?? '{}') as Record<string, string>
    return all[sessionId] ?? null
  } catch {
    return null
  }
}

export function saveLeadWorker(sessionId: string, workerId: string): void {
  try {
    const all = JSON.parse(localStorage.getItem(LEAD_WORKER_KEY) ?? '{}') as Record<string, string>
    all[sessionId] = workerId
    localStorage.setItem(LEAD_WORKER_KEY, JSON.stringify(all))
  } catch {
    /* choice stays in memory for this visit */
  }
}

export function loadAskBeforeRun(sessionId: string): boolean {
  try {
    const all = JSON.parse(localStorage.getItem(ASK_BEFORE_RUN_KEY) ?? '{}') as Record<string, boolean>
    return all[sessionId] ?? true
  } catch {
    return true
  }
}

export function saveAskBeforeRun(sessionId: string, value: boolean): void {
  try {
    const all = JSON.parse(localStorage.getItem(ASK_BEFORE_RUN_KEY) ?? '{}') as Record<string, boolean>
    all[sessionId] = value
    localStorage.setItem(ASK_BEFORE_RUN_KEY, JSON.stringify(all))
  } catch {
    /* toggle stays in memory for this visit */
  }
}

// ---------------------------------------------------------------- layout persistence
export const LAYOUT_KEYS = {
  historyWidth: 'kite.chat.historyWidth',
  rightWidth: 'kite.chat.rightWidth',
  rightOpen: 'kite.chat.rightOpen',
  rightTab: 'kite.chat.rightTab',
} as const

export function loadNumber(key: string, fallback: number, min: number, max: number): number {
  // Key chưa có thì localStorage.getItem trả null — Number(null) là 0
  // (finite) nên phải kiểm null trước, nếu không giá trị luôn bị kẹp về
  // min và fallback không bao giờ được dùng (khung phải 260 thay vì 326,
  // cột lịch sử 200 thay vì 270).
  const stored = localStorage.getItem(key)
  if (stored === null) return fallback
  const raw = Number(stored)
  if (!Number.isFinite(raw)) return fallback
  return Math.min(max, Math.max(min, raw))
}

export function loadBoolean(key: string, fallback: boolean): boolean {
  const raw = localStorage.getItem(key)
  return raw === null ? fallback : raw === 'true'
}

// The OpenCode 2 server behind Kite's chat proxy (Chat.tsx and ChatMessages.tsx).
export const OC = '/api/opencode/api'
