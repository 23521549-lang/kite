import { Badge, Button, FileInput, Group, Modal, SegmentedControl, Stack, Text, Textarea, TextInput } from '@mantine/core'
import {
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconFileText,
  IconFolder,
  IconFolderOpen,
  IconPencil,
  IconRefresh,
  IconSearch,
  IconUpload,
  IconX,
} from '@tabler/icons-react'
import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { Markdown } from '../components/common'
import { go } from '../router'
import { attempt, notifyError, notifyOk, useLoad } from '../util'
import {
  ALLOWED_EXTS,
  MAX_FILE_BYTES,
  approveLesson,
  getTreeFileText,
  lessonCrumb,
  lessonDisplayName,
  loadKnowledgePage,
  rejectLesson,
  repoNameFor,
  saveTreeFile,
  treeFiles,
  uploadTreeFiles,
  type PendingLesson,
  type TreeNode,
} from './Knowledge.api'
import {
  filterPendingGroups,
  foldSearch,
  groupPendingByRepo,
} from './KnowledgePending'
import './Knowledge.css'

type Selection = { kind: 'file'; path: string } | { kind: 'pending'; id: string } | null

function parseSelection(parts: string[]): Selection {
  // New links: /knowledge/file/<encodeURIComponent(rel-path)> and
  // /knowledge/pending/<entry-id>. Old /knowledge/doc/<doc_id> links no
  // longer resolve — docs are tree files now, not /api/knowledge docs.
  if (parts[0] === 'file' && parts[1]) {
    try {
      return { kind: 'file', path: decodeURIComponent(parts[1]) }
    } catch {
      return null
    }
  }
  if (parts[0] === 'pending' && parts[1]) return { kind: 'pending', id: parts[1] }
  return null
}

function countFiles(node: TreeNode): number {
  if (node.kind === 'file') return 1
  return (node.children ?? []).reduce((n, c) => n + countFiles(c), 0)
}

function nodeKey(node: TreeNode): string {
  return node.path ?? node.name
}

/** Prune the tree to files whose name matches `q` (empty query keeps everything). */
function filterTree(node: TreeNode, q: string): TreeNode | null {
  if (node.kind === 'file') return foldSearch(node.name).includes(q) ? node : null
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

export default function Knowledge({ parts }: { parts: string[] }) {
  const selection = parseSelection(parts)
  const page = useLoad(loadKnowledgePage, [])
  const data = page.data
  const tree = data?.tree
  const pending = data?.pending ?? []
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set(['kite', 'Kiến thức', 'Bài học']))
  const [uploadOpen, setUploadOpen] = useState(false)
  // Two pill tabs at the top of the tree frame (Thuận, 30/11): "Kiến thức"
  // shows the approved tree, "Chờ duyệt" shows only unapproved lessons
  // grouped by repo. The reader never changes with the tab — only the tree
  // does. A pending URL opens the pending tab; a file URL opens the
  // knowledge tab.
  const [tab, setTab] = useState<'knowledge' | 'pending'>(() =>
    selection?.kind === 'pending' ? 'pending' : 'knowledge',
  )

  const refresh = async () => {
    try {
      page.setData(await loadKnowledgePage())
    } catch (e) {
      notifyError(e)
    }
  }

  const selKind = selection?.kind
  useEffect(() => {
    if (selKind === 'pending') setTab('pending')
    else if (selKind === 'file') setTab('knowledge')
  }, [selKind])

  const pendingGroups = useMemo(() => groupPendingByRepo(pending), [pending])

  // The pending list is short: when its tab opens, every repo folder opens
  // with it, so all waiting lessons are visible at a glance.
  useEffect(() => {
    if (tab !== 'pending') return
    setExpanded((prev) => {
      const next = new Set(prev)
      next.add('cho-duyet')
      for (const g of pendingGroups) next.add(`pending-repo:${g.repo}`)
      return next
    })
  }, [tab, pendingGroups])

  const q = foldSearch(query.trim())
  const shownGroups = useMemo(() => filterPendingGroups(pendingGroups, query), [pendingGroups, query])
  const shownTree = useMemo(() => {
    if (!tree) return tree
    if (!q) return tree
    return filterTree(tree, q)
  }, [tree, q])
  const files = useMemo(() => (tree ? treeFiles(tree) : []), [tree])

  // While searching, every matching branch opens so results are visible.
  const expandedKeys = useMemo(() => {
    if (!q) return expanded
    const all = new Set<string>(['kite', 'Kiến thức', 'Bài học', 'cho-duyet'])
    if (shownTree) collectKeys(shownTree, all)
    for (const g of shownGroups) all.add(`pending-repo:${g.repo}`)
    return all
  }, [q, expanded, shownTree, shownGroups])

  const toggle = (key: string) =>
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })

  const selFile =
    selection?.kind === 'file' ? (files.find((f) => f.path === selection.path) ?? null) : null
  const selPending = selection?.kind === 'pending' ? (pending.find((p) => p.id === selection.id) ?? null) : null
  const selKey = selection?.kind === 'file' ? `file:${selection.path}` : selection?.kind === 'pending' ? `pending:${selection.id}` : null

  const row = (
    key: string,
    depth: number,
    opts: {
      icon: ReactNode
      label: string
      count?: number
      badge?: ReactNode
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
      <span className="kn-row-label">{opts.label}</span>
      {opts.badge}
      {opts.count !== undefined ? <span className="kn-count">{opts.count}</span> : null}
    </button>
  )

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
    return (
      <span key={key}>
        {row(key, depth, {
          icon: open ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
          label: node.name,
          count: countFiles(node),
          bold: true,
          chevron: open ? 'open' : 'closed',
          onClick: () => toggle(key),
        })}
        {open && (node.children ?? []).map((c) => renderNode(c, depth + 1))}
      </span>
    )
  }

  /** The pending tree: root "Chờ duyệt" → one folder per repo → its lessons. */
  const renderPendingTree = (): ReactNode => {
    const key = 'cho-duyet'
    const open = expandedKeys.has(key)
    return (
      <>
        {row(key, 0, {
          icon: open ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
          label: 'Chờ duyệt',
          count: pending.length,
          bold: true,
          chevron: open ? 'open' : 'closed',
          onClick: () => toggle(key),
        })}
        {open &&
          shownGroups.map((group) => {
            const gkey = `pending-repo:${group.repo}`
            const gopen = expandedKeys.has(gkey)
            return (
              <span key={gkey}>
                {row(gkey, 1, {
                  icon: gopen ? <IconFolderOpen size={16} /> : <IconFolder size={16} />,
                  label: group.repoName,
                  count: group.lessons.length,
                  bold: true,
                  chevron: gopen ? 'open' : 'closed',
                  onClick: () => toggle(gkey),
                })}
                {gopen &&
                  group.lessons.map((p) =>
                    row(`pending:${p.id}`, 2, {
                      icon: <IconFileText size={15} />,
                      label: lessonDisplayName(p),
                      selected: selKey === `pending:${p.id}`,
                      badge: (
                        <Badge color="yellow" variant="light" size="xs">
                          Chờ duyệt
                        </Badge>
                      ),
                      onClick: () => go(`/knowledge/pending/${p.id}`),
                    }),
                  )}
              </span>
            )
          })}
        {open && shownGroups.length === 0 ? (
          <div className="kn-empty">
            {pending.length === 0
              ? 'Chưa có bài chờ duyệt.'
              : 'Không tìm thấy bài chờ duyệt nào khớp.'}
          </div>
        ) : null}
      </>
    )
  }

  return (
    <div className="knowledge-page">
      <div className="knowledge-head">
        <h1>Kiến thức</h1>
        <Group gap="xs">
          <Button variant="default" size="sm" leftSection={<IconRefresh size={15} />} onClick={() => void refresh()}>
            Tải lại
          </Button>
          <Button size="sm" leftSection={<IconUpload size={15} />} onClick={() => setUploadOpen(true)}>
            Nạp file
          </Button>
        </Group>
      </div>
      <div className="knowledge-body">
        <aside className="knowledge-panel knowledge-tree">
          <div className="knowledge-tree-tabs">
            <SegmentedControl
              fullWidth
              radius="xl"
              size="sm"
              value={tab}
              onChange={(value) => setTab(value as 'knowledge' | 'pending')}
              data={[
                { value: 'knowledge', label: 'Kiến thức' },
                {
                  value: 'pending',
                  // The count is the real pending-list length from the back
                  // end (loadKnowledgePage), never invented.
                  label: (
                    <>
                      Chờ duyệt <span className="kn-tab-count">{pending.length}</span>
                    </>
                  ),
                },
              ]}
            />
          </div>
          <div className="knowledge-tree-search">
            <TextInput
              placeholder={tab === 'pending' ? 'Tìm bài chờ duyệt…' : 'Tìm theo tên file…'}
              leftSection={<IconSearch size={15} />}
              value={query}
              onChange={(e) => setQuery(e.currentTarget.value)}
            />
          </div>
          <div className="knowledge-scroll knowledge-tree-body">
            {!data && page.loading ? (
              <Text size="sm" c="dimmed" p="sm">
                Đang tải…
              </Text>
            ) : page.error && !data ? (
              <Text size="sm" c="red" p="sm">
                Không tải được: {page.error}
              </Text>
            ) : tab === 'pending' ? (
              renderPendingTree()
            ) : shownTree ? (
              <>
                {row('kite', 0, {
                  icon: <IconFolder size={16} />,
                  label: 'kite',
                  count: files.length,
                  bold: true,
                  chevron: expandedKeys.has('kite') ? 'open' : 'closed',
                  onClick: () => toggle('kite'),
                })}
                {expandedKeys.has('kite') && (
                  <>
                    {(shownTree.children ?? []).map((branch) => (
                      <span key={nodeKey(branch)}>
                        {renderNode(branch, 1)}
                        {branch.path === 'Bài học' && branch.children?.length === 0 ? (
                          <div className="kn-empty">Chưa có bài học nào.</div>
                        ) : null}
                        {branch.path === 'Kiến thức' && branch.children?.length === 0 ? (
                          <div className="kn-empty">Chưa có tài liệu nào.</div>
                        ) : null}
                      </span>
                    ))}
                    {shownTree.note ? <div className="kn-empty">{shownTree.note}</div> : null}
                  </>
                )}
              </>
            ) : (
              <div className="kn-empty">Không tìm thấy file nào khớp.</div>
            )}
          </div>
        </aside>
        <section className="knowledge-panel knowledge-reader">
          {!selection ? (
            <div className="knowledge-empty-reader">Chọn một file .md trong cây để xem nội dung.</div>
          ) : selection.kind === 'file' ? (
            selFile ? (
              <FileReader
                key={selFile.path}
                node={selFile}
                onChanged={() => void refresh()}
              />
            ) : (
              <div className="knowledge-empty-reader">Không có file này — có thể file đã bị xóa.</div>
            )
          ) : selPending ? (
            <PendingReader
              pending={selPending}
              onApproved={(fileRel) => {
                // The lesson is now a file in the knowledge tree: show that
                // tree so the new file is visible under its repo.
                setTab('knowledge')
                void refresh()
                go(`/knowledge/file/${encodeURIComponent(fileRel)}`)
              }}
              onRejected={() => {
                void refresh()
                go('/knowledge')
              }}
            />
          ) : (
            <div className="knowledge-empty-reader">Không có mục chờ duyệt này — có thể mục đã được xử lý.</div>
          )}
        </section>
      </div>
      <UploadDialog
        opened={uploadOpen}
        onClose={() => setUploadOpen(false)}
        onUploaded={(firstFile) => {
          setUploadOpen(false)
          void refresh()
          if (firstFile) go(`/knowledge/file/${encodeURIComponent(firstFile)}`)
        }}
      />
    </div>
  )
}

function RagPill({ state }: { state: 'in' | 'waiting' | 'not-in' }) {
  if (state === 'in')
    return (
      <Badge color="teal" variant="light">
        Đã vào RAG
      </Badge>
    )
  if (state === 'waiting')
    return (
      <Badge color="yellow" variant="light">
        Chưa vào RAG — chờ duyệt
      </Badge>
    )
  return (
    <Badge color="gray" variant="light">
      Chưa vào RAG
    </Badge>
  )
}

function Crumbs({ items }: { items: string[] }) {
  return (
    <div className="kn-crumbs">
      {items.map((it, i) => (
        <span key={i}>
          {i > 0 ? ' › ' : ''}
          {i === items.length - 1 ? <b>{it}</b> : it}
        </span>
      ))}
    </div>
  )
}

function approvalLabel(status?: string): { pill: 'in' | 'waiting' | 'not-in'; text: string } {
  if (status === 'approved') return { pill: 'in', text: 'Đã duyệt' }
  if (status === 'pending') return { pill: 'waiting', text: 'Chờ duyệt' }
  if (status === 'expired') return { pill: 'not-in', text: 'Đã hết hạn' }
  if (status === 'rejected') return { pill: 'not-in', text: 'Đã từ chối' }
  return { pill: 'not-in', text: status ?? '' }
}

function FileReader({ node, onChanged }: { node: TreeNode; onChanged: () => void }) {
  const rel = node.path ?? node.name
  const md = useLoad(() => getTreeFileText(rel), [rel])
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  useEffect(() => {
    setEditing(false)
    setDraft('')
  }, [rel])

  const parts = rel.split('/')
  const crumbs = ['kite', parts[0] === 'Kiến thức' ? 'Kiến thức' : 'Bài học', ...(parts.length > 2 ? [parts[1]] : []), node.name]
  const approval = approvalLabel(node.approval_status)

  const saveEdit = async () => {
    setSaving(true)
    try {
      await saveTreeFile(rel, draft)
      notifyOk('Đã lưu nội dung mới')
      setEditing(false)
      md.reload()
      onChanged()
    } catch (e) {
      // Keep the draft and say why it failed.
      notifyError(e, 'Chưa lưu được')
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
          {node.chunk_count !== undefined ? ` · ${node.chunk_count} đoạn` : ''}
          {node.embedding_status ? ` · Nhúng: ${node.embedding_status}` : ''}
        </div>
        <Group gap="xs">
          {!editing ? (
            <Button
              size="sm"
              variant="light"
              leftSection={<IconPencil size={15} />}
              disabled={!md.data}
              onClick={() => {
                setDraft(md.data ?? '')
                setEditing(true)
              }}
            >
              Chỉnh sửa
            </Button>
          ) : null}
        </Group>
      </div>
      {editing ? (
        <div className="kn-editor">
          <Textarea
            value={draft}
            onChange={(e) => setDraft(e.currentTarget.value)}
            styles={{
              root: { flex: 1, minHeight: 0, display: 'flex' },
              input: { flex: 1, fontFamily: 'JetBrains Mono, monospace', fontSize: 13, lineHeight: 1.6 },
            }}
          />
          <Group gap="xs">
            <Button size="sm" loading={saving} onClick={() => void saveEdit()}>
              Lưu
            </Button>
            <Button
              size="sm"
              variant="default"
              disabled={saving}
              onClick={() => {
                setDraft('')
                setEditing(false)
              }}
            >
              Hủy
            </Button>
          </Group>
        </div>
      ) : (
        <div className="knowledge-scroll">
          <div className="knowledge-reader-body">
            {!md.data ? (
              <Text size="sm" c="dimmed">
                {md.error ? `Không tải được nội dung: ${md.error}` : 'Đang tải…'}
              </Text>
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
  onRejected,
}: {
  pending: PendingLesson
  onApproved: (fileRel: string) => void
  onRejected: () => void
}) {
  const [busy, setBusy] = useState(false)
  const decide = async (approve: boolean) => {
    setBusy(true)
    try {
      const res = await attempt(
        () => (approve ? approveLesson(pending.id) : rejectLesson(pending.id)),
        approve ? 'Đã duyệt bài học' : 'Đã từ chối bài học',
      )
      if (res === undefined) return
      if (!approve) {
        onRejected()
        return
      }
      // After approval the lesson is a new file in the tree: open it.
      const fileRel = (res as { file?: string }).file
      if (fileRel) onApproved(fileRel)
      else onRejected()
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <div className="knowledge-reader-head">
        <div className="knowledge-reader-title">
          <h2>Bài học chờ duyệt</h2>
          <RagPill state="waiting" />
        </div>
        <Crumbs items={['kite', 'Bài học', repoNameFor(pending.repo), lessonCrumb(pending)]} />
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
          <Button size="sm" color="teal" leftSection={<IconCheck size={15} />} loading={busy} onClick={() => void decide(true)}>
            Duyệt bài học
          </Button>
          <Button size="sm" variant="light" color="red" leftSection={<IconX size={15} />} loading={busy} onClick={() => void decide(false)}>
            Từ chối
          </Button>
        </Group>
      </div>
      <div className="knowledge-scroll">
        <div className="knowledge-reader-body">
          <Markdown text={pending.text} />
        </div>
      </div>
    </>
  )
}

function UploadDialog({
  opened,
  onClose,
  onUploaded,
}: {
  opened: boolean
  onClose: () => void
  onUploaded: (firstFile: string | null) => void
}) {
  const [files, setFiles] = useState<File[] | undefined>(undefined)
  const [uploading, setUploading] = useState(false)

  const submit = async () => {
    if (!files?.length) {
      notifyError('Chưa chọn file.')
      return
    }
    setUploading(true)
    try {
      const report = await uploadTreeFiles(files)
      const ok = report.results.filter((r) => r.ok)
      const failed = report.results.filter((r) => !r.ok)
      const splitFiles = ok.flatMap((r) => r.files ?? [])
      if (ok.length) {
        notifyOk(
          `Đã nạp ${ok.length} file → ${splitFiles.length} file .md${failed.length ? `; ${failed.length} file lỗi` : ''}`,
        )
      }
      for (const f of failed) notifyError(`${f.filename}: ${f.error ?? 'lỗi không rõ'}`)
      if (ok.length) {
        setFiles(undefined)
        onUploaded(splitFiles[0] ?? null)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setUploading(false)
    }
  }

  return (
    <Modal opened={opened} onClose={onClose} title="Nạp file vào kho kiến thức" centered size="md">
      <Stack gap="xs">
        <FileInput
          label="File"
          placeholder="Chọn file .md, .txt, .docx, .pdf hoặc .pptx"
          accept={ALLOWED_EXTS.join(',')}
          multiple
          clearable
          value={files}
          onChange={setFiles}
          required
        />
        <Text size="xs" c="dimmed">
          Nạp nhiều file một lần. Máy chủ chuyển mỗi file sang Markdown rồi tách thành nhiều file .md,
          một file mỗi mục (theo tiêu đề); file quét (ít chữ) sẽ được chuyển lại bằng Docling.
        </Text>
        <Text size="xs" c="dimmed">
          Tối đa {MAX_FILE_BYTES / 1024 / 1024} MB mỗi file.
        </Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Đóng
          </Button>
          <Button leftSection={<IconUpload size={16} />} disabled={!files?.length || uploading} loading={uploading} onClick={() => void submit()}>
            Nạp file
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}
