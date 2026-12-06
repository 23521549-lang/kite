import { Button, Group, Text, Textarea, TextInput } from '@mantine/core'
import {
  IconBooks,
  IconChevronDown,
  IconChevronRight,
  IconClock,
  IconFileText,
  IconFolder,
  IconFolderOpen,
  IconRefresh,
  IconSearch,
} from '@tabler/icons-react'
import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react'
import { Markdown } from '../components/common'
import { useT, type TFunction } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { formDrafts, knowledgeDraftKey } from '../formDraft'

/** Bản nháp sửa nội tuyến (fix-draft-language): đang sửa thì ghi nháp
 * theo khóa; vào lại chế độ sửa là khôi phục nháp (rời trang đổi ngôn
 * ngữ rồi quay lại không mất chữ đã gõ). Lưu/duyệt/từ chối/Hủy đều xóa. */
function useKnowledgeDraft(key: string, editing: boolean, draft: string) {
  useEffect(() => {
    if (editing) formDrafts.set(key, { text: draft })
  }, [key, editing, draft])
  return {
    stored: () => formDrafts.get<{ text: string }>(key)?.text,
    clear: () => formDrafts.clear(key),
  }
}
import { go } from '../router'
import { attempt, notifyError, notifyOk, useLoad } from '../util'
import {
  ALLOWED_EXTS,
  approveLesson,
  approvePendingFile,
  getTreeFileText,
  lessonCrumb,
  lessonDisplayName,
  loadKnowledgePage,
  rejectLesson,
  rejectPendingFile,
  repoNameFor,
  savePendingLessonDraft,
  saveTreeFile,
  treeFiles,
  uploadTreeFiles,
  type PendingFile,
  type PendingLesson,
  type TreeNode,
} from './Knowledge.api'
import {
  adaptPendingGroups,
  embeddingKind,
  filterPendingFileGroups,
  filterPendingGroups,
  foldSearch,
  groupPendingFiles,
  isExpiredPendingFile,
  parsePendingSelection,
  pendingGroupSublabels,
  pendingTabView,
  pendingSelectionKey,
  pendingSelectionUrl,
  tabForParts,
  type KnowledgeTab,
  type PendingSelection,
} from './KnowledgePending'
import './Knowledge.css'

type Selection =
  | { kind: 'file'; path: string }
  | { kind: 'pending'; sel: PendingSelection }
  | null

function parseSelection(parts: string[]): Selection {
  // New links: /knowledge/file/<encodeURIComponent(rel-path)>,
  // /knowledge/pending/<entry-id> (lesson) and
  // /knowledge/pending/file/<encodeURIComponent(rel-path)> (pending file).
  // Old /knowledge/doc/<doc_id> links no longer resolve — docs are tree
  // files now, not /api/knowledge docs.
  if (parts[0] === 'file' && parts[1]) {
    try {
      return { kind: 'file', path: decodeURIComponent(parts[1]) }
    } catch {
      return null
    }
  }
  const pendingSel = parsePendingSelection(parts)
  if (pendingSel) return { kind: 'pending', sel: pendingSel }
  return null
}

function countFiles(node: TreeNode): number {
  if (node.kind === 'file') return 1
  return (node.children ?? []).reduce((n, c) => n + countFiles(c), 0)
}

function nodeKey(node: TreeNode): string {
  return node.path ?? node.name
}

/**
 * Prune the tree to files whose name matches `q`, plus the whole subtree
 * of any folder whose name matches — searching a topic or repo name shows
 * everything filed under it (empty query keeps everything).
 */
function filterTree(node: TreeNode, q: string): TreeNode | null {
  // File and folder names are slugs ("huong-dan"); treat -, _ and spaces
  // alike so "huong dan" finds them too.
  const needle = q.replace(/[-_]+/g, ' ')
  const matches = (name: string) => foldSearch(name).replace(/[-_]+/g, ' ').includes(needle)
  if (node.kind === 'file') return matches(node.name) ? node : null
  // Group folders carry their topic/repo name in `name`; the two branches
  // are labelled by their path ("Kiến thức" / "Bài học"), so match both.
  const folderLabel = node.path?.split('/').pop() ?? node.name
  if (matches(folderLabel) || matches(node.name)) return node
  const children = (node.children ?? [])
    .map((c) => filterTree(c, q))
    .filter((c): c is TreeNode => c !== null)
  if (node.kind === 'root' || children.length > 0) return { ...node, children }
  return null
}

function collectKeys(node: TreeNode, out = new Set<string>()): Set<string> {
  out.add(nodeKey(node))
  for (const child of node.children ?? []) collectKeys(child, out)
  return out
}

// Skeleton placeholders (Việc 4): pure-CSS shimmer bars shaped like the
// tree rows / reader frame they stand in for — the same convention as
// Chat's HistorySkeleton. The bars are decorative (aria-hidden); each
// container carries role="status" so assistive tech still hears that the
// page is loading. They render only while the first load is in flight:
// once data lands (an empty tree and an empty queue included) the real
// empty state replaces them in the same render, and refreshes keep the
// previous data on screen instead of flashing a skeleton.
function TreeSkeleton() {
  const t = useT()
  const rows: { depth: number; width: string; count?: boolean }[] = [
    { depth: 0, width: '34px', count: true },
    { depth: 1, width: '96px', count: true },
    { depth: 2, width: '68%' },
    { depth: 2, width: '52%' },
    { depth: 1, width: '74px', count: true },
    { depth: 2, width: '61%' },
    { depth: 2, width: '45%' },
  ]
  return (
    <div className="kn-skel-tree" role="status" aria-label={t('common.loading')}>
      {rows.map((r, i) => (
        <div key={i} className="kn-skel-trow" style={{ paddingLeft: 8 + r.depth * 18 }} aria-hidden="true">
          <span className="kn-skel kn-skel-ticon" />
          <span className="kn-skel kn-skel-tlabel" style={{ width: r.width }} />
          {r.count ? <span className="kn-skel kn-skel-tcount" /> : null}
        </div>
      ))}
    </div>
  )
}

function ReaderSkeleton() {
  const t = useT()
  return (
    <div className="kn-skel-reader" role="status" aria-label={t('common.loading')}>
      <div className="knowledge-reader-head" aria-hidden="true">
        <span className="kn-skel kn-skel-title" style={{ width: '42%' }} />
        <span className="kn-skel kn-skel-crumb" style={{ width: '56%' }} />
        <span className="kn-skel kn-skel-meta" style={{ width: '30%' }} />
        <span className="kn-skel kn-skel-btn" />
      </div>
      <div className="knowledge-scroll knowledge-reader-scroll" aria-hidden="true">
        <div className="knowledge-reader-body">
          <span className="kn-skel kn-skel-h" style={{ width: '38%' }} />
          {['92%', '97%', '88%', '64%', '95%', '90%', '47%'].map((w, i) => (
            <span key={i} className="kn-skel kn-skel-line" style={{ width: w }} />
          ))}
        </div>
      </div>
    </div>
  )
}

// File text still loading under an already-real reader head (the head's
// title/crumbs come from tree metadata, only the body waits on the fetch).
function FileBodySkeleton() {
  const t = useT()
  return (
    <div role="status" aria-label={t('common.loading')}>
      <div aria-hidden="true">
        <span className="kn-skel kn-skel-h" style={{ width: '38%' }} />
        {['92%', '97%', '88%', '64%', '95%', '47%'].map((w, i) => (
          <span key={i} className="kn-skel kn-skel-line" style={{ width: w }} />
        ))}
      </div>
    </div>
  )
}

export default function Knowledge({ parts }: { parts: string[] }) {
  const t = useT()
  const selection = parseSelection(parts)
  // Two pill tabs in one frame (Thuận's 02/12 decision, restoring 30/11):
  // "Kiến thức" is the approved tree only; "Chờ duyệt" is the pending
  // queue grouped by repo. The URL picks the tab (tabForParts), so
  // /knowledge/pending/<id> deep-links into the pending tab and a file
  // link opens the knowledge tab.
  const tab = tabForParts(parts)
  const page = useLoad(loadKnowledgePage, [])
  const data = page.data
  const tree = data?.tree
  const pending = data?.pending ?? []
  const pendingFiles = data?.pendingFiles ?? []
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set(['kite', 'Kiến thức', 'Bài học']))
  // Pending groups start open; this set holds the ones the user closed
  // (keys "repo:<repo>" for lesson groups, "filedir:<dir>" for file groups).
  const [pendingClosed, setPendingClosed] = useState<ReadonlySet<string>>(() => new Set())
  // Last selection per tab, so switching tabs returns to what was open.
  const [lastFile, setLastFile] = useState<string | null>(null)
  const [lastPending, setLastPending] = useState<PendingSelection | null>(null)
  // "Nạp file" opens the OS file picker directly (demo §7: a hidden
  // <input type=file id="fileUpload">, no in-page modal).
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const [uploading, setUploading] = useState(false)
  // Tab buttons, so arrow-key navigation can move focus to the tab it opens.
  const knowledgeTabRef = useRef<HTMLButtonElement | null>(null)
  const pendingTabRef = useRef<HTMLButtonElement | null>(null)

  const refresh = async () => {
    try {
      page.setData(await loadKnowledgePage())
    } catch (e) {
      notifyError(e)
    }
  }

  // Pending lessons arrive pre-grouped by repo from the back end (one
  // grouping source); the page only sorts them for display. Pending files
  // group by their tree folder.
  const pendingGroups = useMemo(
    () => adaptPendingGroups(data?.pendingGroups ?? []),
    [data?.pendingGroups],
  )
  const pendingFileGroups = useMemo(() => groupPendingFiles(pendingFiles), [pendingFiles])
  const groupSublabels = useMemo(() => pendingGroupSublabels(pendingGroups), [pendingGroups])
  // File-folder labels shared by two dirs (e.g. "Bài học/x" and
  // "Kiến thức/x") get the full dir as a sublabel, like duplicate repos.
  const dupFileLabels = useMemo(() => {
    const counts = new Map<string, number>()
    for (const g of pendingFileGroups) counts.set(g.label, (counts.get(g.label) ?? 0) + 1)
    return new Set([...counts.entries()].filter(([, n]) => n > 1).map(([label]) => label))
  }, [pendingFileGroups])
  const pendingCount = pending.length + pendingFiles.length

  const q = foldSearch(query.trim())
  // "Kiến thức" tab: the approved tree exactly as the back end returns it —
  // pending lessons never enter it; they live in the "Chờ duyệt" tab.
  const shownTree = useMemo(() => {
    if (!tree) return tree
    if (!q) return tree
    return filterTree(tree, q)
  }, [tree, q])
  // "Chờ duyệt" tab: pending groups filtered by the same search box
  // (lesson text/task/repo, file name/text/folder, diacritic-insensitive).
  const shownGroups = useMemo(() => filterPendingGroups(pendingGroups, query), [pendingGroups, query])
  const shownFileGroups = useMemo(
    () => filterPendingFileGroups(pendingFileGroups, query),
    [pendingFileGroups, query],
  )
  // A search that matches nothing leaves the root with zero files
  // (filterTree always keeps the root node) — show the no-match message
  // instead of a bare "kite" row. With no query, an empty tree still shows
  // the per-branch "Chưa có … nào." messages below.
  const shownCount = shownTree ? countFiles(shownTree) : 0
  const files = useMemo(() => (tree ? treeFiles(tree) : []), [tree])

  const selFile =
    selection?.kind === 'file' ? (files.find((f) => f.path === selection.path) ?? null) : null
  const selPending = selection?.kind === 'pending' ? selection.sel : null
  const selPendingLesson =
    selPending?.kind === 'lesson' ? (pending.find((p) => p.id === selPending.id) ?? null) : null
  const selPendingFile =
    selPending?.kind === 'file'
      ? (pendingFiles.find((f) => (f.rel_path || f.path) === selPending.path) ?? null)
      : null
  const selKey =
    selection?.kind === 'file'
      ? `file:${selection.path}`
      : selection?.kind === 'pending'
        ? `pending:${pendingSelectionKey(selection.sel)}`
        : null

  // Remember each tab's last selection so switching back reopens it.
  const selFilePath = selection?.kind === 'file' ? selection.path : null
  const selPendingSel = selection?.kind === 'pending' ? selection.sel : null
  const selPendingKey = selPendingSel ? pendingSelectionKey(selPendingSel) : null
  useEffect(() => {
    if (selFilePath) setLastFile(selFilePath)
  }, [selFilePath])
  useEffect(() => {
    if (selPendingSel) setLastPending(selPendingSel)
    // selPendingKey is the stable identity of selPendingSel.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selPendingKey])

  // A pending deep-link opens its group in the "Chờ duyệt" tab, so the
  // selected lesson or file is visible instead of folded away.
  const selPendingGroupKey = selPendingLesson
    ? `repo:${selPendingLesson.repo}`
    : selPendingFile
      ? `filedir:${(selPendingFile.rel_path || selPendingFile.path).slice(0, (selPendingFile.rel_path || selPendingFile.path).lastIndexOf('/'))}`
      : null
  useEffect(() => {
    if (!selPendingGroupKey) return
    setPendingClosed((prev) => {
      if (!prev.has(selPendingGroupKey)) return prev
      const next = new Set(prev)
      next.delete(selPendingGroupKey)
      return next
    })
  }, [selPendingGroupKey])

  // A selected file opens its ancestor folders in the "Kiến thức" tree, so
  // approving a lesson, opening a file deep-link, or switching back to the
  // file tab never leaves the selected row hidden in a closed folder. Only
  // selection changes reopen folders — closing one by hand stays closed.
  useEffect(() => {
    if (!selFilePath) return
    const parts = selFilePath.split('/')
    const ancestors = ['kite']
    for (let i = 1; i < parts.length; i++) ancestors.push(parts.slice(0, i).join('/'))
    setExpanded((prev) => {
      if (ancestors.every((k) => prev.has(k))) return prev
      const next = new Set(prev)
      for (const k of ancestors) next.add(k)
      return next
    })
  }, [selFilePath])

  const switchTab = (next: KnowledgeTab) => {
    if (next === tab) return
    if (next === 'pending') {
      const lastStillThere =
        lastPending !== null &&
        (lastPending.kind === 'lesson'
          ? pending.some((p) => p.id === lastPending.id)
          : pendingFiles.some((f) => (f.rel_path || f.path) === lastPending.path))
      go(lastPending && lastStillThere ? pendingSelectionUrl(lastPending) : '/knowledge/pending')
    } else {
      go(lastFile && files.some((f) => f.path === lastFile) ? `/knowledge/file/${encodeURIComponent(lastFile)}` : '/knowledge')
    }
  }

  // ARIA tabs pattern: Left/Right cycle between the two tabs, Home/End jump
  // to the first/last; the tab landed on opens and takes focus (the other
  // tab stays out of the Tab order via tabIndex -1).
  const onTabListKeyDown = (e: ReactKeyboardEvent) => {
    const order: KnowledgeTab[] = ['knowledge', 'pending']
    const idx = order.indexOf(tab)
    let next: KnowledgeTab | null = null
    if (e.key === 'ArrowRight') next = order[(idx + 1) % order.length]
    else if (e.key === 'ArrowLeft') next = order[(idx + order.length - 1) % order.length]
    else if (e.key === 'Home') next = order[0]
    else if (e.key === 'End') next = order[order.length - 1]
    if (!next) return
    e.preventDefault()
    switchTab(next)
    ;(next === 'pending' ? pendingTabRef : knowledgeTabRef).current?.focus()
  }

  // While searching, every matching branch opens so results are visible.
  const expandedKeys = useMemo(() => {
    if (!q) return expanded
    const all = new Set<string>(['kite', 'Kiến thức', 'Bài học'])
    if (shownTree) collectKeys(shownTree, all)
    return all
  }, [q, expanded, shownTree])

  const toggle = (key: string) =>
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })

  const row = (
    key: string,
    depth: number,
    opts: {
      icon: ReactNode
      label: string
      /** Secondary line under the label (e.g. a full repo path). */
      sublabel?: string
      /** Small kind tag at the row's right end (e.g. "Bài học" / "File"). */
      tag?: string
      /** Hover tooltip (e.g. the full repo path behind a short name). */
      title?: string
      count?: number
      selected?: boolean
      chevron?: 'open' | 'closed' | null
      onClick: () => void
      bold?: boolean
    },
  ) => (
    <button
      key={key}
      type="button"
      className={`kn-row${opts.selected ? ' kn-row--selected' : ''}${opts.bold ? ' kn-row--folder' : ''}`}
      style={{ paddingLeft: 8 + depth * 18 }}
      title={opts.title}
      onClick={opts.onClick}
    >
      <span className="kn-chev">
        {opts.chevron === 'open' ? (
          <IconChevronDown size={14} />
        ) : opts.chevron === 'closed' ? (
          <IconChevronRight size={14} />
        ) : (
          <span style={{ width: 14 }} />
        )}
      </span>
      {opts.icon}
      <span className="kn-row-label">
        <span className="kn-row-name">{opts.label}</span>
        {opts.sublabel ? <span className="kn-row-sub">{opts.sublabel}</span> : null}
      </span>
      {opts.tag ? <span className="kn-row-tag">{opts.tag}</span> : null}
      {opts.count !== undefined ? <span className="kn-count">{opts.count}</span> : null}
    </button>
  )

  const togglePendingGroup = (groupKey: string) =>
    setPendingClosed((prev) => {
      const next = new Set(prev)
      if (next.has(groupKey)) next.delete(groupKey)
      else next.add(groupKey)
      return next
    })

  const renderNode = (node: TreeNode, depth: number): ReactNode => {
    const key = nodeKey(node)
    if (node.kind === 'file') {
      return row(`file:${node.path}`, depth, {
        icon: <IconFileText size={15} />,
        label: node.name,
        selected: selKey === `file:${node.path}`,
        onClick: () => go(`/knowledge/file/${encodeURIComponent(node.path ?? node.name)}`),
      })
    }
    const open = expandedKeys.has(key)
    // The back end names the two branches "Kiến thức theo chủ đề" /
    // "Bài học theo repo"; the demo labels them "Kiến thức" / "Bài học".
    const label =
      node.path === 'Kiến thức'
        ? t('knowledge.tab.knowledge')
        : node.path === 'Bài học'
          ? t('knowledge.pending.kind-lesson')
          : node.name
    return (
      <span key={key}>
        {row(key, depth, {
          icon: open ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
          label,
          count: countFiles(node),
          bold: true,
          chevron: open ? 'open' : 'closed',
          onClick: () => toggle(key),
        })}
        {open && (node.children ?? []).map((c) => renderNode(c, depth + 1))}
      </span>
    )
  }

  /** One repo group in the "Chờ duyệt" tab: a folder row plus its lesson
   * rows. Groups start open; while searching every matching group opens.
   * Two repos sharing a short name get the full path as a sublabel (and
   * every group row carries it as a tooltip) so the titles stay distinct. */
  const renderPendingGroup = (group: (typeof shownGroups)[number]): ReactNode => {
    const groupKey = `repo:${group.repo}`
    const open = q ? true : !pendingClosed.has(groupKey)
    return (
      <span key={`pending-repo:${group.repo}`}>
        {row(`pending-repo:${group.repo}`, 0, {
          icon: open ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
          label: group.repoName,
          sublabel: groupSublabels.get(group.repo),
          title: group.repo || undefined,
          count: group.lessons.length,
          bold: true,
          chevron: open ? 'open' : 'closed',
          onClick: () => togglePendingGroup(groupKey),
        })}
        {open &&
          group.lessons.map((p) =>
            row(`pending:${p.id}`, 1, {
              icon: <IconFileText size={15} />,
              label: lessonDisplayName(p),
              tag: t('knowledge.pending.kind-lesson'),
              selected: selKey === `pending:${pendingSelectionKey({ kind: 'lesson', id: p.id })}`,
              onClick: () => go(pendingSelectionUrl({ kind: 'lesson', id: p.id })),
            }),
          )}
      </span>
    )
  }

  /** One folder group of pending files in the "Chờ duyệt" tab: a folder
   * row plus its file rows, tagged "File" so they read apart from the
   * pending lessons above them. */
  const renderPendingFileGroup = (group: (typeof shownFileGroups)[number]): ReactNode => {
    const groupKey = `filedir:${group.dir}`
    const open = q ? true : !pendingClosed.has(groupKey)
    return (
      <span key={`pending-filedir:${group.dir}`}>
        {row(`pending-filedir:${group.dir}`, 0, {
          icon: open ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
          label: group.label,
          sublabel: dupFileLabels.has(group.label) ? group.dir : undefined,
          title: group.dir || undefined,
          count: group.files.length,
          bold: true,
          chevron: open ? 'open' : 'closed',
          onClick: () => togglePendingGroup(groupKey),
        })}
        {open &&
          group.files.map((f) => {
            const rel = f.rel_path || f.path
            return row(`pending-file:${rel}`, 1, {
              icon: <IconFileText size={15} />,
              label: f.name,
              // An expired lesson awaiting re-approval reads apart from a
              // newly pending file: its tag says what decision it needs.
              tag: isExpiredPendingFile(f)
                ? t('knowledge.pending.expired-tag')
                : t('knowledge.pending.kind-file'),
              selected: selKey === `pending:${pendingSelectionKey({ kind: 'file', path: rel })}`,
              onClick: () => go(pendingSelectionUrl({ kind: 'file', path: rel })),
            })
          })}
      </span>
    )
  }

  /** Upload picked in the OS file picker (same upload call the modal used,
   * same toasts, same navigation to the first new file). The input value is
   * cleared so picking the same file again still fires onChange. */
  const onFilesPicked = async (picked: File[]) => {
    if (!picked.length) return
    setUploading(true)
    try {
      const report = await uploadTreeFiles(picked)
      const ok = report.results.filter((r) => r.ok)
      const failed = report.results.filter((r) => !r.ok)
      const splitFiles = ok.flatMap((r) => r.files ?? [])
      if (ok.length) {
        notifyOk(
          t('knowledge.uploaded', { ok: ok.length, md: splitFiles.length }) +
            (failed.length ? t('knowledge.uploaded-failed', { n: failed.length }) : ''),
        )
      }
      for (const f of failed)
        notifyError(`${f.filename}: ${translateBeError(f.error ?? t('knowledge.unknown-error'))}`)
      if (ok.length) {
        void refresh()
        if (splitFiles[0]) go(`/knowledge/file/${encodeURIComponent(splitFiles[0])}`)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setUploading(false)
    }
  }

  return (
    <div className="knowledge-page">
      <div className="knowledge-head">
        <h1>{t('knowledge.title')}</h1>
        <Group gap="xs">
          <Button variant="default" size="sm" leftSection={<IconRefresh size={15} />} onClick={() => void refresh()}>
            {t('knowledge.reload')}
          </Button>
          <Button size="sm" className="kn-btn-create" disabled={uploading} aria-busy={uploading} onClick={() => fileInputRef.current?.click()}>
            {uploading ? t('knowledge.uploading') : t('knowledge.upload-file')}
          </Button>
          <input
            ref={fileInputRef}
            id="fileUpload"
            type="file"
            accept={ALLOWED_EXTS.join(',')}
            multiple
            hidden
            onChange={(e) => {
              const picked = e.currentTarget.files ? [...e.currentTarget.files] : []
              e.currentTarget.value = ''
              void onFilesPicked(picked)
            }}
          />
        </Group>
      </div>
      <div className="knowledge-body">
        <aside className="knowledge-panel knowledge-tree">
          <div className="kn-pill-tabs" role="tablist" aria-label={t('knowledge.title')} onKeyDown={onTabListKeyDown}>
            <button
              ref={knowledgeTabRef}
              id="kn-tab-knowledge"
              type="button"
              role="tab"
              aria-selected={tab === 'knowledge'}
              aria-controls="kn-tabpanel"
              tabIndex={tab === 'knowledge' ? 0 : -1}
              className={`kn-pill-tab${tab === 'knowledge' ? ' active' : ''}`}
              onClick={() => {
                switchTab('knowledge')
                knowledgeTabRef.current?.focus()
              }}
            >
              <IconBooks size={16} />
              {t('knowledge.tab.knowledge')}
              {data ? <span className="kn-pill-count">{files.length}</span> : null}
            </button>
            <span className="kn-pill-sep" aria-hidden="true" />
            <button
              ref={pendingTabRef}
              id="kn-tab-pending"
              type="button"
              role="tab"
              aria-selected={tab === 'pending'}
              aria-controls="kn-tabpanel"
              tabIndex={tab === 'pending' ? 0 : -1}
              className={`kn-pill-tab${tab === 'pending' ? ' active' : ''}`}
              onClick={() => {
                switchTab('pending')
                pendingTabRef.current?.focus()
              }}
            >
              <IconClock size={16} />
              {t('knowledge.tab.pending')}
              {/* No count while the queue failed to load: 0 would claim
                  "nothing pending" when the truth is "unknown". */}
              {data && !data.pendingError ? (
                <span className="kn-pill-count">{pendingCount}</span>
              ) : null}
            </button>
          </div>
          <div className="knowledge-tree-search">
            <TextInput
              placeholder={tab === 'pending' ? t('knowledge.pending.search-placeholder') : t('knowledge.search.placeholder')}
              leftSection={<IconSearch size={15} />}
              value={query}
              onChange={(e) => setQuery(e.currentTarget.value)}
            />
          </div>
          <div
            className="knowledge-scroll knowledge-tree-body"
            role="tabpanel"
            id="kn-tabpanel"
            aria-labelledby={tab === 'pending' ? 'kn-tab-pending' : 'kn-tab-knowledge'}
          >
            {!data && page.loading ? (
              <TreeSkeleton />
            ) : page.error && !data ? (
              <div className="kn-load-error">
                <Text size="sm" c="red">
                  {t('knowledge.load-error', { error: page.error })}
                </Text>
                <Button size="sm" variant="default" leftSection={<IconRefresh size={15} />} onClick={() => void page.reload()}>
                  {t('common.retry')}
                </Button>
              </div>
            ) : tab === 'pending' ? (
              pendingTabView(data?.pendingError, pendingCount, shownGroups.length + shownFileGroups.length) === 'error' ? (
                <div className="kn-load-error">
                  <Text size="sm" c="red">
                    {t('knowledge.pending.load-error')}: {data?.pendingError}
                  </Text>
                  <Button size="sm" variant="default" leftSection={<IconRefresh size={15} />} onClick={() => void refresh()}>
                    {t('knowledge.pending.retry')}
                  </Button>
                </div>
              ) : pendingCount === 0 ? (
                <div className="kn-empty">{t('knowledge.pending.empty')}</div>
              ) : shownGroups.length === 0 && shownFileGroups.length === 0 ? (
                <div className="kn-empty">{t('knowledge.pending.no-match')}</div>
              ) : (
                <>
                  {shownGroups.map((group) => renderPendingGroup(group))}
                  {shownFileGroups.length > 0 ? (
                    <>
                      <div className="kn-pending-section">{t('knowledge.pending.files-section')}</div>
                      {shownFileGroups.map((group) => renderPendingFileGroup(group))}
                    </>
                  ) : null}
                </>
              )
            ) : shownTree && (!q || shownCount > 0) ? (
              <>
                {row('kite', 0, {
                  icon: <IconFolder size={16} />,
                  label: 'kite',
                  // While searching, the root counts the files the filter
                  // left visible — like every branch below it — not the
                  // whole tree's total.
                  count: q ? shownCount : files.length,
                  bold: true,
                  chevron: expandedKeys.has('kite') ? 'open' : 'closed',
                  onClick: () => toggle('kite'),
                })}
                {expandedKeys.has('kite') && (
                  <>
                    {(shownTree.children ?? []).map((branch) => (
                      <span key={nodeKey(branch)}>
                        {renderNode(branch, 1)}
                        {files.length > 0 && branch.path === 'Bài học' && branch.children?.length === 0 ? (
                          <div className="kn-empty">{t('knowledge.no-lessons')}</div>
                        ) : null}
                        {files.length > 0 && branch.path === 'Kiến thức' && branch.children?.length === 0 ? (
                          <div className="kn-empty">{t('knowledge.list.empty')}</div>
                        ) : null}
                      </span>
                    ))}
                    {files.length === 0 ? <div className="kn-empty">{t('knowledge.list.empty')}</div> : null}
                  </>
                )}
              </>
            ) : (
              <div className="kn-empty">{t('knowledge.no-match-file')}</div>
            )}
          </div>
        </aside>
        <section className="knowledge-panel knowledge-reader">
          {!data && !page.error ? (
            // First load still in flight (deep link or not): reader-shaped
            // skeleton, never a "no such item" flash for an item that
            // simply has not arrived yet. The pick-a-file hint and the
            // empty states appear the render the data lands.
            <ReaderSkeleton />
          ) : !selection ? (
            <div className="knowledge-empty-reader">
              {tab === 'pending' ? t('knowledge.pending.pick') : t('knowledge.pick-file')}
            </div>
          ) : !data ? (
            <div className="knowledge-empty-reader">{t('knowledge.load-error', { error: page.error ?? '' })}</div>
          ) : selection.kind === 'file' ? (
            selFile ? (
              <FileReader
                key={selFile.path}
                node={selFile}
                onChanged={() => void refresh()}
              />
            ) : (
              <div className="knowledge-empty-reader">{t('knowledge.file-missing')}</div>
            )
          ) : selPendingLesson ? (
            <PendingReader
              key={selPendingLesson.id}
              pending={selPendingLesson}
              onApproved={(fileRel) => {
                // The lesson left the pending tab and is now a file in the
                // knowledge tree: refresh both tabs, then open the file
                // (the file link switches to the "Kiến thức" tab).
                setLastPending(null)
                setLastFile(fileRel)
                void (async () => {
                  await refresh()
                  go(`/knowledge/file/${encodeURIComponent(fileRel)}`)
                })()
              }}
              onApprovedNoFile={() => {
                // Approved, but the response named no tree file to open:
                // refresh and land on the pending list — a neutral state,
                // not a simulated rejection.
                setLastPending(null)
                void (async () => {
                  await refresh()
                  go('/knowledge/pending')
                })()
              }}
              onRejected={() => {
                // The lesson left the queue: stay in the "Chờ duyệt" tab.
                setLastPending(null)
                void (async () => {
                  await refresh()
                  go('/knowledge/pending')
                })()
              }}
              onDraftSaved={() => void refresh()}
            />
          ) : selPendingFile ? (
            <PendingFileReader
              key={selPendingFile.rel_path || selPendingFile.path}
              file={selPendingFile}
              onApproved={(fileRel) => {
                // The file joined the knowledge tree: refresh both tabs,
                // then open it (the file link switches tabs).
                setLastPending(null)
                setLastFile(fileRel)
                void (async () => {
                  await refresh()
                  go(`/knowledge/file/${encodeURIComponent(fileRel)}`)
                })()
              }}
              onRejected={() => {
                // The file left both tabs: stay in "Chờ duyệt".
                setLastPending(null)
                void (async () => {
                  await refresh()
                  go('/knowledge/pending')
                })()
              }}
              onChanged={() => void refresh()}
            />
          ) : data.pendingError ? (
            // The queue failed to load, so "no such item" would be a
            // guess — say the load failed instead.
            <div className="knowledge-empty-reader">
              {t('knowledge.pending.load-error')}: {data.pendingError}
            </div>
          ) : (
            <div className="knowledge-empty-reader">{t('knowledge.pending-missing')}</div>
          )}
        </section>
      </div>
    </div>
  )
}

function RagPill({ state }: { state: 'in' | 'waiting' | 'not-in' }) {
  const t = useT()
  if (state === 'in') return <span className="kn-pill green">{t('knowledge.rag.in')}</span>
  if (state === 'waiting') return <span className="kn-pill amber">{t('knowledge.rag.waiting')}</span>
  return <span className="kn-pill">{t('knowledge.rag.not-in')}</span>
}

function Crumbs({ items }: { items: string[] }) {
  // Demo .md-path: the whole path is ONE chip, not separate spans.
  return (
    <div className="kn-crumbs">
      <span className="md-path">{items.join(' › ')}</span>
    </div>
  )
}

function approvalLabel(t: TFunction, status?: string): { pill: 'in' | 'waiting' | 'not-in'; text: string } {
  if (status === 'approved') return { pill: 'in', text: t('knowledge.approval.approved') }
  if (status === 'pending') return { pill: 'waiting', text: t('knowledge.approval.pending') }
  if (status === 'expired') return { pill: 'not-in', text: t('knowledge.approval.expired') }
  if (status === 'rejected') return { pill: 'not-in', text: t('knowledge.approval.rejected') }
  return { pill: 'not-in', text: status ?? '' }
}

function FileReader({ node, onChanged }: { node: TreeNode; onChanged: () => void }) {
  const t = useT()
  const rel = node.path ?? node.name
  const md = useLoad(() => getTreeFileText(rel), [rel])
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const kd = useKnowledgeDraft(knowledgeDraftKey('file', rel), editing, draft)
  useEffect(() => {
    setEditing(false)
    setDraft('')
  }, [rel])

  const parts = rel.split('/')
  const crumbs = [
    'kite',
    parts[0] === 'Kiến thức' ? t('knowledge.tab.knowledge') : t('knowledge.pending.kind-lesson'),
    ...(parts.length > 2 ? [parts[1]] : []),
    node.name,
  ]
  const approval = approvalLabel(t, node.approval_status)
  const embed = embeddingKind(node.embedding_status)

  const saveEdit = async () => {
    setSaving(true)
    try {
      await saveTreeFile(rel, draft)
      kd.clear()
      notifyOk(t('knowledge.saved'))
      setEditing(false)
      md.reload()
      onChanged()
    } catch (e) {
      // Keep the draft and say why it failed.
      notifyError(e, t('knowledge.save-failed'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <div className="knowledge-reader-head">
        <div className="knowledge-reader-title">
          <h2>{node.name}</h2>
          <RagPill state={approval.pill} />
        </div>
        <Crumbs items={crumbs} />
        <div className="kn-meta">
          {approval.text}
          {node.chunk_count !== undefined ? t('knowledge.chunks', { n: node.chunk_count }) : ''}
          {embed ? ` · ${t(`knowledge.embedding.${embed}`)}` : ''}
        </div>
        <Group gap="xs">
          {!editing ? (
            <Button size="sm" className="kn-btn-pri" disabled={md.data === undefined} onClick={() => {
              setDraft(kd.stored() ?? md.data ?? '')
              setEditing(true)
            }}>
              {t('knowledge.edit')}
            </Button>
          ) : null}
        </Group>
      </div>
      {editing ? (
        <div className="kn-editor">
          <Textarea
            value={draft}
            onChange={(e) => setDraft(e.currentTarget.value)}
            aria-label={t('knowledge.edit-aria')}
          />
          <Group gap="xs">
            <Button size="sm" className="kn-btn-pri" disabled={saving} aria-busy={saving} onClick={() => void saveEdit()}>
              {saving ? t('knowledge.saving') : t('knowledge.save')}
            </Button>
            <Button
              size="sm"
              className="kn-btn-dark"
              disabled={saving}
              onClick={() => {
                kd.clear()
                setDraft('')
                setEditing(false)
              }}
            >
              {t('knowledge.cancel')}
            </Button>
          </Group>
        </div>
      ) : (
        <div className="knowledge-scroll knowledge-reader-scroll">
          <div className="knowledge-reader-body">
            {md.data === undefined ? (
              md.error ? (
                <Text size="sm" c="dimmed">
                  {t('knowledge.load-content-error', { error: md.error })}
                </Text>
              ) : (
                <FileBodySkeleton />
              )
            ) : (
              <Markdown text={md.data} />
            )}
          </div>
        </div>
      )}
    </>
  )
}

function PendingReader({
  pending,
  onApproved,
  onApprovedNoFile,
  onRejected,
  onDraftSaved,
}: {
  pending: PendingLesson
  onApproved: (fileRel: string) => void
  onApprovedNoFile: () => void
  onRejected: () => void
  onDraftSaved: () => void
}) {
  const t = useT()
  const [busyAction, setBusyAction] = useState<'approve' | 'reject' | null>(null)
  const busy = busyAction !== null
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const kd = useKnowledgeDraft(knowledgeDraftKey('lesson', pending.id), editing, draft)
  // The saved edit, once PUT /lessons/{id} has persisted it (the back end
  // returns the normalised text). Approving then writes this text.
  const [editedText, setEditedText] = useState<string | null>(null)
  const shownText = editedText ?? pending.text
  useEffect(() => {
    setEditing(false)
    setDraft('')
    setEditedText(null)
  }, [pending.id])
  const decide = async (approve: boolean) => {
    if (busy) return
    setBusyAction(approve ? 'approve' : 'reject')
    try {
      const res = await attempt(
        () =>
          approve
            ? approveLesson(pending.id, editedText ?? undefined)
            : rejectLesson(pending.id),
        approve ? t('knowledge.lesson-approved') : t('knowledge.lesson-rejected'),
      )
      if (res === undefined) return
      kd.clear()
      if (!approve) {
        onRejected()
        return
      }
      // After approval the lesson is a new file in the tree: open it. A
      // response without `file` still means "approved" — land neutrally
      // on the pending list instead of simulating a rejection.
      const fileRel = (res as { file?: string }).file
      if (fileRel) onApproved(fileRel)
      else onApprovedNoFile()
    } catch (e) {
      notifyError(e)
    } finally {
      setBusyAction(null)
    }
  }
  // Save the edited draft for real: PUT /lessons/{id} rewrites the queue
  // entry, so the text shown afterwards (and written on approval) is the
  // back end's normalised version. A failed save keeps the editor open
  // with the draft intact.
  const saveDraft = async () => {
    if (!draft.trim()) return
    setSaving(true)
    try {
      const updated = await savePendingLessonDraft(pending.id, draft)
      kd.clear()
      setEditedText(updated.text)
      setEditing(false)
      notifyOk(t('knowledge.pending.draft-saved'))
      // Refresh so the pending list label shows the saved text too.
      onDraftSaved()
    } catch (e) {
      notifyError(e, t('knowledge.save-failed'))
    } finally {
      setSaving(false)
    }
  }
  return (
    <>
      <div className="knowledge-reader-head">
        <div className="knowledge-reader-title">
          <h2>{t('knowledge.pending-lesson-title')}</h2>
          <RagPill state="waiting" />
        </div>
        <Crumbs items={['kite', t('knowledge.pending.kind-lesson'), repoNameFor(pending.repo), lessonCrumb({ ...pending, text: shownText })]} />
        <div className="kn-meta">
          {pending.task_id ? `Task ${pending.task_id} · ` : ''}
          {pending.repo ? (
            <>
              Repo: <code>{pending.repo}</code>
            </>
          ) : (
            'Repo: Default'
          )}
        </div>
        <Group gap="xs">
          {!editing ? (
            <>
              <Button size="sm" className="kn-btn-pri" disabled={busy} onClick={() => {
                setDraft(kd.stored() ?? shownText)
                setEditing(true)
              }}>
                {t('knowledge.edit')}
              </Button>
              <Button size="sm" className="kn-btn-pri" disabled={busy} aria-busy={busyAction === 'approve'} onClick={() => void decide(true)}>
                {busyAction === 'approve' ? t('knowledge.pending.approving') : t('knowledge.approve-lesson')}
              </Button>
              <Button size="sm" className="kn-btn-dan" disabled={busy} aria-busy={busyAction === 'reject'} onClick={() => void decide(false)}>
                {busyAction === 'reject' ? t('knowledge.rejecting') : t('knowledge.reject')}
              </Button>
            </>
          ) : null}
        </Group>
      </div>
      {editing ? (
        <div className="kn-editor">
          <Textarea
            value={draft}
            onChange={(e) => setDraft(e.currentTarget.value)}
            aria-label={t('knowledge.edit-lesson-aria')}
          />
          <Group gap="xs">
            <Button
              size="sm"
              className="kn-btn-pri"
              disabled={saving || !draft.trim()}
              aria-busy={saving}
              onClick={() => void saveDraft()}
            >
              {saving ? t('knowledge.saving') : t('knowledge.save')}
            </Button>
            <Button
              size="sm"
              className="kn-btn-dark"
              disabled={saving}
              onClick={() => {
                kd.clear()
                setDraft('')
                setEditing(false)
              }}
            >
              {t('knowledge.cancel')}
            </Button>
          </Group>
        </div>
      ) : (
        <div className="knowledge-scroll knowledge-reader-scroll">
          <div className="knowledge-reader-body">
            <Markdown text={shownText} />
          </div>
        </div>
      )}
    </>
  )
}

function PendingFileReader({
  file,
  onApproved,
  onRejected,
  onChanged,
}: {
  file: PendingFile
  onApproved: (fileRel: string) => void
  onRejected: () => void
  onChanged: () => void
}) {
  const t = useT()
  const rel = file.rel_path || file.path
  const [busyAction, setBusyAction] = useState<'approve' | 'reject' | null>(null)
  const busy = busyAction !== null
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const kd = useKnowledgeDraft(knowledgeDraftKey('file', rel), editing, draft)
  // The pending payload carries the file's text; after an edit the saved
  // draft is shown until the refresh lands with the same content.
  const [editedText, setEditedText] = useState<string | null>(null)
  const shownText = editedText ?? file.text
  useEffect(() => {
    setEditing(false)
    setDraft('')
    setEditedText(null)
  }, [rel])
  const parts = rel.split('/')
  const crumbs = [
    'kite',
    parts[0] === 'Kiến thức'
      ? t('knowledge.tab.knowledge')
      : parts[0] === 'Bài học'
        ? t('knowledge.pending.kind-lesson')
        : (parts[0] ?? ''),
    ...(parts.length > 2 ? [parts[1]] : []),
    file.name,
  ]
  // An expired lesson sits in this tab for one decision: re-approve it
  // (back into the tree with a fresh approval time) or reject it. Editing
  // it here never revives it by itself.
  const expired = isExpiredPendingFile(file)
  const decide = async (approve: boolean) => {
    if (busy) return
    setBusyAction(approve ? 'approve' : 'reject')
    try {
      const res = await attempt(
        () => (approve ? approvePendingFile(rel) : rejectPendingFile(rel)),
        approve
          ? t(expired ? 'knowledge.pending.file-reapproved' : 'knowledge.pending.file-approved')
          : t('knowledge.pending.file-rejected'),
      )
      if (res === undefined) return
      kd.clear()
      if (approve) onApproved(res.file?.rel_path || rel)
      else onRejected()
    } catch (e) {
      notifyError(e)
    } finally {
      setBusyAction(null)
    }
  }
  // Editing goes through the tree-file PUT, which keeps the file pending.
  const saveEdit = async () => {
    setSaving(true)
    try {
      await saveTreeFile(rel, draft)
      kd.clear()
      setEditedText(draft)
      setEditing(false)
      notifyOk(t('knowledge.saved'))
      onChanged()
    } catch (e) {
      notifyError(e, t('knowledge.save-failed'))
    } finally {
      setSaving(false)
    }
  }
  return (
    <>
      <div className="knowledge-reader-head">
        <div className="knowledge-reader-title">
          <h2>{file.name}</h2>
          <Group gap="xs">
            <span className="kn-pill">{t('knowledge.pending.kind-file')}</span>
            {expired ? (
              <span className="kn-pill amber">{t('knowledge.pending.expired-tag')}</span>
            ) : (
              <RagPill state="waiting" />
            )}
          </Group>
        </div>
        <Crumbs items={crumbs} />
        <Group gap="xs">
          {!editing ? (
            <>
              <Button size="sm" className="kn-btn-pri" disabled={busy} onClick={() => {
                setDraft(kd.stored() ?? shownText)
                setEditing(true)
              }}>
                {t('knowledge.edit')}
              </Button>
              <Button size="sm" className="kn-btn-pri" disabled={busy} aria-busy={busyAction === 'approve'} onClick={() => void decide(true)}>
                {busyAction === 'approve' ? t('knowledge.pending.approving') : t(expired ? 'knowledge.pending.file-reapprove' : 'knowledge.pending.file-approve')}
              </Button>
              <Button size="sm" className="kn-btn-dan" disabled={busy} aria-busy={busyAction === 'reject'} onClick={() => void decide(false)}>
                {busyAction === 'reject' ? t('knowledge.rejecting') : t('knowledge.reject')}
              </Button>
            </>
          ) : null}
        </Group>
      </div>
      {editing ? (
        <div className="kn-editor">
          <Textarea
            value={draft}
            onChange={(e) => setDraft(e.currentTarget.value)}
            aria-label={t('knowledge.edit-aria')}
          />
          <Group gap="xs">
            <Button size="sm" className="kn-btn-pri" disabled={saving} aria-busy={saving} onClick={() => void saveEdit()}>
              {saving ? t('knowledge.saving') : t('knowledge.save')}
            </Button>
            <Button
              size="sm"
              className="kn-btn-dark"
              disabled={saving}
              onClick={() => {
                kd.clear()
                setDraft('')
                setEditing(false)
              }}
            >
              {t('knowledge.cancel')}
            </Button>
          </Group>
        </div>
      ) : (
        <div className="knowledge-scroll knowledge-reader-scroll">
          <div className="knowledge-reader-body">
            <Markdown text={shownText} />
          </div>
        </div>
      )}
    </>
  )
}
