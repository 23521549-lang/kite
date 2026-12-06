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
// These tests lock what the "Chờ duyệt" tab renders from the back end's
// pending payload: lesson groups adapted + sorted for display (grouping
// itself is the back end's), pending files grouped by tree folder,
// diacritic-insensitive search inside the tab, pending deep-link parsing,
// and the embedding-status labels. The full two-tab behaviour in a real
// browser — exactly two pill tabs with live counts, the knowledge tab
// holding only approved files, per-tab search, approve/reject moving
// items between tabs (including edit-then-approve writing the edited
// text), tab switching keeping each tab's selection, pending/file deep
// links opening the right tab with the selected row revealed, and
// arrow-key tab navigation — is locked by the Playwright e2e in
// tests/poc/kaggle_worker/test_knowledge_page_e2e.py (rewritten for the
// 2-tab design by lane k1-test-e2e).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  adaptPendingGroups,
  embeddingKind,
  filterPendingFileGroups,
  filterPendingGroups,
  foldSearch,
  groupPendingFiles,
  isExpiredPendingFile,
  parsePendingSelection,
  pendingFileUrl,
  pendingGroupSublabels,
  pendingLessonUrl,
  pendingTabView,
  pendingSelectionKey,
  pendingSelectionUrl,
  repoNameFor,
  tabForParts,
} from '../src/pages/KnowledgePending.ts'
import type { BackendPendingGroup, PendingFile, PendingLesson } from '../src/pages/Knowledge.api.ts'

function lesson(id: string, repo: string, text: string): PendingLesson {
  return { id, repo, task_id: `task-${id}`, text }
}

function beGroup(repo: string, lessons: PendingLesson[]): BackendPendingGroup {
  return { repo, repo_key: repo ? `key-${repoNameFor(repo)}` : '', lessons }
}

function pendingFile(rel: string, text: string): PendingFile {
  return {
    id: 1,
    path: rel,
    rel_path: rel,
    tier: rel.startsWith('Bài học') ? 'lesson' : 'knowledge',
    approval_status: 'pending',
    name: rel.split('/').pop() ?? rel,
    text,
  }
}

describe('tabForParts', () => {
  it('opens the pending tab for pending links, with or without an id', () => {
    assert.equal(tabForParts(['pending', 'abc-123']), 'pending')
    assert.equal(tabForParts(['pending', 'file', 'Bài học%2Frepo-x%2Fa.md']), 'pending')
    assert.equal(tabForParts(['pending']), 'pending')
  })

  it('opens the knowledge tab for file links and the bare page', () => {
    assert.equal(tabForParts(['file', 'Kiến thức/huong-dan/huong-dan.md']), 'knowledge')
    assert.equal(tabForParts([]), 'knowledge')
    assert.equal(tabForParts(['doc', 'old-link']), 'knowledge')
  })
})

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

describe('adaptPendingGroups', () => {
  it('adds display names and sorts by them, queue order kept', () => {
    const groups = adaptPendingGroups([
      beGroup('/tmp/x/repo-b', [lesson('3', '/tmp/x/repo-b', 'Bài ở repo-b')]),
      beGroup('/tmp/x/repo-a', [
        lesson('1', '/tmp/x/repo-a', 'Bài một ở repo-a'),
        lesson('2', '/tmp/x/repo-a', 'Bài hai ở repo-a'),
      ]),
    ])
    assert.deepEqual(
      groups.map((g) => ({ repo: g.repo, repoName: g.repoName, ids: g.lessons.map((p) => p.id) })),
      [
        { repo: '/tmp/x/repo-a', repoName: 'repo-a', ids: ['1', '2'] },
        { repo: '/tmp/x/repo-b', repoName: 'repo-b', ids: ['3'] },
      ],
    )
  })

  it('keeps the global group as Default and returns [] for no groups', () => {
    const groups = adaptPendingGroups([beGroup('', [lesson('1', '', 'Bài chung')])])
    assert.equal(groups.length, 1)
    assert.equal(groups[0].repoName, 'Default')
    assert.deepEqual(adaptPendingGroups([]), [])
  })

  it('keeps two different repos that share a base name apart, ordered by path', () => {
    const groups = adaptPendingGroups([
      beGroup('/b/repo-x', [lesson('2', '/b/repo-x', 'Bài hai')]),
      beGroup('/a/repo-x', [lesson('1', '/a/repo-x', 'Bài một')]),
    ])
    assert.deepEqual(
      groups.map((g) => g.repo),
      ['/a/repo-x', '/b/repo-x'],
    )
  })
})

describe('pendingGroupSublabels', () => {
  it('gives the full path only to groups whose short name is shared', () => {
    const groups = adaptPendingGroups([
      beGroup('/a/repo-x', [lesson('1', '/a/repo-x', 'Bài một')]),
      beGroup('/b/repo-x', [lesson('2', '/b/repo-x', 'Bài hai')]),
      beGroup('/c/repo-y', [lesson('3', '/c/repo-y', 'Bài ba')]),
    ])
    const sublabels = pendingGroupSublabels(groups)
    assert.equal(sublabels.get('/a/repo-x'), '/a/repo-x')
    assert.equal(sublabels.get('/b/repo-x'), '/b/repo-x')
    assert.equal(sublabels.has('/c/repo-y'), false)
  })
})

describe('filterPendingGroups', () => {
  const groups = adaptPendingGroups([
    beGroup('/tmp/x/repo-a', [
      lesson('1', '/tmp/x/repo-a', 'Luôn chạy test trước khi báo xong'),
      lesson('2', '/tmp/x/repo-a', 'Bài học sẽ bị từ chối'),
    ]),
    beGroup('/tmp/x/repo-b', [lesson('3', '/tmp/x/repo-b', 'Kiểm tra lại số liệu trước khi gửi báo cáo')]),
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

  it('matches on the repo display name, the full repo path, and the task id', () => {
    const byName = filterPendingGroups(groups, 'repo-b')
    assert.equal(byName.length, 1)
    assert.equal(byName[0].lessons.length, 1)
    const byPath = filterPendingGroups(groups, '/tmp/x/repo-a')
    assert.equal(byPath.length, 1)
    assert.equal(byPath[0].lessons.length, 2)
    const byTask = filterPendingGroups(groups, 'task-3')
    assert.deepEqual(
      byTask.map((g) => g.lessons.map((p) => p.id)),
      [['3']],
    )
  })

  it('empty query keeps every group untouched, no match gives []', () => {
    assert.deepEqual(filterPendingGroups(groups, ''), groups)
    assert.deepEqual(filterPendingGroups(groups, '   '), groups)
    assert.deepEqual(filterPendingGroups(groups, 'khong-co-tu-nay'), [])
  })
})

describe('groupPendingFiles', () => {
  it('groups by tree folder, sorted by folder name, order kept', () => {
    const groups = groupPendingFiles([
      pendingFile('Bài học/repo-b/bai-b.md', 'Bài b'),
      pendingFile('Bài học/repo-a/bai-1.md', 'Bài một'),
      pendingFile('Bài học/repo-a/bai-2.md', 'Bài hai'),
      pendingFile('Kiến thức/huong-dan/tai-lieu.md', 'Tài liệu'),
    ])
    assert.deepEqual(
      groups.map((g) => ({ dir: g.dir, label: g.label, branch: g.branch, names: g.files.map((f) => f.name) })),
      [
        { dir: 'Kiến thức/huong-dan', label: 'huong-dan', branch: 'Kiến thức', names: ['tai-lieu.md'] },
        { dir: 'Bài học/repo-a', label: 'repo-a', branch: 'Bài học', names: ['bai-1.md', 'bai-2.md'] },
        { dir: 'Bài học/repo-b', label: 'repo-b', branch: 'Bài học', names: ['bai-b.md'] },
      ],
    )
    assert.deepEqual(groupPendingFiles([]), [])
  })
})

describe('filterPendingFileGroups', () => {
  const groups = groupPendingFiles([
    pendingFile('Bài học/repo-a/bai-dat-tay.md', 'Nội dung đặt tay zebra-tay-dat'),
    pendingFile('Bài học/repo-b/bai-khac.md', 'Nội dung khác'),
  ])

  it('matches file text and file name without diacritics', () => {
    const byText = filterPendingFileGroups(groups, 'zebra-tay-dat')
    assert.deepEqual(
      byText.map((g) => g.files.map((f) => f.name)),
      [['bai-dat-tay.md']],
    )
    const byName = filterPendingFileGroups(groups, 'bai-khac')
    assert.deepEqual(
      byName.map((g) => g.files.map((f) => f.name)),
      [['bai-khac.md']],
    )
  })

  it('matches on the folder and keeps every file in it', () => {
    const out = filterPendingFileGroups(groups, 'repo-a')
    assert.equal(out.length, 1)
    assert.equal(out[0].files.length, 1)
  })

  it('empty query keeps every group untouched, no match gives []', () => {
    assert.deepEqual(filterPendingFileGroups(groups, ''), groups)
    assert.deepEqual(filterPendingFileGroups(groups, 'khong-co-tu-nay'), [])
  })
})

describe('expired pending files (k1-fix)', () => {
  const expiredFile: PendingFile = {
    ...pendingFile('Bài học/repo-a/bai-cu.md', 'Nội dung bài cũ zebra-cu'),
    approval_status: 'expired',
    expired: true,
  }
  const freshFile = pendingFile('Bài học/repo-a/bai-moi.md', 'Nội dung bài mới zebra-moi')

  it('isExpiredPendingFile reads the expired flag or the expired status', () => {
    assert.equal(isExpiredPendingFile(expiredFile), true)
    assert.equal(isExpiredPendingFile({ ...expiredFile, expired: undefined }), true)
    assert.equal(
      isExpiredPendingFile({ ...expiredFile, approval_status: 'approved' }),
      true,
    )
    assert.equal(isExpiredPendingFile(freshFile), false)
  })

  it('search "het han" / "duyet lai" finds only the expired file', () => {
    const groups = groupPendingFiles([expiredFile, freshFile])
    for (const q of ['het han', 'Hết hạn', 'duyet lai']) {
      assert.deepEqual(
        filterPendingFileGroups(groups, q).map((g) => g.files.map((f) => f.name)),
        [['bai-cu.md']],
        q,
      )
    }
    // Ordinary name/text search still works for both files.
    assert.deepEqual(
      filterPendingFileGroups(groups, 'zebra-moi').map((g) => g.files.map((f) => f.name)),
      [['bai-moi.md']],
    )
  })
})

describe('pendingTabView (k1-fix race)', () => {
  it('a failed pending fetch is the error state, never the empty state', () => {
    assert.equal(pendingTabView('HTTP 500', 0, 0), 'error')
    assert.equal(pendingTabView('HTTP 500', 4, 4), 'error')
  })

  it('empty / no-match / list follow the counts when the load worked', () => {
    assert.equal(pendingTabView(undefined, 0, 0), 'empty')
    assert.equal(pendingTabView(null, 0, 0), 'empty')
    assert.equal(pendingTabView(undefined, 4, 0), 'no-match')
    assert.equal(pendingTabView(undefined, 4, 2), 'list')
  })
})

describe('pending selection URLs', () => {
  it('builds encoded URLs and parses them back', () => {
    assert.equal(pendingLessonUrl('abc 123'), '/knowledge/pending/abc%20123')
    assert.deepEqual(parsePendingSelection(['pending', 'abc%20123']), { kind: 'lesson', id: 'abc 123' })
    const rel = 'Bài học/repo-x/bai dat tay.md'
    assert.equal(pendingFileUrl(rel), `/knowledge/pending/file/${encodeURIComponent(rel)}`)
    assert.deepEqual(parsePendingSelection(['pending', 'file', encodeURIComponent(rel)]), {
      kind: 'file',
      path: rel,
    })
    assert.equal(
      pendingSelectionUrl({ kind: 'file', path: rel }),
      `/knowledge/pending/file/${encodeURIComponent(rel)}`,
    )
    assert.equal(pendingSelectionKey({ kind: 'lesson', id: 'x1' }), 'lesson:x1')
    assert.equal(pendingSelectionKey({ kind: 'file', path: rel }), `file:${rel}`)
  })

  it('returns null for non-pending routes and malformed escapes', () => {
    assert.equal(parsePendingSelection(['file', 'a.md']), null)
    assert.equal(parsePendingSelection(['pending']), null)
    assert.equal(parsePendingSelection(['pending', 'file']), null)
    assert.equal(parsePendingSelection(['pending', '%E0%A4%A']), null)
  })
})

describe('embeddingKind', () => {
  it('maps store statuses to display kinds, unknown hides the label', () => {
    assert.equal(embeddingKind('embedded'), 'embedded')
    assert.equal(embeddingKind('not_embedded'), 'not-embedded')
    assert.equal(embeddingKind('stale'), 'stale')
    assert.equal(embeddingKind('failed'), 'failed')
    assert.equal(embeddingKind('something-else'), null)
    assert.equal(embeddingKind(undefined), null)
  })
})

// Edge cases added by lane k1-test-unit (2-tab coverage audit): the cases
// the happy-path tests above do not reach — empty/global repos, duplicate
// short names, đ folding in both directions, malformed deep links.
describe('edge cases (k1-test-unit)', () => {
  it('tabForParts: empty id still pending, bare file still knowledge', () => {
    assert.equal(tabForParts(['pending', '']), 'pending')
    assert.equal(tabForParts(['pending', 'abc-123', 'extra']), 'pending')
    assert.equal(tabForParts(['file']), 'knowledge')
    assert.equal(tabForParts(['']), 'knowledge')
  })

  it('repoNameFor: bare names and slashes-only paths', () => {
    assert.equal(repoNameFor('repo-a'), 'repo-a')
    assert.equal(repoNameFor('///'), 'Default')
    assert.equal(repoNameFor('/a/b c'), 'b c')
  })

  it('foldSearch: uppercase Đ and already-decomposed input', () => {
    assert.equal(foldSearch('ĐỔI MẬT KHẨU'), 'doi mat khau')
    assert.equal(foldSearch('Đường'), 'duong')
    assert.equal(foldSearch(''), '')
    assert.equal(foldSearch('Ma\u0302\u0323t kha\u0302\u0309u'), 'mat khau')
  })

  it('adaptPendingGroups: repoKey carried; global sorts as Default beside named repos', () => {
    const groups = adaptPendingGroups([
      beGroup('/x/repo-a', [
        lesson('1', '/x/repo-a', 'Bài ở repo-a'),
        lesson('3', '/x/repo-a', 'Bài hai ở repo-a'),
      ]),
      beGroup('', [lesson('2', '', 'Bài chung')]),
    ])
    assert.deepEqual(
      groups.map((g) => ({
        repo: g.repo,
        repoName: g.repoName,
        repoKey: g.repoKey,
        ids: g.lessons.map((p) => p.id),
      })),
      [
        { repo: '', repoName: 'Default', repoKey: '', ids: ['2'] },
        { repo: '/x/repo-a', repoName: 'repo-a', repoKey: 'key-repo-a', ids: ['1', '3'] },
      ],
    )
  })

  it('pendingGroupSublabels: global colliding with a repo named Default; empty input', () => {
    const groups = adaptPendingGroups([
      beGroup('', [lesson('1', '', 'Bài chung')]),
      beGroup('/x/Default', [lesson('2', '/x/Default', 'Bài ở Default')]),
    ])
    const sublabels = pendingGroupSublabels(groups)
    assert.equal(sublabels.get(''), 'Default')
    assert.equal(sublabels.get('/x/Default'), '/x/Default')
    assert.equal(pendingGroupSublabels([]).size, 0)
  })

  it('filterPendingGroups: đ both directions, uppercase query, diacritic repo name', () => {
    const dGroups = adaptPendingGroups([
      beGroup('/x/repo-a', [
        lesson('1', '/x/repo-a', 'Đường dẫn tới file cấu hình'),
        lesson('2', '/x/repo-a', 'duong dan viet khong dau'),
      ]),
    ])
    assert.deepEqual(
      filterPendingGroups(dGroups, 'duong dan')[0].lessons.map((p) => p.id),
      ['1', '2'],
    )
    assert.deepEqual(
      filterPendingGroups(dGroups, 'đường')[0].lessons.map((p) => p.id),
      ['1', '2'],
    )
    assert.deepEqual(
      filterPendingGroups(dGroups, 'ĐƯỜNG DẪN')[0].lessons.map((p) => p.id),
      ['1', '2'],
    )
    const viGroups = adaptPendingGroups([
      beGroup('/x/dự-án', [lesson('1', '/x/dự-án', 'Bài ở dự án')]),
    ])
    assert.equal(viGroups[0].repoName, 'dự-án')
    assert.equal(filterPendingGroups(viGroups, 'du-an').length, 1)
    assert.equal(filterPendingGroups(viGroups, 'DỰ-ÁN').length, 1)
    assert.deepEqual(filterPendingGroups([], 'bat-ky'), [])
  })

  it('filterPendingGroups: filtering does not mutate the input groups', () => {
    const groups = adaptPendingGroups([
      beGroup('/x/repo-a', [
        lesson('1', '/x/repo-a', 'Luôn chạy test'),
        lesson('2', '/x/repo-a', 'Bài khác'),
      ]),
    ])
    filterPendingGroups(groups, 'luon chay')
    assert.equal(groups[0].lessons.length, 2)
  })

  it('groupPendingFiles: same folder label in both branches, dir breaks the tie', () => {
    const groups = groupPendingFiles([
      pendingFile('Kiến thức/chung/a.md', 'A'),
      pendingFile('Bài học/chung/b.md', 'B'),
    ])
    assert.deepEqual(
      groups.map((g) => g.dir),
      ['Bài học/chung', 'Kiến thức/chung'],
    )
  })

  it('groupPendingFiles: falls back to path when rel_path is empty; root file dir is empty', () => {
    const viaPath = { ...pendingFile('Bài học/repo-x/a.md', 'A'), rel_path: '' }
    const groups = groupPendingFiles([viaPath, pendingFile('x.md', 'X')])
    const byDir = new Map(groups.map((g) => [g.dir, g]))
    assert.equal(byDir.get('Bài học/repo-x')?.files[0].name, 'a.md')
    assert.equal(byDir.get('')?.label, '')
    assert.equal(byDir.get('')?.branch, '')
  })

  it('filterPendingFileGroups: đ text both ways; folder hit keeps every file', () => {
    const groups = groupPendingFiles([
      pendingFile('Bài học/repo-x/bai-a.md', 'Đường dẫn zebra-duong'),
      pendingFile('Bài học/repo-x/bai-b.md', 'Nội dung thường'),
    ])
    assert.deepEqual(
      filterPendingFileGroups(groups, 'duong dan')[0].files.map((f) => f.name),
      ['bai-a.md'],
    )
    assert.deepEqual(
      filterPendingFileGroups(groups, 'đường')[0].files.map((f) => f.name),
      ['bai-a.md'],
    )
    assert.deepEqual(
      filterPendingFileGroups(groups, 'repo-x')[0].files.map((f) => f.name),
      ['bai-a.md', 'bai-b.md'],
    )
    assert.equal(filterPendingFileGroups(groups, 'Bài học/repo-x').length, 1)
    assert.deepEqual(filterPendingFileGroups([], 'x'), [])
  })

  it('parsePendingSelection: empty segments and malformed file escapes give null', () => {
    assert.equal(parsePendingSelection(['pending', '']), null)
    assert.equal(parsePendingSelection(['pending', 'file', '']), null)
    assert.equal(parsePendingSelection(['pending', 'file', '%E0%A4%A']), null)
    assert.deepEqual(parsePendingSelection(['pending', encodeURIComponent('a b/c')]), {
      kind: 'lesson',
      id: 'a b/c',
    })
  })

  it('embeddingKind: empty and display-form statuses hide the label', () => {
    assert.equal(embeddingKind(''), null)
    assert.equal(embeddingKind('EMBEDDED'), null)
    assert.equal(embeddingKind('not-embedded'), null)
  })
})

// Whitespace/separator folding (lane k1-edge): the pending search folds
// runs of whitespace and slug separators like the tree search, so a query
// typed with doubled spaces still matches.
describe('whitespace folding (k1-edge)', () => {
  it('foldSearch collapses whitespace runs and slug separators to one space', () => {
    assert.equal(foldSearch('Luôn  chạy'), 'luon chay')
    assert.equal(foldSearch('luon\t chay\ntest'), 'luon chay test')
    assert.equal(foldSearch('huong-dan_trien--khai'), 'huong dan trien khai')
    assert.equal(foldSearch('a -_ b'), 'a b')
  })

  it('filterPendingGroups: "luon  chay" (two spaces) matches "Luôn chạy"', () => {
    const groups = adaptPendingGroups([
      beGroup('/x/repo-a', [
        lesson('1', '/x/repo-a', 'Luôn chạy test trước khi báo xong'),
        lesson('2', '/x/repo-a', 'Bài học khác'),
        lesson('3', '/x/repo-a', 'Chạy  hai  khoảng trắng trong bài'),
      ]),
    ])
    assert.deepEqual(
      filterPendingGroups(groups, 'luon  chay')[0].lessons.map((p) => p.id),
      ['1'],
    )
    assert.deepEqual(
      filterPendingGroups(groups, 'luon\tchay')[0].lessons.map((p) => p.id),
      ['1'],
    )
    // Whitespace runs in the lesson text fold too (single-space query).
    assert.deepEqual(
      filterPendingGroups(groups, 'chay hai khoang')[0].lessons.map((p) => p.id),
      ['3'],
    )
  })

  it('filterPendingGroups: separator parity with the tree, separator-only query is empty', () => {
    const groups = adaptPendingGroups([
      beGroup('/x/dự-án', [lesson('1', '/x/dự-án', 'Bài ở dự án')]),
      beGroup('/x/repo-a', [lesson('2', '/x/repo-a', 'Bài ở repo-a')]),
    ])
    // "du an" / "repo a" (spaces) match the slug repos like the tree search.
    assert.deepEqual(
      filterPendingGroups(groups, 'du an').map((g) => g.repo),
      ['/x/dự-án'],
    )
    assert.deepEqual(
      filterPendingGroups(groups, 'repo a').map((g) => g.repo),
      ['/x/repo-a'],
    )
    assert.deepEqual(filterPendingGroups(groups, ' -_ '), groups)
  })

  it('filterPendingFileGroups: doubled spaces and slug names match', () => {
    const groups = groupPendingFiles([
      pendingFile('Bài học/repo-x/bai-dat-tay.md', 'Luôn chạy zebra-luon-chay'),
      pendingFile('Bài học/repo-x/bai-khac.md', 'Nội dung  hai khoảng trắng'),
    ])
    assert.deepEqual(
      filterPendingFileGroups(groups, 'luon  chay')[0].files.map((f) => f.name),
      ['bai-dat-tay.md'],
    )
    // Space query matches the slug file name, like the tree search.
    assert.deepEqual(
      filterPendingFileGroups(groups, 'dat tay')[0].files.map((f) => f.name),
      ['bai-dat-tay.md'],
    )
    assert.deepEqual(
      filterPendingFileGroups(groups, 'noi dung hai')[0].files.map((f) => f.name),
      ['bai-khac.md'],
    )
    assert.deepEqual(filterPendingFileGroups(groups, ' -_ '), groups)
  })
})
