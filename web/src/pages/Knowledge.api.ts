// Page-local API for the Knowledge page (web/src/pages/Knowledge.tsx).
//
// REAL back end: the knowledge-tree router (poc/kaggle_worker/web/knowledge_api.py),
// backed by the single source of truth web/knowledge_store.py — one tree rooted
// at "kite" (<state>/kite: Kiến thức/<chủ đề>/...md, Bài học/<repo>/...md)
// with its SQLite index.
// - GET /api/knowledge-tree — the whole tree (root "kite" → 2 branches)
// - GET /api/knowledge-tree/files/<rel> — one .md file's text
// - PUT /api/knowledge-tree/files/<rel> {content} — edit a file in place
//   (the store re-chunks it at once)
// - POST /api/knowledge-tree/upload — many files at once; the server converts
//   each one and splits it by heading into many .md files
// - GET /api/knowledge-tree/lessons/pending — the pending queue: flat
//   `lessons`, the same lessons pre-grouped by repo in `groups`, and
//   `files` (tree files still pending approval, text included)
// - PUT /api/knowledge-tree/lessons/{entry_id} {text} — save an edited
//   draft of a pending lesson (the queue entry itself is rewritten)
// - POST /api/knowledge-tree/lessons/{entry_id}/approve|reject — approve
//   takes an optional {text} to approve the edited draft in one call
// - POST /api/knowledge-tree/files/{rel}/approve|reject — decide a
//   pending file (approve joins the tree, reject leaves both tabs)
// - GET /api/knowledge-tree/search?q= — keyword search over approved chunks
// - GET /api/knowledge-tree/chunks[?file=] — the chunk store
// Retrieval is keyword-over-chunks, NOT vector retrieval (there is no vector
// DB in this repo). The old endpoints (GET/POST/DELETE /api/knowledge,
// /api/repos/memory/*) are NOT used by this page anymore, and the
// never-existing PUT /api/knowledge/{doc_id}/markdown was never created —
// editing goes through PUT /api/knowledge-tree/files/... instead.

import { badResponseError, requireRecord } from '../responseShapeLogic'
import { ApiError, get, post, put } from '../api'
import { translate } from '../i18n'
import { useKite } from '../store'

export const ALLOWED_EXTS = ['.md', '.txt', '.docx', '.pdf', '.pptx']
export const MAX_FILE_BYTES = 20 * 1024 * 1024

// ---------------------------------------------------------------------- tree
export type TreeNode = {
  name: string
  kind: 'root' | 'folder' | 'file'
  /** Relative path inside the tree ("Kiến thức/<chủ đề>/<file>.md"). */
  path?: string
  children?: TreeNode[]
  /** "chưa có dữ liệu thật" on an empty branch/root. */
  note?: string
  id?: number
  approval_status?: string
  embedding_status?: string
  chunk_count?: number
}

/** GET /api/knowledge-tree — the whole tree. */
export async function loadKnowledgeTree(): Promise<TreeNode> {
  const data = await get<TreeNode>('/api/knowledge-tree')
  // Gốc cây phải là object có tên + mảng children (rỗng cũng là mảng):
  // sai định dạng hiện lỗi tải thay vì cây trống giả (Pha 3 Việc 4).
  const root = requireRecord(data)
  if (typeof root.name !== 'string') throw badResponseError()
  if (root.children !== undefined && !Array.isArray(root.children)) throw badResponseError()
  return data
}

/** Every .md file in the tree, in tree order (root → branches → folders → files). */
export function treeFiles(tree: TreeNode): TreeNode[] {
  const out: TreeNode[] = []
  const walk = (node: TreeNode) => {
    if (node.kind === 'file') out.push(node)
    for (const child of node.children ?? []) walk(child)
  }
  walk(tree)
  return out
}

// ------------------------------------------------------------------- lessons
export type PendingLesson = {
  id: string
  /** Absolute repo path ("" for a global entry). */
  repo: string
  task_id?: string
  text: string
}

/** One repo group of pending lessons, as the back end groups them. */
export type BackendPendingGroup = {
  /** The lessons' repo string as queued ("" for a global entry). */
  repo: string
  /** Slug-hash of the repo ("" for a global entry). */
  repo_key: string
  lessons: PendingLesson[]
}

/**
 * One tree file awaiting a decision in the "Chờ duyệt" tab: still pending
 * approval (e.g. a lesson file placed on disk by hand, registered
 * "pending" by the store sync) OR an expired lesson awaiting re-approval
 * (`expired: true`, effective `approval_status: "expired"` — past its TTL
 * by `approved_at`, out of the tree until re-approved). Carries its text
 * so the tab renders it without a second read.
 */
export type PendingFile = {
  id: number
  /** Tree-relative path ("Bài học/<repo>/<file>.md"). */
  path: string
  rel_path: string
  /** "knowledge" | "lesson". */
  tier: string
  repo?: string | null
  topic?: string | null
  approval_status: string
  /** True when the file is an expired lesson awaiting re-approval. */
  expired?: boolean
  /** Approval timestamp (epoch seconds) — the TTL anchor; null if never approved. */
  approved_at?: number | null
  embedding_status?: string
  chunk_count?: number
  updated_at?: string
  name: string
  text: string
}

export type PendingQueue = {
  lessons: PendingLesson[]
  groups: BackendPendingGroup[]
  files: PendingFile[]
}

const EMPTY_QUEUE: PendingQueue = { lessons: [], groups: [], files: [] }

/**
 * GET /api/knowledge-tree/lessons/pending — the whole pending queue:
 * lessons (flat, queue order), their repo groups, and pending files.
 * The groups come from the back end (one grouping source); the page only
 * sorts them for display.
 */
export async function loadPendingQueue(): Promise<PendingQueue> {
  const data = await get<Partial<PendingQueue>>('/api/knowledge-tree/lessons/pending')
  return {
    lessons: data.lessons ?? [],
    groups: data.groups ?? [],
    files: data.files ?? [],
  }
}

export type KnowledgePageData = {
  tree: TreeNode
  pending: PendingLesson[]
  pendingGroups: BackendPendingGroup[]
  pendingFiles: PendingFile[]
  /**
   * Why the pending queue failed to load, when it did. The queue fields
   * are empty in that case, but the page must show the load error — an
   * empty-looking queue after a failed fetch would be a false "nothing
   * pending". Absent when the queue loaded.
   */
  pendingError?: string
}

/**
 * Everything the page needs, from the tree router. A tree failure rejects
 * (the page shows its load error, never an empty tree). A pending-queue
 * failure does not reject — the tree still renders — but it is carried in
 * `pendingError` so the "Chờ duyệt" tab shows the error with a retry
 * instead of pretending the queue is empty.
 */
export async function loadKnowledgePage(): Promise<KnowledgePageData> {
  const [tree, queue] = await Promise.all([
    loadKnowledgeTree(),
    loadPendingQueue().then(
      (loaded) => ({ queue: loaded, pendingError: undefined as string | undefined }),
      (e: unknown) => ({
        queue: EMPTY_QUEUE,
        pendingError: e instanceof Error ? e.message : String(e),
      }),
    ),
  ])
  return {
    tree,
    pending: queue.queue.lessons,
    pendingGroups: queue.queue.groups,
    pendingFiles: queue.queue.files,
    pendingError: queue.pendingError,
  }
}

/** Short repo name for a lesson leaf: the path's base name, else "Default". Pure; lives in KnowledgePending. */
export { repoNameFor } from './KnowledgePending'

/** Short label for a lesson leaf in the tree (the lesson's own text, truncated). */
export function lessonDisplayName(lesson: { text: string }): string {
  const text = lesson.text.trim()
  return text.length > 64 ? `${text.slice(0, 64)}…` : text || translate('knowledge.lesson-empty')
}

/** Breadcrumb tail for a pending lesson: its text (truncated). */
export function lessonCrumb(pending: PendingLesson): string {
  return lessonDisplayName(pending)
}

// ---------------------------------------------------------------------- read
/** GET /api/knowledge-tree/files/<rel> — one .md file's text. */
export function getTreeFileText(rel: string): Promise<string> {
  return get<string>(`/api/knowledge-tree/files/${encodeURI(rel)}`)
}

// ---------------------------------------------------------------------- edit
/**
 * PUT /api/knowledge-tree/files/<rel> — edit a file's Markdown in place
 * (the router's real file endpoint; the store re-chunks it at once).
 */
export function saveTreeFile(
  rel: string,
  content: string,
): Promise<{ ok: boolean; path: string; chunk_count: number }> {
  return put<{ ok: boolean; path: string; chunk_count: number }>(
    `/api/knowledge-tree/files/${encodeURI(rel)}`,
    { content },
  )
}

// -------------------------------------------------------------------- upload
export type UploadResult = {
  filename: string
  ok: boolean
  doc_id?: string
  status?: string
  files?: string[]
  error?: string
  note?: string
}

export type UploadReport = { results: UploadResult[] }

/**
 * Upload many files at once through POST /api/knowledge-tree/upload (one
 * multipart call for all files; the server converts + splits each one into
 * many .md files). A file that fails never blocks the rest. The CSRF token
 * comes from the signed-in session (see store.ts), like api.ts's own
 * FormData upload does.
 */
export async function uploadTreeFiles(files: File[]): Promise<UploadReport> {
  for (const file of files) {
    const lower = file.name.toLowerCase()
    if (!ALLOWED_EXTS.some((ext) => lower.endsWith(ext))) {
      throw new Error(translate('knowledge.err-format', { exts: ALLOWED_EXTS.join(', ') }))
    }
    if (file.size > MAX_FILE_BYTES) throw new Error(translate('knowledge.err-too-big-file'))
  }
  const form = new FormData()
  for (const file of files) form.append('files', file, file.name)
  const res = await fetch('/api/knowledge-tree/upload', {
    method: 'POST',
    headers: { 'X-CSRF-Token': useKite.getState().me?.csrf ?? '' },
    body: form,
    credentials: 'same-origin',
  })
  if (res.status === 401) throw new ApiError(401, translate('knowledge.err-unauthorized'))
  const data: unknown = await res.json().catch(() => null)
  if (!res.ok) {
    const msg =
      data && typeof data === 'object' && typeof (data as Record<string, unknown>).detail === 'string'
        ? ((data as Record<string, unknown>).detail as string)
        : `HTTP ${res.status}`
    throw new ApiError(res.status, msg, data)
  }
  return data as UploadReport
}

// ------------------------------------------------------- approve / reject
/**
 * PUT /api/knowledge-tree/lessons/{entry_id} {text} — save an edited draft
 * of a pending lesson. The back end rewrites the queue entry (text folded
 * to one line, capped like a proposed lesson) and returns the updated
 * entry; a later approve writes this text, not the queued original.
 */
export async function savePendingLessonDraft(id: string, text: string): Promise<PendingLesson> {
  const data = await put<{ ok: boolean; lesson: PendingLesson }>(
    `/api/knowledge-tree/lessons/${encodeURIComponent(id)}`,
    { text },
  )
  return data.lesson
}

/**
 * POST /api/knowledge-tree/lessons/{entry_id}/approve — returns
 * {approved, file, ...}. With `text`, the edited draft is saved first and
 * the approval writes it in the same call.
 */
export function approveLesson(
  id: string,
  text?: string,
): Promise<{ approved: boolean; file: string; [key: string]: unknown }> {
  return post<{ approved: boolean; file: string; [key: string]: unknown }>(
    `/api/knowledge-tree/lessons/${encodeURIComponent(id)}/approve`,
    text === undefined ? {} : { text },
  )
}

/** POST /api/knowledge-tree/lessons/{entry_id}/reject. */
export function rejectLesson(id: string): Promise<{ approved: boolean; [key: string]: unknown }> {
  return post<{ approved: boolean; [key: string]: unknown }>(
    `/api/knowledge-tree/lessons/${encodeURIComponent(id)}/reject`,
  )
}

/**
 * POST /api/knowledge-tree/files/{rel}/approve — a pending file joins the
 * approved tree. Returns {ok, file} with the file's new view.
 */
export function approvePendingFile(
  rel: string,
): Promise<{ ok: boolean; file: PendingFile & { approval_status: string } }> {
  return post(`/api/knowledge-tree/files/${encodeURI(rel)}/approve`)
}

/** POST /api/knowledge-tree/files/{rel}/reject — the file leaves both tabs. */
export function rejectPendingFile(
  rel: string,
): Promise<{ ok: boolean; file: PendingFile & { approval_status: string } }> {
  return post(`/api/knowledge-tree/files/${encodeURI(rel)}/reject`)
}
