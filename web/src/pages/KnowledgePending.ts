// Pure helpers for the Knowledge page's pending tab (lane K, WAVE 3.5).
//
// This module deliberately has NO runtime imports: the grouping/filtering
// below is the behaviour the tab-switch test locks, and it must stay runnable
// both in the browser bundle and under plain Node (`node --test`, which has
// no bundler to resolve extensionless imports). Only `import type` is used.
//
// Design (Thuận, 30/11): one separate frame for pending lessons, with two
// pill tabs at its top — "Kiến thức" (the approved tree) and "Chờ duyệt"
// (only unapproved lessons, grouped by repo inside that tree). The count
// badge on the "Chờ duyệt" tab is the real pending-list length, rendered by
// the component from `loadKnowledgePage()` — never invented here.

import type { PendingLesson } from './Knowledge.api'

/** Short repo name for a lesson leaf: the path's base name, else "Default". */
export function repoNameFor(repo: string): string {
  if (!repo) return 'Default'
  const base = repo.replace(/\/+$/, '').split('/').pop() || ''
  return base || 'Default'
}

/** Diacritic-insensitive lowercase, so "mat khau" matches "mật khẩu". */
export function foldSearch(s: string): string {
  return s
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/đ/g, 'd') // NFD leaves đ intact (it is its own letter, not d + mark)
}

export type PendingRepoGroup = {
  /** The lesson's repo as stored ("" for a global entry). */
  repo: string
  /** Short display name: the repo path's base name, else "Default". */
  repoName: string
  lessons: PendingLesson[]
}

/**
 * Group pending lessons by their exact repo string, groups sorted by display
 * name; lessons keep their queue order inside a group. An empty list gives
 * no groups (the tab then shows "Chưa có bài chờ duyệt.").
 */
export function groupPendingByRepo(pending: PendingLesson[]): PendingRepoGroup[] {
  const byRepo = new Map<string, PendingLesson[]>()
  for (const lesson of pending) {
    const list = byRepo.get(lesson.repo)
    if (list) list.push(lesson)
    else byRepo.set(lesson.repo, [lesson])
  }
  return [...byRepo.entries()]
    .map(([repo, lessons]) => ({ repo, repoName: repoNameFor(repo), lessons }))
    .sort((a, b) => a.repoName.localeCompare(b.repoName, 'vi'))
}

/**
 * Filter pending groups by a search query (diacritic-insensitive, like the
 * tree search): a lesson matches on its text or its repo's display name.
 * Groups with no matching lesson are dropped; an empty query keeps all
 * groups untouched.
 */
export function filterPendingGroups(
  groups: PendingRepoGroup[],
  query: string,
): PendingRepoGroup[] {
  const q = foldSearch(query.trim())
  if (!q) return groups
  const out: PendingRepoGroup[] = []
  for (const group of groups) {
    const repoHit = foldSearch(group.repoName).includes(q)
    const lessons = repoHit
      ? group.lessons
      : group.lessons.filter((p) => foldSearch(p.text).includes(q))
    if (lessons.length > 0) out.push({ ...group, lessons })
  }
  return out
}
