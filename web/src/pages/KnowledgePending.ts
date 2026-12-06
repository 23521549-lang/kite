// Pure helpers for the Knowledge page's pending tab (lane K, WAVE 3.5).
//
// This module deliberately has NO runtime imports: the grouping/filtering
// below is the behaviour the pending-tab tests lock, and it must stay
// runnable both in the browser bundle and under plain Node (`node --test`,
// which has no bundler to resolve extensionless imports). Only
// `import type` is used.
//
// Design (Thuận's decision, 02/12/2026 — restoring the 30/11 design):
// TWO pill tabs in one frame. Tab "Kiến thức" renders the approved tree
// only; tab "Chờ duyệt" renders the pending queue: lessons grouped by
// repo (the back end groups them — `groups` in the pending response; this
// module only adapts and sorts them for display) plus tree files still
// pending approval, grouped by their tree folder. Approving a lesson or
// a file moves it out of the pending tab into the knowledge tree; the
// page then refreshes both tabs. The single-tree design that injected
// pending lessons into the approved tree with a yellow badge (lane
// kien-thuc-vis, REDO-100) was removed by this decision.

import type { BackendPendingGroup, PendingFile, PendingLesson } from './Knowledge.api'

/** Short repo name for a lesson leaf: the path's base name, else "Default". */
export function repoNameFor(repo: string): string {
  if (!repo) return 'Default'
  const base = repo.replace(/\/+$/, '').split('/').pop() || ''
  return base || 'Default'
}

/**
 * Search normalisation shared by both tabs: diacritic-insensitive
 * lowercase ("mat khau" matches "mật khẩu", đ folded to d), with runs of
 * whitespace and of the slug separators `-`/`_` collapsed to one space,
 * so "luon  chay" matches "Luôn chạy" and "huong dan" matches the slug
 * "huong-dan" (the tree search normalises separators the same way).
 */
export function foldSearch(s: string): string {
  return s
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/đ/g, 'd') // NFD leaves đ intact (it is its own letter, not d + mark)
    .replace(/[-_]+/g, ' ')
    .replace(/\s+/g, ' ')
}

export type PendingRepoGroup = {
  /** The lessons' repo as stored ("" for a global entry). */
  repo: string
  /** Slug-hash of the repo from the back end ("" for a global entry). */
  repoKey: string
  /** Short display name: the repo path's base name, else "Default". */
  repoName: string
  lessons: PendingLesson[]
}

/** The page's two pill tabs: the approved tree, or the pending queue. */
export type KnowledgeTab = 'knowledge' | 'pending'

/** What the "Chờ duyệt" tab body shows for the current load/search state. */
export type PendingTabView = 'error' | 'empty' | 'no-match' | 'list'

/**
 * Decide the pending tab's body state. A failed pending fetch is its own
 * state — never the empty state: "Chưa có mục nào chờ duyệt." after a 500
 * would claim the queue is empty when it merely failed to load (the
 * sync-race bug hid real pending lessons exactly that way). The error
 * state wins over every count, so a stale count from a failed load can
 * never render as a truthful empty queue.
 */
export function pendingTabView(
  pendingError: string | null | undefined,
  pendingCount: number,
  shownCount: number,
): PendingTabView {
  if (pendingError) return 'error'
  if (pendingCount === 0) return 'empty'
  if (shownCount === 0) return 'no-match'
  return 'list'
}

/**
 * Which tab a URL opens. `parts` is the route below `/knowledge`:
 * `pending` (with or without an item id) opens the "Chờ duyệt" tab, so
 * `/knowledge/pending/<id>` deep-links to that item in its tab; a
 * `file/<path>` link and the bare `/knowledge` open the "Kiến thức" tab.
 */
export function tabForParts(parts: string[]): KnowledgeTab {
  return parts[0] === 'pending' ? 'pending' : 'knowledge'
}

/**
 * Adapt the back end's pending groups for display: add the short repo
 * name and sort by it (Vietnamese order, repo string as the tie-break so
 * two repos sharing a short name keep a stable order). Lessons keep
 * their queue order inside a group. Grouping itself is the back end's —
 * the page does not regroup client-side.
 */
export function adaptPendingGroups(groups: BackendPendingGroup[]): PendingRepoGroup[] {
  return groups
    .map((g) => ({
      repo: g.repo,
      repoKey: g.repo_key,
      repoName: repoNameFor(g.repo),
      lessons: g.lessons,
    }))
    .sort((a, b) => a.repoName.localeCompare(b.repoName, 'vi') || a.repo.localeCompare(b.repo))
}

/**
 * Full-path sublabels for groups whose short repo name is shared by
 * another group ("/a/repo-x" vs "/b/repo-x" both read "repo-x"): the
 * sublabel is the full repo path, so the two group titles stay
 * distinguishable. Groups with a unique short name get no sublabel.
 */
export function pendingGroupSublabels(groups: PendingRepoGroup[]): Map<string, string> {
  const counts = new Map<string, number>()
  for (const g of groups) counts.set(g.repoName, (counts.get(g.repoName) ?? 0) + 1)
  const out = new Map<string, string>()
  for (const g of groups) {
    if ((counts.get(g.repoName) ?? 0) > 1) out.set(g.repo, g.repo || 'Default')
  }
  return out
}

/**
 * Filter pending groups by a search query (diacritic-insensitive, like the
 * tree search): a lesson matches on its text, its task id, or its repo
 * (short name or full path). Groups with no matching lesson are dropped;
 * an empty query keeps all groups untouched.
 */
export function filterPendingGroups(
  groups: PendingRepoGroup[],
  query: string,
): PendingRepoGroup[] {
  // Trim after folding: a query of only separators/whitespace folds to
  // spaces and counts as no query.
  const q = foldSearch(query).trim()
  if (!q) return groups
  const out: PendingRepoGroup[] = []
  for (const group of groups) {
    const repoHit =
      foldSearch(group.repoName).includes(q) || foldSearch(group.repo).includes(q)
    const lessons = repoHit
      ? group.lessons
      : group.lessons.filter(
          (p) => foldSearch(p.text).includes(q) || foldSearch(p.task_id ?? '').includes(q),
        )
    if (lessons.length > 0) out.push({ ...group, lessons })
  }
  return out
}

// ---------------------------------------------------------- pending files

export type PendingFileGroup = {
  /** Tree folder holding the files ("Bài học/<repo>", "Kiến thức/<topic>"). */
  dir: string
  /** Folder display name: the dir's last segment. */
  label: string
  /** Tree branch: the dir's first segment ("Kiến thức" / "Bài học"). */
  branch: string
  files: PendingFile[]
}

/**
 * Group pending files by their tree folder, groups sorted by folder name
 * (Vietnamese order, dir as tie-break); files keep the back end's order
 * inside a group.
 */
export function groupPendingFiles(files: PendingFile[]): PendingFileGroup[] {
  const byDir = new Map<string, PendingFile[]>()
  for (const file of files) {
    const rel = file.rel_path || file.path
    const dir = rel.includes('/') ? rel.slice(0, rel.lastIndexOf('/')) : ''
    const list = byDir.get(dir)
    if (list) list.push(file)
    else byDir.set(dir, [file])
  }
  return [...byDir.entries()]
    .map(([dir, groupFiles]) => {
      const segments = dir.split('/').filter(Boolean)
      return {
        dir,
        label: segments[segments.length - 1] ?? dir,
        branch: segments[0] ?? '',
        files: groupFiles,
      }
    })
    .sort((a, b) => a.label.localeCompare(b.label, 'vi') || a.dir.localeCompare(b.dir))
}

/**
 * Whether a pending-tab file is an expired lesson awaiting re-approval
 * (as opposed to a newly pending file): the back end flags it with
 * `expired: true` and effective `approval_status: "expired"`. Either
 * signal counts, so older payloads without the flag still read right.
 */
export function isExpiredPendingFile(file: PendingFile): boolean {
  return file.expired === true || file.approval_status === 'expired'
}

/** Search words an expired file answers to ("het han" / "duyet lai"). */
const EXPIRED_SEARCH_WORDS = 'hết hạn duyệt lại'

/**
 * Filter pending-file groups by a search query (diacritic-insensitive):
 * a file matches on its name, its text, or its folder (label or full
 * dir); an expired file also matches its "Hết hạn — duyệt lại" label.
 * Groups with no matching file are dropped; an empty query keeps all
 * groups untouched.
 */
export function filterPendingFileGroups(
  groups: PendingFileGroup[],
  query: string,
): PendingFileGroup[] {
  const q = foldSearch(query).trim()
  if (!q) return groups
  const out: PendingFileGroup[] = []
  for (const group of groups) {
    const dirHit = foldSearch(group.label).includes(q) || foldSearch(group.dir).includes(q)
    const files = dirHit
      ? group.files
      : group.files.filter(
          (f) =>
            foldSearch(f.name).includes(q) ||
            foldSearch(f.text).includes(q) ||
            (isExpiredPendingFile(f) && foldSearch(EXPIRED_SEARCH_WORDS).includes(q)),
        )
    if (files.length > 0) out.push({ ...group, files })
  }
  return out
}

// ------------------------------------------------------- pending selection

/** One selectable item in the "Chờ duyệt" tab: a lesson or a file. */
export type PendingSelection =
  | { kind: 'lesson'; id: string }
  | { kind: 'file'; path: string }

/** URL of a pending lesson: /knowledge/pending/<id>. */
export function pendingLessonUrl(id: string): string {
  return `/knowledge/pending/${encodeURIComponent(id)}`
}

/** URL of a pending file: /knowledge/pending/file/<rel-path>. */
export function pendingFileUrl(rel: string): string {
  return `/knowledge/pending/file/${encodeURIComponent(rel)}`
}

/** URL of any pending selection. */
export function pendingSelectionUrl(sel: PendingSelection): string {
  return sel.kind === 'lesson' ? pendingLessonUrl(sel.id) : pendingFileUrl(sel.path)
}

/** Stable key for a pending selection (row keys, last-selection memory). */
export function pendingSelectionKey(sel: PendingSelection): string {
  return sel.kind === 'lesson' ? `lesson:${sel.id}` : `file:${sel.path}`
}

/**
 * The pending selection a URL names, or null. `parts` is the route below
 * `/knowledge`: `pending/<id>` is a lesson, `pending/file/<rel>` a file.
 * A malformed escape gives null instead of throwing.
 */
export function parsePendingSelection(parts: string[]): PendingSelection | null {
  if (parts[0] !== 'pending' || !parts[1]) return null
  try {
    if (parts[1] === 'file') {
      return parts[2] ? { kind: 'file', path: decodeURIComponent(parts[2]) } : null
    }
    return { kind: 'lesson', id: decodeURIComponent(parts[1]) }
  } catch {
    return null
  }
}

// ---------------------------------------------------------- embedding label

/** Display kind for a file's embedding status; null hides the label. */
export type EmbeddingKind = 'embedded' | 'not-embedded' | 'stale' | 'failed'

/**
 * Map the store's raw embedding status to a display kind, so the reader
 * shows a Vietnamese label instead of "not_embedded". An unknown or
 * missing status gives null (the reader then omits the label).
 */
export function embeddingKind(status?: string): EmbeddingKind | null {
  if (status === 'embedded') return 'embedded'
  if (status === 'not_embedded') return 'not-embedded'
  if (status === 'stale') return 'stale'
  if (status === 'failed') return 'failed'
  return null
}
