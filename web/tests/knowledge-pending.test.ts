// Pure-helper tests for the Knowledge page's pending tab (lane K, WAVE 3.5).
//
// Run: `node --test web/tests/knowledge-pending.test.ts` from the worktree
// root (Node >= 22; no deps, no build step — the helpers import nothing at
// runtime, so Node's native type-stripping can import the .ts source
// directly; note the explicit `.ts` extensions on the imports below).
//
// NOT under web/src: tsconfig only includes src and there is no @types/node,
// so `node:test` types would break `npm run check`.
//
// These tests lock the grouping the "Chờ duyệt" tab renders: pending lessons
// grouped by repo, diacritic-insensitive search inside the tab. The full
// tab-switch behaviour (click tab -> see the other tree; approve -> the
// lesson leaves the pending tree and appears in the knowledge tree under its
// repo) is locked by the Playwright test in
// tests/poc/kaggle_worker/test_knowledge_page_e2e.py.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  filterPendingGroups,
  foldSearch,
  groupPendingByRepo,
  repoNameFor,
} from '../src/pages/KnowledgePending.ts'
import type { PendingLesson } from '../src/pages/Knowledge.api.ts'

function lesson(id: string, repo: string, text: string): PendingLesson {
  return { id, repo, task_id: `task-${id}`, text }
}

describe('repoNameFor', () => {
  it('takes the path base name, Default for a global entry', () => {
    assert.equal(repoNameFor('/tmp/x/repo-a'), 'repo-a')
    assert.equal(repoNameFor('/tmp/x/repo-a/'), 'repo-a')
    assert.equal(repoNameFor(''), 'Default')
    assert.equal(repoNameFor('/'), 'Default')
  })
})

describe('foldSearch', () => {
  it('is diacritic-insensitive, including đ', () => {
    assert.equal(foldSearch('Mật khẩu'), 'mat khau')
    assert.equal(foldSearch('Đổi mới'), 'doi moi')
    assert.equal(foldSearch('Luôn chạy TEST'), 'luon chay test')
  })
})

describe('groupPendingByRepo', () => {
  it('groups by exact repo, sorted by display name, queue order kept', () => {
    const groups = groupPendingByRepo([
      lesson('3', '/tmp/x/repo-b', 'Bài ở repo-b'),
      lesson('1', '/tmp/x/repo-a', 'Bài một ở repo-a'),
      lesson('2', '/tmp/x/repo-a', 'Bài hai ở repo-a'),
    ])
    assert.deepEqual(
      groups.map((g) => ({ repo: g.repo, repoName: g.repoName, ids: g.lessons.map((p) => p.id) })),
      [
        { repo: '/tmp/x/repo-a', repoName: 'repo-a', ids: ['1', '2'] },
        { repo: '/tmp/x/repo-b', repoName: 'repo-b', ids: ['3'] },
      ],
    )
  })

  it('puts global lessons under Default and returns [] for no pending', () => {
    const groups = groupPendingByRepo([lesson('1', '', 'Bài chung')])
    assert.equal(groups.length, 1)
    assert.equal(groups[0].repoName, 'Default')
    assert.deepEqual(groupPendingByRepo([]), [])
  })

  it('does not merge two different repos that share a base name', () => {
    const groups = groupPendingByRepo([
      lesson('1', '/a/repo-x', 'Bài một'),
      lesson('2', '/b/repo-x', 'Bài hai'),
    ])
    assert.equal(groups.length, 2)
    assert.deepEqual(
      groups.map((g) => g.lessons.map((p) => p.id)),
      [['1'], ['2']],
    )
  })
})

describe('filterPendingGroups', () => {
  const groups = groupPendingByRepo([
    lesson('1', '/tmp/x/repo-a', 'Luôn chạy test trước khi báo xong'),
    lesson('2', '/tmp/x/repo-a', 'Bài học sẽ bị từ chối'),
    lesson('3', '/tmp/x/repo-b', 'Kiểm tra lại số liệu trước khi gửi báo cáo'),
  ])

  it('matches lesson text without diacritics and drops empty groups', () => {
    const out = filterPendingGroups(groups, 'luon chay test')
    assert.equal(out.length, 1)
    assert.equal(out[0].repoName, 'repo-a')
    assert.deepEqual(
      out[0].lessons.map((p) => p.id),
      ['1'],
    )
  })

  it('matches on the repo display name', () => {
    const out = filterPendingGroups(groups, 'repo-b')
    assert.equal(out.length, 1)
    assert.equal(out[0].repoName, 'repo-b')
    assert.equal(out[0].lessons.length, 1)
  })

  it('empty query keeps every group untouched, no match gives []', () => {
    assert.deepEqual(filterPendingGroups(groups, ''), groups)
    assert.deepEqual(filterPendingGroups(groups, '   '), groups)
    assert.deepEqual(filterPendingGroups(groups, 'khong-co-tu-nay'), [])
  })
})
