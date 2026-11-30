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
// - GET /api/knowledge-tree/lessons/pending — pending lessons (memory.py queue)
// - GET /api/knowledge-tree/lessons — approved lessons grouped by repo
// - POST /api/knowledge-tree/lessons/{entry_id}/approve|reject
// - GET /api/knowledge-tree/search?q= — keyword search over approved chunks
// - GET /api/knowledge-tree/chunks[?file=] — the chunk store
// Retrieval is keyword-over-chunks, NOT vector retrieval (there is no vector
// DB in this repo). The old endpoints (GET/POST/DELETE /api/knowledge,
// /api/repos/memory/*) are NOT used by this page anymore, and the
// never-existing PUT /api/knowledge/{doc_id}/markdown was never created —
// editing goes through PUT /api/knowledge-tree/files/... instead.

import { ApiError, get, post, put } from '../api'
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
  return get<TreeNode>('/api/knowledge-tree')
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

export type ApprovedLessonRepo = {
  repo: string
  repo_key: string
  lessons: string[]
  files: string[]
}

/** GET /api/knowledge-tree/lessons/pending — pending lessons only. */
export async function listPendingLessons(): Promise<PendingLesson[]> {
  const data = await get<{ lessons: PendingLesson[] }>('/api/knowledge-tree/lessons/pending')
  return data.lessons ?? []
}

/** GET /api/knowledge-tree/lessons — approved lessons grouped by repo. */
export async function listApprovedLessonRepos(): Promise<ApprovedLessonRepo[]> {
  const data = await get<{ repos: ApprovedLessonRepo[] }>('/api/knowledge-tree/lessons')
  return data.repos ?? []
}

export type KnowledgePageData = {
  tree: TreeNode
  pending: PendingLesson[]
  approvedRepos: ApprovedLessonRepo[]
}

/** Everything the page needs, from the tree router. */
export async function loadKnowledgePage(): Promise<KnowledgePageData> {
  const [tree, pending, approvedRepos] = await Promise.all([
    loadKnowledgeTree(),
    listPendingLessons().catch((): PendingLesson[] => []),
    listApprovedLessonRepos().catch((): ApprovedLessonRepo[] => []),
  ])
  return { tree, pending, approvedRepos }
}

/** Short repo name for a lesson leaf: the path's base name, else "Default". Pure; lives in KnowledgePending. */
export { repoNameFor } from './KnowledgePending'

/** Short label for a lesson leaf in the tree (the lesson's own text, truncated). */
export function lessonDisplayName(lesson: { text: string }): string {
  const text = lesson.text.trim()
  return text.length > 64 ? `${text.slice(0, 64)}…` : text || '(bài học trống)'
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
      throw new Error(`định dạng không được nhận — chỉ nhận ${ALLOWED_EXTS.join(', ')}`)
    }
    if (file.size > MAX_FILE_BYTES) throw new Error('file quá 20 MB — Kite chỉ nhận file tối đa 20 MB')
  }
  const form = new FormData()
  for (const file of files) form.append('files', file, file.name)
  const res = await fetch('/api/knowledge-tree/upload', {
    method: 'POST',
    headers: { 'X-CSRF-Token': useKite.getState().me?.csrf ?? '' },
    body: form,
    credentials: 'same-origin',
  })
  if (res.status === 401) throw new ApiError(401, 'Chưa đăng nhập')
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
/** POST /api/knowledge-tree/lessons/{entry_id}/approve — returns {approved, file, ...}. */
export function approveLesson(
  id: string,
): Promise<{ approved: boolean; file: string; [key: string]: unknown }> {
  return post<{ approved: boolean; file: string; [key: string]: unknown }>(
    `/api/knowledge-tree/lessons/${encodeURIComponent(id)}/approve`,
  )
}

/** POST /api/knowledge-tree/lessons/{entry_id}/reject. */
export function rejectLesson(id: string): Promise<{ approved: boolean; [key: string]: unknown }> {
  return post<{ approved: boolean; [key: string]: unknown }>(
    `/api/knowledge-tree/lessons/${encodeURIComponent(id)}/reject`,
  )
}
