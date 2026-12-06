// Trang Môi trường — helper API riêng của trang (không sửa web/src/api.ts).
//
// Endpoint thật đã có trên back end (poc/kaggle_worker/web/app.py):
//   GET    /api/environments                        -> { environments: EnvCard[] }
//          Mỗi card đã có branch/head/clean/last_sync/session_count/
//          task_count/lesson_count/spend_month_usd (trang này KHÔNG hiện chi).
//   POST   /api/environments                       -> EnvIn { name, path, url, branch, pat }
//          branch chỉ dùng khi clone từ URL; pat chỉ dùng khi clone từ URL;
//          url mà không có path thì back end clone repo vào thư mục Kite quản lý.
//   POST   /api/environments/{id}/sync
//   DELETE /api/environments/{id}                  -> 409 khi còn session đang
//          mở hoặc task QUEUED/LEASED.
//   POST   /api/environments/{id}/pat  +  DELETE .../pat
//   PATCH  /api/environments/{id}                  -> { description } (chỉ mô tả)
//   GET    /api/environments/{id}/context          -> description, codemap
//          { status, files, symbols: { total, ... }, top_files: [{ path, symbols }] },
//          agents_md, preview.
//   POST   /api/environments/{id}/codemap/rebuild
//   GET    /api/chat/sessions, GET /api/tasks?limit=N, GET /api/repos/memory,
//   GET    /api/repos/experience (xem web/src/api.ts).
//
// HẠN CHẾ ĐÃ BIẾT — cần back end / lane khác cung cấp (chưa có endpoint):
//   1. "Số node" của một môi trường: back end ĐÃ thêm node_count vào
//      env_card (environments_api.py `_env_card`, lane BE 30/11 — cùng
//      nguồn graph.json với tab Context nên hai số không lệch). SYN 01/12:
//      thẻ DÙNG node_count + codemap_built_at từ env_card, KHÔNG còn GET
//      .../context riêng cho mỗi thẻ (xem nodeCountOfCard/codemapBuiltAtOf).
//   2. Codemap: context chỉ trả top_files (file nhiều ký hiệu nhất), không có
//      danh sách đầy đủ file/thư mục kèm số node từng phần, cũng không có tên
//      hàm. Ô tìm kiếm trong modal Ngữ cảnh vì vậy chỉ lọc được theo tên file
//      trong top_files. Cần endpoint liệt kê toàn bộ file + số node + ký hiệu.
//   3. "Bài học áp dụng": GET /api/repos/memory trả lessons dạng chuỗi (không
//      tách tiêu đề/nội dung); trang này lấy dòng đầu làm tiêu đề, phần còn
//      lại làm nội dung. Cần endpoint bài học có { id, title, content }.
//   4. Trang Kiến thức chưa có bộ lọc theo môi trường trên giao diện (tuy API
//      listKnowledge đã nhận environment_id). Ô "Bài học" vì vậy chỉ mở
//      /knowledge; lane Kiến thức cần nhận lọc env (vd. /knowledge?env=<id>).
//   5. Trang Chat không có chế độ lọc theo môi trường. Ô "Task" mở phiên chat
//      đang hoạt động mới nhất của môi trường đó, nếu chưa có thì tạo phiên mới
//      trong môi trường đó rồi mở.
//   6. Mô tả không có trong EnvIn lúc tạo: tạo xong trang gọi PATCH mô tả.
//      api.ts createEnvironment cũng chưa khai branch/pat trong kiểu của nó,
//      nên hàm tạo ở đây gọi post() trực tiếp với đủ trường EnvIn.
//   7. "Task đang giữ": back end chỉ phân biệt QUEUED (đang chờ) và LEASED
//      (đang chạy/giữ). Kiểm tra chặn xóa dùng đúng hai trạng thái đó.
import {
  createChatSession,
  deleteEnvironment,
  envDisplayName,
  envRepoLabel,
  get,
  getEnvContext,
  getExperience,
  getRepoMemory,
  listChatSessions,
  listEnvironments,
  post,
  saveEnvDescription,
  type EnvContextData,
  type EnvironmentRow,
  type ExperienceDoc,
  type KiteChatSession,
  type RepoMemory,
  type TaskRow,
} from '../api'
import { translate } from '../i18n'

export type {
  EnvContextData,
  EnvironmentRow,
  ExperienceDoc,
  KiteChatSession,
  RepoMemory,
  TaskRow,
}
export { envDisplayName, envRepoLabel }

export const DEFAULT_ENV: EnvironmentRow = { id: 'default', name: 'Default', kind: 'default' }

export function withDefault(envs: EnvironmentRow[]): EnvironmentRow[] {
  if (envs.some((e) => e.id === 'default')) return envs
  return [DEFAULT_ENV, ...envs]
}

export function isDefaultEnv(env: EnvironmentRow): boolean {
  return env.id === 'default'
}

export function kindLabel(env: EnvironmentRow): string {
  if (env.kind === 'github') return 'GitHub'
  if (env.kind === 'local') return 'Local'
  return translate('env.default-name')
}

/** Số liệu hiển thị trên khung: lấy từ env_card (back end tính sẵn). */
export function envCounts(env: EnvironmentRow): {
  sessions: number | null
  tasks: number | null
  lessons: number | null
} {
  return {
    sessions: env.sessions ?? env.session_count ?? null,
    tasks: env.tasks ?? env.task_count ?? null,
    lessons: env.lessons ?? env.lesson_count ?? null,
  }
}

/**
 * Hàng thẻ lấy từ GET /api/environments — back end đã kèm node_count +
 * codemap_built_at trên mỗi card (environments_api.py `_env_card`).
 * Hai trường này KHÔNG có trong kiểu chung EnvironmentRow (web/src/api.ts,
 * file chung — không chạm ở lane trang) nên khai ở đây.
 */
export type EnvCardRow = EnvironmentRow & {
  node_count?: number | null
  codemap_built_at?: number | string | null
}

/** "Số node" trên thẻ = node_count của card; chưa build / graph hỏng -> null ("—"). */
export function nodeCountOfCard(env: EnvCardRow): number | null {
  return typeof env.node_count === 'number' ? env.node_count : null
}

/** "Codemap cập nhật DD/MM" ở chân thẻ = codemap_built_at của card; chưa có -> null. */
export function codemapBuiltAtOf(env: EnvCardRow): number | string | null {
  return env.codemap_built_at ?? null
}

/**
 * D4 — thẻ Local hiện "Không gắn repo" dù đã gắn thư mục: envRepoLabel
 * (file chung) chỉ lấy owner/repo/url, không lấy `path`. Hiển thị tên
 * thư mục (basename) — ngắn như owner/repo của demo, không lộ đường dẫn
 * tuyệt đối (đường dẫn đầy đủ vẫn có ở tab Tổng quan trang chi tiết +
 * hàng Repo trong modal Ngữ cảnh).
 */
export function localRepoName(env: EnvironmentRow): string | null {
  if (env.kind !== 'local' || !env.path) return null
  const parts = env.path.replace(/\/+$/, '').split('/')
  return parts[parts.length - 1] || null
}

export async function loadEnvironments(): Promise<EnvCardRow[]> {
  return withDefault(await listEnvironments()) as EnvCardRow[]
}

// ---------------------------------------------------------------- tạo môi trường
export type CreateEnvInput = {
  name: string
  kind: 'github' | 'local'
  branch: string
  url: string
  path: string
  pat: string
  description: string
}

export async function createEnvironmentFull(input: CreateEnvInput): Promise<{
  env: EnvironmentRow
  descriptionSaved: boolean
}> {
  const body = {
    name: input.name.trim(),
    // GitHub: clone từ URL (path để trống); Local: đăng ký thư mục đã có.
    path: input.kind === 'local' ? input.path.trim() : '',
    url: input.kind === 'github' ? input.url.trim() : '',
    branch: input.kind === 'github' ? input.branch.trim() || undefined : undefined,
    pat: input.kind === 'github' && input.pat.trim() ? input.pat.trim() : undefined,
  }
  const created = await post<{ id?: string } & EnvironmentRow>('/api/environments', body)
  const env = (created ?? {}) as EnvironmentRow
  let descriptionSaved = true
  if (input.description.trim() && env.id) {
    try {
      await saveEnvDescription(env.id, input.description.trim())
    } catch {
      // Môi trường đã tạo xong; mô tả chưa lưu được — người dùng sửa lại sau.
      descriptionSaved = false
    }
  }
  return { env, descriptionSaved }
}

// ---------------------------------------------------------------- chặn xóa
export type DeleteBlockers = {
  activeSessions: number
  queuedTasks: number
  leasedTasks: number
  blocked: boolean
  reasons: string[]
}

export async function loadDeleteBlockers(envId: string): Promise<DeleteBlockers> {
  const [sessions, tasks] = await Promise.all([
    listChatSessions().catch(() => [] as KiteChatSession[]),
    get<{ tasks: TaskRow[] }>('/api/tasks?limit=100').catch(() => ({ tasks: [] as TaskRow[] })),
  ])
  const activeSessions = sessions.filter(
    (s) => s.environment_id === envId && s.status !== 'archived',
  ).length
  const mine = (tasks.tasks ?? []).filter((t) => t.environment_id === envId)
  const queuedTasks = mine.filter((t) => t.state === 'QUEUED').length
  const leasedTasks = mine.filter((t) => t.state === 'LEASED' || t.state === 'RUNNING').length
  // Lý do chặn xóa là số đếm; chữ hiển thị do FE dịch theo ngôn ngữ
  // (env.delete.reason-*), không đóng cứng tiếng Việt ở tầng API.
  const blocked = activeSessions > 0 || queuedTasks > 0 || leasedTasks > 0
  return { activeSessions, queuedTasks, leasedTasks, blocked, reasons: [] }
}

export async function removeEnvironment(envId: string): Promise<void> {
  await deleteEnvironment(envId)
}

// ---------------------------------------------------------------- ngữ cảnh (modal)
export type ContextBundle = {
  context: EnvContextData | null
  memory: RepoMemory | null
  experience: ExperienceDoc | null
}

export async function fetchContextBundle(env: EnvironmentRow): Promise<ContextBundle> {
  const repoKey = envRepoLabel(env) ?? env.path ?? env.id
  const [context, memory, experience] = await Promise.all([
    getEnvContext(env.id).catch(() => null as EnvContextData | null),
    env.path ? getRepoMemory(env.path).catch(() => null as RepoMemory | null) : Promise.resolve(null),
    env.path ? getExperience(repoKey).catch(() => null as ExperienceDoc | null) : Promise.resolve(null),
  ])
  return { context, memory, experience }
}

/** Một bài học dạng chuỗi: dòng đầu là tiêu đề, phần còn lại là nội dung. */
export function splitLesson(line: string): { title: string; content: string } {
  const [first, ...rest] = line.split('\n')
  return { title: (first ?? '').trim() || line.trim(), content: rest.join('\n').trim() }
}

// ---------------------------------------------------------------- điều hướng từ ô số liệu
/** Phiên chat đang hoạt động mới nhất của môi trường (để mở thẳng trang Chat). */
export function latestActiveSession(
  sessions: KiteChatSession[],
  envId: string,
): KiteChatSession | null {
  const mine = sessions.filter((s) => s.environment_id === envId && s.status !== 'archived')
  return mine.length ? mine[mine.length - 1] : null
}

export async function openChatForEnv(
  envId: string,
  sessions: KiteChatSession[],
): Promise<string | null> {
  const existing = latestActiveSession(sessions, envId)
  if (existing) return existing.kite_session_id
  const created = await createChatSession({ environment_id: envId })
  return created?.kite_session_id ?? null
}

/** Trang Kiến thức chưa nhận lọc theo môi trường (xem hạn chế 4 ở đầu file). */
export function knowledgeUrlForEnv(): string {
  return '/knowledge'
}
