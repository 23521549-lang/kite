// Trang Môi trường (UI rebuild): mỗi môi trường là một khung trong lưới
// 3/2/1 cột; khung Mặc định đứng đầu, không gắn repo. Mỗi khung hiện tên,
// loại, repo, nhánh + HEAD, trạng thái sạch/bẩn, 4 ô số liệu (Phiên chat tĩnh,
// Task -> Chat, Bài học -> Kiến thức, Số node) và menu ⋯ mở lên trên.
// Ngữ cảnh mở bằng modal 4 dòng (Codemap / Bài học áp dụng / Mô tả / Repo).
// Detail route /environments/<id> giữ nguyên các tab cũ (Overview |
// Sessions & Tasks | Context | Lessons). Không hiện chi tháng.
import {
  Alert,
  Badge,
  Button,
  Card,
  Code,
  Grid,
  Group,
  Modal,
  PasswordInput,
  ScrollArea,
  Select,
  Stack,
  Table,
  Tabs,
  Text,
  Textarea,
  TextInput,
} from '@mantine/core'
import {
  IconFolder,
  IconRefresh,
  IconSearch,
} from '@tabler/icons-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import './Environments.css'
import {
  createEnvironmentFull,
  codemapBuiltAtOf,
  envCounts,
  fetchContextBundle,
  isDefaultEnv,
  kindLabel,
  knowledgeUrlForEnv,
  loadDeleteBlockers,
  loadEnvironments,
  localRepoName,
  nodeCountOfCard,
  openChatForEnv,
  removeEnvironment,
  splitLesson,
  type CreateEnvInput,
  type DeleteBlockers,
  type EnvCardRow,
  type EnvContextData,
} from './Environments.api'
import {
  approveExperience,
  approvePendingLesson,
  createChatSession,
  deleteEnvironmentPat,
  envDisplayName,
  envLastSync,
  envLessonCount,
  envRepoLabel,
  getEnvContext,
  getExperience,
  getExperienceDiff,
  getRepoMemory,
  getRepoStatus,
  listChatSessions,
  listSessionMoves,
  rebuildCodemap,
  rejectExperience,
  rejectPendingLesson,
  saveEnvDescription,
  saveEnvironmentPat,
  syncEnvironment,
  type EnvironmentRow,
  type ExperienceDoc,
  type KiteChatSession,
  type RepoMemory,
  type RepoStatus,
  type SessionMove,
  type TaskRow,
} from '../api'
import { ConfirmButton, Empty, KeyValue, Loading, Page, StateBadge } from '../components/common'
import { useT } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { envCreateDraftKey, envDescDraftKey, envPatDraftKey } from '../formDraft'
import { useFormDraft } from '../useFormDraft'
import { envDescriptionErrorCode, envDescriptionLength } from './envDescriptionValidation'
import { go } from '../router'
import { attempt, fmtTime, notifyError, num, toDate, useLoad } from '../util'
import { get } from '../api'

export default function Environments({ parts }: { parts: string[] }) {
  const t = useT()
  const id = parts[0] ?? null
  const tab = parts[1] ?? 'overview'
  const { data, error, reload } = useLoad(() => loadEnvironments(), [])
  const envs = data ?? null
  const [createOpen, setCreateOpen] = useState(parts[0] === 'new')
  useEffect(() => {
    if (parts[0] === 'new') setCreateOpen(true)
  }, [parts[0]])
  const env = id && id !== 'new' ? envs?.find((e) => e.id === id) : null
  // The create modal needs no list data, so it is shared by the loading
  // shell below and the loaded list (a /environments/new deep link opens
  // it over the skeleton instead of waiting for the list fetch).
  const createModal = createOpen ? (
    <CreateEnvironmentModal
      onClose={() => {
        setCreateOpen(false)
        if (parts[0] === 'new') go('/environments')
      }}
      onCreated={(created) => {
        setCreateOpen(false)
        reload()
        go(`/environments/${encodeURIComponent(created.id)}`)
      }}
    />
  ) : null
  if (!envs) {
    if (error) return <Page title={t('env.title')}>{<Loading error={error} onRetry={reload} />}</Page>
    // First load in flight: skeleton shells shaped like the loaded page
    // (card grid for the list, tab frame for a detail deep link). The
    // real content — the Default-only empty state included — replaces
    // them the render the data lands; nothing delays it.
    if (id && id !== 'new') return <EnvDetailSkeleton id={id} tab={tab} />
    return (
      <div className="env-page">
        <Page
          title={t('env.title')}
          actions={
            <Button className="env-create-btn" onClick={() => setCreateOpen(true)}>
              {t('env.create')}
            </Button>
          }
        >
          <EnvGridSkeleton />
        </Page>
        {createModal}
      </div>
    )
  }
  if (id && id !== 'new' && !env)
    return (
      <Page title={t('env.title')}>
        <Alert color="yellow">{t('env.empty')}</Alert>
        <Button mt="md" variant="light" onClick={() => go('/environments')}>
          {t('env.detail-back')}
        </Button>
      </Page>
    )
  if (env) return <EnvDetail key={env.id} env={env} tab={tab} onChanged={reload} />
  return (
    <div className="env-page">
      <Page
        title={t('env.title')}
        actions={
          <Button className="env-create-btn" onClick={() => setCreateOpen(true)}>
            {t('env.create')}
          </Button>
        }
      >
        {envs.length <= 1 ? <Empty>{t('env.empty')}</Empty> : null}
        <Grid gap={14}>
          {envs.map((e) => (
            <Grid.Col key={e.id} span={{ base: 12, sm: 6, lg: 4 }}>
              <EnvCard env={e} onChanged={reload} />
            </Grid.Col>
          ))}
        </Grid>
      </Page>
      {createModal}
    </div>
  )
}

// Skeleton placeholders (Việc 4): pure-CSS shimmer bars shaped like the
// card grid / detail panels they stand in for — the same convention as
// Chat's HistorySkeleton. The bars are decorative (aria-hidden); each
// container carries role="status" so assistive tech still hears that the
// page is loading. They render only while data is in flight: once it
// lands (the Default-only list included) the real empty state replaces
// them in the same render, and reloads keep the previous data on screen.
function EnvCardSkeleton() {
  return (
    <div className="env-skel-card" aria-hidden="true">
      <div className="env-skel-card-head">
        <span className="env-skel env-skel-dot" />
        <span className="env-skel env-skel-name" style={{ width: '38%' }} />
        <span className="env-skel env-skel-chip" />
        <span className="env-skel env-skel-badge" />
      </div>
      <div className="env-skel-repo">
        <span className="env-skel env-skel-repolabel" />
        <span className="env-skel env-skel-repoval" style={{ width: '64%' }} />
      </div>
      <span className="env-skel env-skel-branch" />
      <span className="env-skel env-skel-clean" />
      <div className="env-skel-stats">
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className="env-skel-stat">
            <span className="env-skel env-skel-statlabel" style={{ width: `${52 + (i % 2) * 14}%` }} />
            <span className="env-skel env-skel-statval" style={{ width: '36%' }} />
          </div>
        ))}
      </div>
      <div className="env-spacer" />
      <div className="env-skel-card-foot">
        <span className="env-skel env-skel-footmeta" />
        <span className="env-skel env-skel-dots" />
      </div>
    </div>
  )
}

function EnvGridSkeleton() {
  const t = useT()
  return (
    <div role="status" aria-label={t('common.loading')}>
      <Grid gap={14}>
        {[0, 1, 2, 3, 4, 5].map((i) => (
          <Grid.Col key={i} span={{ base: 12, sm: 6, lg: 4 }}>
            <EnvCardSkeleton />
          </Grid.Col>
        ))}
      </Grid>
    </div>
  )
}

// Detail deep link while the list fetch is in flight: the real tab labels
// and back button (neither needs data), a title bar where the env name
// will land, and content bars in the active tab's panel.
function EnvDetailSkeleton({ id, tab }: { id: string; tab: string }) {
  const t = useT()
  const active = ['overview', 'sessions', 'context', 'lessons'].includes(tab) ? tab : 'overview'
  return (
    <Page
      title={<span className="env-skel env-skel-title" style={{ width: 180 }} aria-hidden="true" />}
      actions={
        <Button variant="light" onClick={() => go('/environments')}>
          {t('env.detail-back')}
        </Button>
      }
    >
      <Tabs
        value={active}
        onChange={(v) => v && go(`/environments/${encodeURIComponent(id)}${v === 'overview' ? '' : `/${v}`}`)}
      >
        <Tabs.List>
          <Tabs.Tab value="overview">{t('env.detail-overview')}</Tabs.Tab>
          <Tabs.Tab value="sessions">{t('env.detail-sessions-tasks')}</Tabs.Tab>
          <Tabs.Tab value="context">{t('env.detail-context')}</Tabs.Tab>
          <Tabs.Tab value="lessons">{t('env.detail-lessons')}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value={active} pt="sm">
          <div className="env-skel-panel">
            <Loading variant="detail" rows={4} />
          </div>
        </Tabs.Panel>
      </Tabs>
    </Page>
  )
}

// Generic line/table loadings in the tabs below use the shared Loading
// skeleton variants (components/common.tsx, Agent V4-5); the skeletons
// here are only the shapes no shared variant matches — the card grid,
// the detail tab frame, and the context-modal row frames.

// Context-modal list skeleton: the four .env-ctx-row frames with bars
// where their titles/summaries land (the real rows would otherwise claim
// "no codemap / 0 lessons" before the bundle arrives).
function EnvCtxListSkeleton() {
  const t = useT()
  return (
    <Stack gap="xs" role="status" aria-label={t('common.loading')}>
      {[0, 1, 2, 3].map((i) => (
        <div key={i} className="env-skel-ctxrow" aria-hidden="true">
          <div className="env-skel-rowmain">
            <span className="env-skel env-skel-line" style={{ width: `${30 + i * 7}%` }} />
            <span className="env-skel env-skel-line" style={{ width: `${48 + i * 6}%` }} />
          </div>
        </div>
      ))}
    </Stack>
  )
}

type MenuPos = { top?: number; bottom?: number; left: number }

function EnvCard({
  env,
  onChanged,
}: {
  env: EnvCardRow
  onChanged: () => Promise<void>
}) {
  const t = useT()
  const isDefault = isDefaultEnv(env)
  const counts = envCounts(env)
  // D4: thẻ Local lấy tên thư mục làm dòng Repo (envRepoLabel không lấy path).
  const repoLabel = envRepoLabel(env) ?? localRepoName(env)
  const menuBtnRef = useRef<HTMLButtonElement>(null)
  const [menu, setMenu] = useState<MenuPos | null>(null)
  const [modal, setModal] = useState<'context' | 'delete' | 'pat' | 'desc' | null>(null)
  const [syncing, setSyncing] = useState(false)
  const [rebuilding, setRebuilding] = useState(false)
  // SYN: "Số node" + ngày cập nhật codemap lấy thẳng từ env_card
  // (node_count / codemap_built_at) — KHÔNG còn GET .../context riêng cho
  // mỗi thẻ. Chưa build / graph hỏng / Default không repo -> "—", không bịa số.
  const nodes = nodeCountOfCard(env)

  function openMenu() {
    const r = menuBtnRef.current?.getBoundingClientRect()
    if (!r) return
    const width = 210
    const height = 320
    const left = Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8))
    // Như demo: mở xuống dưới khi đủ chỗ (hoặc chỗ dưới >= chỗ trên),
    // ngược lên trên khi thiếu chỗ phía dưới.
    const spaceBelow = window.innerHeight - r.bottom - 6 - 8
    const spaceAbove = r.top - 6 - 8
    if (spaceBelow >= height || spaceBelow >= spaceAbove) setMenu({ top: r.bottom + 6, left })
    else setMenu({ bottom: window.innerHeight - r.top + 6, left })
  }

  useEffect(() => {
    if (!menu) return
    const close = () => setMenu(null)
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenu(null)
    }
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
      window.removeEventListener('keydown', onKey)
    }
  }, [menu])

  async function openChat() {
    // Fetch the session list at click time, not on page mount: the list
    // is only needed for this open-or-create decision, a mount-time copy
    // goes stale (a session created since would be missed and a
    // duplicate created), and the mount fetch was wasted entirely on
    // detail-route landings. A failed fetch falls back to "no sessions"
    // — the same path the old mount-time catch took.
    const sessions = await listChatSessions().catch(() => [] as KiteChatSession[])
    const sid = await attempt(() => openChatForEnv(env.id, sessions))
    if (sid) go(`/chat/${encodeURIComponent(sid)}`)
  }

  async function doSync() {
    setMenu(null)
    setSyncing(true)
    await attempt(() => syncEnvironment(env.id), t('env.sync-done'))
    setSyncing(false)
    onChanged()
  }

  async function doRebuild() {
    setMenu(null)
    setRebuilding(true)
    await attempt(() => rebuildCodemap(env.id), t('env.rebuild-sent'))
    setRebuilding(false)
    onChanged()
  }

  // Chân thẻ (demo): Mặc định -> "Mặc định"; có codemap -> "Codemap cập nhật DD/MM".
  const builtAt = codemapBuiltAtOf(env)
  const footText = isDefault
    ? t('env.default-name')
    : builtAt
      ? t('env.codemap-updated', { date: formatDayMonth(builtAt) })
      : ''

  return (
    <Card withBorder className="env-card">
      <div className="env-card-head">
        <span className={`env-status-dot ${env.clean === false ? 'dirty' : 'on'}`} aria-hidden="true" />
        <span className="env-name" title={isDefault ? t('env.default-name') : envDisplayName(env)}>
          {isDefault ? t('env.default-name') : envDisplayName(env)}
        </span>
        <span className={`env-kind-chip ${isDefault ? 'default' : env.kind === 'local' ? 'local' : ''}`}>
          {kindLabel(env)}
        </span>
        <span className={`env-status-badge ${env.clean === false ? 'dirty' : 'clean'}`}>
          {env.clean === false ? t('env.not-clean') : t('env.clean-badge')}
        </span>
      </div>
      <div className="env-repo-line">
        <div className="env-repo-label">Repo</div>
        {repoLabel ? (
          <div className="env-repo-val env-mono" title={repoLabel}>
            {repoLabel}
          </div>
        ) : (
          <div className="env-repo-val empty">{t('env.no-repo')}</div>
        )}
      </div>
      <div className="env-branch-line">
        {env.branch ? (
          <>
            <span className="env-bname env-mono">{env.branch}</span>
            <span>HEAD</span>
            <span className="env-head">{env.head ? env.head.slice(0, 7) : '—'}</span>
          </>
        ) : (
          <span>{t('env.no-branch')}</span>
        )}
      </div>
      <div className={`env-clean-line ${env.clean === false ? 'dirty' : 'clean'}`}>
        <span className="env-cdot" />
        {env.clean === false
          ? t('env.dirty-line')
          : env.clean === true
            ? t('env.clean-line')
            : t('env.clean-badge')}
      </div>
      <Grid mt={12} gap={10}>
        <Grid.Col span={6}>
          <div className="env-stat">
            <span className="env-stat-label">{t('env.chat-sessions')}</span>
            <span className="env-stat-value">{num(counts.sessions)}</span>
          </div>
        </Grid.Col>
        <Grid.Col span={6}>
          <button
            type="button"
            className="env-stat env-stat-btn"
            aria-label={t('env.sessions-tasks-aria')}
            onClick={openChat}
          >
            <span className="env-stat-label">Task</span>
            <span className="env-stat-value">{num(counts.tasks)}</span>
          </button>
        </Grid.Col>
        <Grid.Col span={6}>
          <div className="env-stat">
            <span className="env-stat-label">{t('env.node-count')}</span>
            <span className="env-stat-value">{nodes === null ? '—' : num(nodes)}</span>
          </div>
        </Grid.Col>
        <Grid.Col span={6}>
          <button
            type="button"
            className="env-stat env-stat-btn"
            aria-label={t('env.lessons-aria')}
            onClick={() => go(knowledgeUrlForEnv())}
          >
            <span className="env-stat-label">{t('env.detail-lessons')}</span>
            <span className="env-stat-value">{num(counts.lessons)}</span>
          </button>
        </Grid.Col>
      </Grid>
      <div className="env-spacer" />
      <div className="env-card-foot">
        <span className="env-foot-meta">{footText}</span>
        <div className="env-menu-wrap">
          <button
            type="button"
            ref={menuBtnRef}
            className="env-btn-dots"
            aria-label={t('env.menu-aria')}
            aria-expanded={!!menu}
            onClick={() => (menu ? setMenu(null) : openMenu())}
          >
            ⋯
          </button>
        </div>
      </div>
      {menu ? (
        <>
          <div style={{ position: 'fixed', inset: 0, zIndex: 399 }} onClick={() => setMenu(null)} />
          <div
            className="env-menu"
            style={{ left: menu.left, ...(menu.bottom !== undefined ? { bottom: menu.bottom } : { top: menu.top }) }}
          >
            <button
              type="button"
              onClick={() => {
                setMenu(null)
                go(`/environments/${encodeURIComponent(env.id)}`)
              }}
            >
              {t('env.view-detail')}
            </button>
            <button
              type="button"
              onClick={() => {
                setMenu(null)
                setModal('context')
              }}
            >
              {t('env.detail-context')}
            </button>
            <div className="env-menu-sep" />
            <button type="button" disabled={isDefault || syncing} title={isDefault ? t('env.menu.sync-default') : undefined} onClick={doSync}>
              {t('env.sync')}
            </button>
            <button
              type="button"
              disabled={isDefault || env.kind !== 'github'}
              title={
                isDefault
                  ? t('env.menu.pat-default')
                  : env.kind !== 'github'
                    ? t('env.menu.pat-github-only')
                    : undefined
              }
              onClick={() => {
                setMenu(null)
                setModal('pat')
              }}
            >
              {t('env.pat-manage')}
            </button>
            <button
              type="button"
              disabled={isDefault}
              title={isDefault ? t('env.menu.desc-default') : undefined}
              onClick={() => {
                setMenu(null)
                setModal('desc')
              }}
            >
              {t('env.desc-edit')}
            </button>
            <button type="button" disabled={isDefault || rebuilding} title={isDefault ? t('env.menu.rebuild-default') : undefined} onClick={doRebuild}>
              {t('env.rebuild-codemap')}
            </button>
            <div className="env-menu-sep" />
            <button
              type="button"
              className="env-menu-danger"
              disabled={isDefault}
              title={isDefault ? t('env.menu.delete-default') : undefined}
              onClick={() => {
                setMenu(null)
                setModal('delete')
              }}
            >
              {t('env.menu-delete')}
            </button>
          </div>
        </>
      ) : null}
      {modal === 'context' ? <ContextModal env={env} onClose={() => setModal(null)} /> : null}
      {modal === 'pat' ? (
        <PatModal env={env} onClose={() => setModal(null)} onChanged={onChanged} />
      ) : null}
      {modal === 'desc' ? (
        <DescModal env={env} onClose={() => setModal(null)} onChanged={onChanged} />
      ) : null}
      {modal === 'delete' ? (
        <DeleteModal env={env} onClose={() => setModal(null)} onChanged={onChanged} />
      ) : null}
    </Card>
  )
}

function RequiredMark() {
  return <span className="env-required">*</span>
}

// "27/11" từ built_at của codemap (epoch giây như toDate xử lý, hoặc ISO);
// không parse được -> ''.
function formatDayMonth(value: string | number): string {
  const d = toDate(value)
  if (!d) return ''
  return `${d.getDate()}/${d.getMonth() + 1}`
}

function CreateEnvironmentModal({
  onClose,
  onCreated,
}: {
  onClose: () => void
  onCreated: (env: EnvironmentRow) => void
}) {
  // Bản nháp form (fix-draft-language): rời trang đổi ngôn ngữ rồi quay
  // lại mở modal là còn nguyên giá trị đã nhập; tạo thành công mới xóa.
  const { initial: draftInitial, save: saveDraft, clear: clearDraft } = useFormDraft(envCreateDraftKey(), {
    kind: 'github' as 'github' | 'local',
    name: '',
    branch: 'main',
    url: '',
    path: '',
    pat: '',
    description: '',
  })
  const [kind, setKind] = useState<'github' | 'local'>(draftInitial.kind)
  const [name, setName] = useState(draftInitial.name)
  const [branch, setBranch] = useState(draftInitial.branch)
  const [url, setUrl] = useState(draftInitial.url)
  const [path, setPath] = useState(draftInitial.path)
  const [pat, setPat] = useState(draftInitial.pat)
  const [description, setDescription] = useState(draftInitial.description)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const t = useT()
  useEffect(() => {
    saveDraft({ kind, name, branch, url, path, pat, description })
  }, [kind, name, branch, url, path, pat, description, saveDraft])
  // Mô tả gửi đi là bản đã trim (createEnvironmentFull) nên validation
  // đếm trên bản trim; quá 2000 ký tự thì lỗi tại trường + khóa nút Tạo
  // (0 request) thay vì maxLength cắt lặng như trước.
  const descError = envDescriptionErrorCode(description.trim())
  // Nhánh bắt buộc khi GitHub (clone từ URL); với Local back end từ chối
  // branch khi không có URL nên ô Nhánh được ẩn hẳn (xem Environments.api.ts).
  const valid =
    name.trim() !== '' &&
    descError === null &&
    (kind === 'github' ? url.trim() !== '' && branch.trim() !== '' : path.trim() !== '')
  async function submit() {
    setBusy(true)
    setError(null)
    try {
      const input: CreateEnvInput = { name, kind, branch, url, path, pat, description }
      const { env, descriptionSaved } = await createEnvironmentFull(input)
      clearDraft()
      if (!descriptionSaved) {
        notifyError(t('env.created-desc-unsaved'))
      }
      onCreated(env)
    } catch (e) {
      setError(translateBeError(e instanceof Error ? e.message : String(e)))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal
      opened
      onClose={onClose}
      title={t('env.create')}
      size={620}
      centered
      classNames={{ content: 'env-modal-content env-create-modal', title: 'env-modal-title' }}
    >
      {/* gap 9 (demo 12): bù chiều cao dòng ghi chú PAT (F-03, +19,39px)
          — 5 khe × 3px = 15px. Đo thật 02/12 (dist + Chrome, 1440×900):
          modal cao 543,83px, demo 544,5px (lệch −0,67px, trong ±2px). */}
      <Stack gap={9}>
        {error ? <Alert color="red">{error}</Alert> : null}
        <TextInput
          label={
            <span>
              {t('env.create-name')} <RequiredMark />
            </span>
          }
          placeholder="vd: billing-api"
          value={name}
          onChange={(e) => setName(e.currentTarget.value)}
        />
        {kind === 'github' ? (
          <div className="env-form-row">
            <Select
              label={
                <span>
                  {t('env.form-kind')} <RequiredMark />
                </span>
              }
              data={[
                { value: 'github', label: 'GitHub' },
                { value: 'local', label: 'Local' },
              ]}
              value={kind}
              onChange={(v) => setKind(v === 'local' ? 'local' : 'github')}
              allowDeselect={false}
            />
            <TextInput
              label={
                <span>
                  {t('env.branch')} <RequiredMark />
                </span>
              }
              placeholder="main"
              value={branch}
              onChange={(e) => setBranch(e.currentTarget.value)}
            />
          </div>
        ) : (
          <Select
            label={
              <span>
                {t('env.form-kind')} <RequiredMark />
              </span>
            }
            data={[
              { value: 'github', label: 'GitHub' },
              { value: 'local', label: 'Local' },
            ]}
            value={kind}
            onChange={(v) => setKind(v === 'local' ? 'local' : 'github')}
            allowDeselect={false}
          />
        )}
        {kind === 'github' ? (
          <>
            <TextInput
              label={
                <span>
                  URL repo <RequiredMark />
                </span>
              }
              placeholder="https://github.com/23521549-lang/ten-repo"
              value={url}
              onChange={(e) => setUrl(e.currentTarget.value)}
            />
            <TextInput
              type="password"
              label="PAT"
              placeholder="ghp_…"
              description={t('env.pat-stored-note')}
              value={pat}
              onChange={(e) => setPat(e.currentTarget.value)}
            />
          </>
        ) : (
          <TextInput
            label={
              <span>
                {t('env.repo-path')} <RequiredMark />
              </span>
            }
            placeholder="/home/ubuntu/sweetpaw"
            description={t('env.form-path-desc-github')}
            value={path}
            onChange={(e) => setPath(e.currentTarget.value)}
            leftSection={<IconFolder size={16} />}
          />
        )}
        <TextInput
          label={t('env.desc-label')}
          placeholder={t('env.desc-placeholder')}
          value={description}
          onChange={(e) => setDescription(e.currentTarget.value)}
          error={
            descError
              ? t('env.description-error-max', { count: envDescriptionLength(description.trim()) })
              : undefined
          }
        />
        <Group justify="flex-end" className="env-modal-foot">
          <Button variant="default" size="md" onClick={onClose}>
            {t('env.form-cancel')}
          </Button>
          <Button disabled={busy || !valid} title={!busy && !valid ? t('env.create.reason') : undefined} aria-busy={busy} size="md" onClick={submit}>
            {busy ? t('env.creating') : t('env.create')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

type CtxView = 'list' | 'codemap' | 'lessons' | 'desc' | 'repo'

function ContextModal({ env, onClose }: { env: EnvironmentRow; onClose: () => void }) {
  const t = useT()
  const isDefault = isDefaultEnv(env)
  const [view, setView] = useState<CtxView>('list')
  const [query, setQuery] = useState('')
  const [rebuilding, setRebuilding] = useState(false)
  const bundle = useLoad(() => fetchContextBundle(env), [env.id])
  const ctx = bundle.data?.context ?? null
  const codemap = ctx?.codemap
  const lessons = bundle.data?.memory?.lessons ?? []
  const experience = bundle.data?.experience ?? null
  const description = (ctx?.description ?? env.description ?? '').trim()
  const repoLabel = envRepoLabel(env)
  const q = query.trim().toLowerCase()
  const filteredFiles = useMemo(() => {
    const files = codemap?.top_files ?? []
    if (!q) return files
    return files.filter((f) => f.path.toLowerCase().includes(q))
  }, [codemap, q])
  const filteredLessons = useMemo(() => {
    if (!q) return lessons
    return lessons.filter((l) => l.toLowerCase().includes(q))
  }, [lessons, q])
  const expShown =
    experience?.has_doc && (!q || (experience.content ?? '').toLowerCase().includes(q))

  function back() {
    setView('list')
    setQuery('')
  }

  return (
    <Modal
      opened
      onClose={onClose}
      title={t('env.context-title', { name: isDefault ? t('env.default-name') : envDisplayName(env) })}
      size="lg"
      classNames={{ content: 'env-modal-content' }}
    >
      {view !== 'list' ? (
        <Button variant="subtle" size="xs" mb="sm" onClick={back}>
          {t('env.back')}
        </Button>
      ) : null}
      {view === 'list' ? (
        bundle.loading && !bundle.data ? (
          <EnvCtxListSkeleton />
        ) : (
        <Stack gap="xs">
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('codemap')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Codemap
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed">
                {isDefault
                  ? t('env.ctx.default-codemap')
                  : codemap?.status === 'ready'
                    ? t('env.codemap-stats-short', { files: num(codemap.files), nodes: num(codemap.symbols.total) })
                    : codemap?.status === 'building'
                      ? t('env.context-codemap-building')
                      : codemap?.status === 'failed'
                        ? t('env.codemap-failed-short')
                        : t('env.codemap-not-built-short')}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('lessons')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                {t('env.lessons-applied')}
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed">
                {isDefault ? t('env.ctx.default-lessons') : t('env.lessons-count', { n: num(lessons.length) })}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('desc')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                {t('env.desc-label')}
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed" lineClamp={1}>
                {isDefault ? t('env.ctx.default-desc') : description || t('env.no-desc')}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('repo')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Repo
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed" lineClamp={1}>
                {isDefault ? t('env.ctx.default-repo') : (repoLabel ?? env.path ?? '—')}
              </Text>
            </span>
          </button>
        </Stack>
        )
      ) : null}
      {view === 'codemap' ? (
        <Stack gap="xs">
          {bundle.loading ? (
            <Loading variant="block" height={180} />
          ) : !codemap || codemap.status === 'none' ? (
            <Empty>{t('env.ctx.default-codemap')}</Empty>
          ) : codemap.status === 'not_built' ? (
            <Stack gap="xs">
              <Text size="sm" c="dimmed">
                {t('env.context-codemap-not-built')}
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  disabled={rebuilding || !codemap.graphify_available}
                  aria-busy={rebuilding}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), t('env.rebuild-sent'))
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  {rebuilding ? t('env.codemap-creating') : t('env.codemap-create')}
                </Button>
              </div>
              {!codemap.graphify_available ? (
                <Text size="sm" c="dimmed">
                  {t('env.context-codemap-unavailable')}
                </Text>
              ) : null}
            </Stack>
          ) : codemap.status === 'building' ? (
            <Loading label={t('env.context-codemap-building')} variant="block" height={180} />
          ) : codemap.status === 'failed' ? (
            <Stack gap="xs">
              <Text size="sm" c="red">
                {t('env.codemap-failed', { error: translateBeError(codemap.error ?? '—') })}
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  disabled={rebuilding || !codemap.graphify_available}
                  aria-busy={rebuilding}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), t('env.rebuild-sent'))
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  {rebuilding ? t('env.codemap-recreating') : t('env.context-codemap-rebuild')}
                </Button>
              </div>
            </Stack>
          ) : codemap.status === 'unavailable' ? (
            <Empty>{t('env.context-codemap-unavailable')}</Empty>
          ) : (
            <Stack gap="xs">
              <Text size="sm" c="dimmed">
                {t('env.codemap-stats', { files: num(codemap.files), nodes: num(codemap.symbols.total) })}{' '}
                {codemap.built_at ? fmtTime(codemap.built_at) : '—'}
              </Text>
              <TextInput
                placeholder={t('env.codemap-search')}
                leftSection={<IconSearch size={15} />}
                value={query}
                onChange={(e) => setQuery(e.currentTarget.value)}
              />
              <ScrollArea.Autosize mah={360} type="auto" className="env-scroll">
                {filteredFiles.length ? (
                  <Stack gap={4}>
                    {filteredFiles.map((f) => (
                      <Group key={f.path} justify="space-between" gap="xs" wrap="nowrap">
                        <Text size="sm" className="env-mono" truncate>
                          {f.path}
                        </Text>
                        <Badge variant="light" size="sm">
                          {t('env.node-badge', { n: num(f.symbols) })}
                        </Badge>
                      </Group>
                    ))}
                  </Stack>
                ) : (
                  <Empty>{t('env.no-match-file')}</Empty>
                )}
              </ScrollArea.Autosize>
              <Text size="xs" c="dimmed">
                {t('env.codemap-top-note')}
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  disabled={rebuilding}
                  aria-busy={rebuilding}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), t('env.rebuild-sent'))
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  {rebuilding ? t('env.codemap-recreating') : t('env.context-codemap-rebuild')}
                </Button>
              </div>
            </Stack>
          )}
        </Stack>
      ) : null}
      {view === 'lessons' ? (
        <Stack gap="xs">
          {bundle.loading ? (
            <Loading rows={4} />
          ) : (
            <>
              <TextInput
                placeholder={t('env.lessons-search')}
                leftSection={<IconSearch size={15} />}
                value={query}
                onChange={(e) => setQuery(e.currentTarget.value)}
              />
              <ScrollArea.Autosize mah={420} type="auto" className="env-scroll">
                {expShown ? (
                  <Card withBorder mb="xs">
                    <Text fw={600} size="sm">
                      {t('env.detail-experience')}
                    </Text>
                    <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
                      {experience?.content ?? ''}
                    </Text>
                  </Card>
                ) : null}
                {filteredLessons.length ? (
                  filteredLessons.map((line, i) => {
                    const s = splitLesson(line)
                    return (
                      <Card key={i} withBorder mb="xs">
                        <Text fw={600} size="sm">
                          {s.title}
                        </Text>
                        {s.content ? (
                          <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
                            {s.content}
                          </Text>
                        ) : null}
                      </Card>
                    )
                  })
                ) : !expShown ? (
                  <Empty>{t('env.detail-lessons-none')}</Empty>
                ) : null}
              </ScrollArea.Autosize>
            </>
          )}
        </Stack>
      ) : null}
      {view === 'desc' ? (
        bundle.loading ? (
          <Loading rows={3} />
        ) : (
          <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
            {description || t('env.no-desc')}
          </Text>
        )
      ) : null}
      {view === 'repo' ? (
        <Stack gap="xs">
          <div>
            <Text size="xs" c="dimmed">
              URL
            </Text>
            <Text size="sm" className="env-mono" style={{ wordBreak: 'break-all' }}>
              {env.url || '—'}
            </Text>
          </div>
          <div>
            <Text size="xs" c="dimmed">
              {t('env.detail-path')}
            </Text>
            <Text size="sm" className="env-mono" style={{ wordBreak: 'break-all' }}>
              {env.path || '—'}
            </Text>
          </div>
        </Stack>
      ) : null}
    </Modal>
  )
}

function PatModal({
  env,
  onClose,
  onChanged,
}: {
  env: EnvironmentRow
  onClose: () => void
  onChanged: () => Promise<void>
}) {
  const t = useT()
  // Bản nháp PAT đã gõ dở (fix-draft-language): đóng modal/đổi ngôn ngữ
  // rồi mở lại vẫn còn; lưu/xóa PAT thành công mới xóa nháp.
  const { initial: draftInitial, save: saveDraft, clear: clearDraft } = useFormDraft(envPatDraftKey(env.id), { pat: '' })
  const [pat, setPat] = useState(draftInitial.pat)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    saveDraft({ pat })
  }, [pat, saveDraft])
  // Xóa PAT là thao tác phá hủy không hoàn tác được: bấm lần 1 chỉ "gác cò"
  // (nút đổi thành "Xác nhận xóa PAT"), bấm lần 2 mới xóa thật, có busy
  // (D12 — trước đây xóa ngay + đóng modal ngay, bấm đúp gọi DELETE lần 2).
  // Làm inline 2 bước thay vì ConfirmButton chung: modal xác nhận của
  // ConfirmButton nằm ở common.tsx (ngoài file trang) nên nền của nó vẫn
  // là #242424 mặc định, vi phạm D9.
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [deleting, setDeleting] = useState(false)
  return (
    <Modal
      opened
      onClose={onClose}
      title={t('env.pat-title', { name: envDisplayName(env) })}
      size="md"
      classNames={{ content: 'env-modal-content' }}
    >
      <Stack gap="xs">
        <Text size="sm" c="dimmed">
          {env.has_pat ? t('env.form-has-pat') : t('env.form-no-pat')}
        </Text>
        <PasswordInput
          label={
            <span>
              {t('env.form-pat')} <RequiredMark />
            </span>
          }
          placeholder={t('env.form-pat-ph')}
          description={t('env.pat-help-short')}
          value={pat}
          onChange={(e) => {
            setPat(e.currentTarget.value)
            setConfirmDelete(false)
          }}
        />
        <Group gap="xs">
          <Button
            size="sm"
            disabled={!pat.trim() || busy}
            title={!busy && !pat.trim() ? t('env.pat.save-reason') : undefined}
            aria-busy={busy}
            onClick={async () => {
              setBusy(true)
              const res = await attempt(() => saveEnvironmentPat(env.id, pat.trim()), t('env.form-pat-saved'))
              if (res !== undefined) {
                clearDraft()
                // Đợi danh sách tải lại xong rồi mới đóng: has_pat trên thẻ
                // phải tươi khi mở lại modal, không hiện "Chưa có PAT" cũ.
                await onChanged()
                onClose()
              }
              setBusy(false)
            }}
          >
            {busy ? t('env.saving') : t('env.pat-save')}
          </Button>
          {env.has_pat ? (
            <Button
              size="sm"
              variant="light"
              color="red"
              disabled={deleting}
              aria-busy={deleting}
              onClick={async () => {
                if (!confirmDelete) {
                  setConfirmDelete(true)
                  return
                }
                setDeleting(true)
                const res = await attempt(() => deleteEnvironmentPat(env.id), t('env.form-pat-deleted'))
                if (res !== undefined) {
                  clearDraft()
                  await onChanged()
                  onClose()
                }
                setDeleting(false)
              }}
            >
              {deleting ? t('env.deleting') : confirmDelete ? t('env.pat-delete-confirm') : t('env.form-pat-delete')}
            </Button>
          ) : null}
          <Button size="sm" variant="default" onClick={onClose}>
            {t('env.close')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function DescModal({
  env,
  onClose,
  onChanged,
}: {
  env: EnvironmentRow
  onClose: () => void
  onChanged: () => Promise<void>
}) {
  const t = useT()
  const ctx = useLoad(() => getEnvContext(env.id).catch(() => null as EnvContextData | null), [env.id])
  // Bản nháp mô tả sửa dở (fix-draft-language): có nháp thì hiện nháp
  // thay vì mô tả đã lưu; lưu thành công mới xóa nháp.
  const { initial: draftInitial, hasDraft, save: saveDraft, clear: clearDraft } = useFormDraft(envDescDraftKey(env.id), { desc: '' })
  const [desc, setDesc] = useState<string | null>(hasDraft ? draftInitial.desc : null)
  useEffect(() => {
    if (desc !== null) saveDraft({ desc })
  }, [desc, saveDraft])
  const shown = desc ?? ctx.data?.description ?? env.description ?? ''
  const original = ctx.data?.description ?? env.description ?? ''
  // Mô tả gửi nguyên văn như backend nhận: quá 2000 ký tự thì lỗi tại
  // trường + khóa nút Lưu (0 PATCH) thay vì maxLength cắt lặng.
  const descError = envDescriptionErrorCode(shown)
  return (
    <Modal
      opened
      onClose={onClose}
      title={t('env.desc-title', { name: envDisplayName(env) })}
      size="md"
      classNames={{ content: 'env-modal-content' }}
    >
      <Stack gap="xs">
        <Textarea
          value={shown}
          onChange={(e) => setDesc(e.currentTarget.value)}
          placeholder={t('env.context-description-placeholder')}
          autosize
          minRows={4}
          error={
            descError ? t('env.description-error-max', { count: envDescriptionLength(shown) }) : undefined
          }
        />
        <Group justify="flex-end" gap="xs">
          <Button variant="default" onClick={onClose}>
            {t('env.form-cancel')}
          </Button>
          <Button
            disabled={shown === original || descError !== null}
            title={shown === original && descError === null ? t('env.save.no-changes') : undefined}
            onClick={async () => {
              const res = await attempt(() => saveEnvDescription(env.id, shown), t('env.desc-saved'))
              if (res !== undefined) {
                clearDraft()
                await onChanged()
                onClose()
              }
            }}
          >
            {t('env.context-description-save')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function DeleteModal({
  env,
  onClose,
  onChanged,
}: {
  env: EnvironmentRow
  onClose: () => void
  onChanged: () => Promise<void>
}) {
  const t = useT()
  const blockers = useLoad(() => loadDeleteBlockers(env.id), [env.id])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const b: DeleteBlockers | undefined = blockers.data
  return (
    <Modal
      opened
      onClose={onClose}
      title={t('env.delete-title')}
      size="md"
      classNames={{ content: 'env-modal-content' }}
    >
      <Stack gap="xs">
        <Text size="sm">{t('env.delete-message')}</Text>
        {blockers.loading ? (
          <Loading rows={2} />
        ) : blockers.error ? (
          <Alert color="red">{blockers.error}</Alert>
        ) : b?.blocked ? (
          <Alert color="yellow" title={t('env.delete.blocked-title')}>
            {[
              b.activeSessions > 0 ? t('env.delete.reason-sessions', { n: b.activeSessions }) : null,
              b.queuedTasks > 0 ? t('env.delete.reason-queued', { n: b.queuedTasks }) : null,
              b.leasedTasks > 0 ? t('env.delete.reason-running', { n: b.leasedTasks }) : null,
            ]
              .filter(Boolean)
              .join('; ')}{' '}
            — {t('env.delete.blocked-hint')}
          </Alert>
        ) : (
          <Text size="sm" c="dimmed">
            {t('env.delete.no-blockers')}
          </Text>
        )}
        {error ? <Alert color="red">{error}</Alert> : null}
        <Group justify="flex-end" gap="xs">
          <Button variant="default" onClick={onClose}>
            {t('env.form-cancel')}
          </Button>
          <Button
            color="red"
            disabled={busy || !b || b.blocked}
            title={b?.blocked ? t('env.delete.blocked-reason') : undefined}
            aria-busy={busy}
            onClick={async () => {
              setBusy(true)
              setError(null)
              try {
                await removeEnvironment(env.id)
                // Đợi danh sách tải lại xong rồi mới đóng: thẻ đã xóa phải
                // biến mất thật trước khi modal đóng, không hiện lại do
                // dữ liệu cũ.
                await onChanged()
                onClose()
              } catch (e) {
                setError(translateBeError(e instanceof Error ? e.message : String(e)))
              } finally {
                setBusy(false)
              }
            }}
          >
            {busy ? t('env.deleting') : t('env.delete')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

// ---------------------------------------------------------------- detail
function EnvDetail({ env, tab, onChanged }: { env: EnvironmentRow; tab: string; onChanged: () => Promise<void> }) {
  const t = useT()
  const active = ['overview', 'sessions', 'context', 'lessons'].includes(tab) ? tab : 'overview'
  return (
    <Page
      title={env.id === 'default' ? t('env.default-name') : envDisplayName(env)}
      actions={
        <Button variant="light" onClick={() => go('/environments')}>
          {t('env.detail-back')}
        </Button>
      }
    >
      <Tabs value={active} onChange={(v) => v && go(`/environments/${encodeURIComponent(env.id)}${v === 'overview' ? '' : `/${v}`}`)}>
        <Tabs.List>
          <Tabs.Tab value="overview">{t('env.detail-overview')}</Tabs.Tab>
          <Tabs.Tab value="sessions">{t('env.detail-sessions-tasks')}</Tabs.Tab>
          <Tabs.Tab value="context">{t('env.detail-context')}</Tabs.Tab>
          <Tabs.Tab value="lessons">{t('env.detail-lessons')}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="overview" pt="sm">
          <EnvOverview env={env} onChanged={onChanged} />
        </Tabs.Panel>
        <Tabs.Panel value="sessions" pt="sm">
          <EnvSessionsTasks env={env} />
        </Tabs.Panel>
        <Tabs.Panel value="context" pt="sm">
          <EnvContext env={env} />
        </Tabs.Panel>
        <Tabs.Panel value="lessons" pt="sm">
          <EnvLessons env={env} />
        </Tabs.Panel>
      </Tabs>
    </Page>
  )
}

// Git info comes from the existing /api/repos/status endpoint: GET
// /api/environments carries no branch/HEAD. Falls back to the (mostly
// empty) fields on the environment row.
function useEnvGit(env: EnvironmentRow): { branch: string | null; head: string | null; clean: boolean | null; commits: string } {
  const { data } = useLoad(() => (env.path ? getRepoStatus(env.path).catch(() => null as RepoStatus | null) : Promise.resolve(null as RepoStatus | null)), [env.path])
  const gs = data ?? null
  const commits = gs?.recent_commits ?? (Array.isArray(env.recent_commits) ? env.recent_commits.join('\n') : (env.recent_commits ?? ''))
  return {
    branch: gs?.branch ?? env.branch ?? null,
    head: gs?.head ?? env.head ?? null,
    clean: gs?.changes === undefined || gs?.changes === null ? (env.clean ?? null) : !gs.changes.trim() || /nothing to commit/i.test(gs.changes),
    commits,
  }
}

function EnvOverview({ env, onChanged }: { env: EnvironmentRow; onChanged: () => Promise<void> }) {
  const t = useT()
  const [pat, setPat] = useState('')
  const [editingPat, setEditingPat] = useState(false)
  const repoLabel = envRepoLabel(env)
  const git = useEnvGit(env)
  const cleanLabel = git.clean === true ? t('env.clean') : git.clean === false ? t('env.dirty') : t('env.clean-unknown')
  return (
    <Stack>
      <Card withBorder>
        <KeyValue
          rows={[
            [t('env.branch'), git.branch ?? '—'],
            [t('env.head'), git.head ?? '—'],
            ...(repoLabel ? ([['Repo', repoLabel]] as [string, string][]) : []),
            ...(env.path ? ([[t('env.detail-path'), env.path]] as [string, string][]) : []),
            ...(env.url ? ([['URL', env.url]] as [string, string][]) : []),
            [t('env.last-sync'), envLastSync(env) ? fmtTime(envLastSync(env)) : t('env.never-synced')],
            [t('env.clean'), cleanLabel],
          ]}
        />
        {git.commits ? (
          <div>
            <Text size="sm" fw={600} mt="sm">
              {t('env.detail-recent-commits')}
            </Text>
            <Code block>{git.commits}</Code>
          </div>
        ) : null}
        <Group gap="xs" mt="md">
          <Button
            size="xs"
            onClick={async () => {
              const res = await attempt(() => createChatSession({ environment_id: env.id }))
              if (res?.kite_session_id) go(`/chat/${encodeURIComponent(res.kite_session_id)}`)
            }}
          >
            {t('env.detail-open-env-chat')}
          </Button>
          {env.id !== 'default' ? (
            <Button
              size="xs"
              variant="light"
              leftSection={<IconRefresh size={14} />}
              onClick={async () => {
                await attempt(() => syncEnvironment(env.id), t('env.sync-done'))
                onChanged()
              }}
            >
              {t('env.sync')}
            </Button>
          ) : null}
        </Group>
      </Card>
      {env.kind === 'github' ? (
        <Card withBorder>
          <Text fw={600}>{t('env.form-pat')}</Text>
          <Text size="sm" c="dimmed" mb="xs">
            {env.has_pat ? t('env.form-has-pat') : t('env.form-no-pat')}
          </Text>
          {editingPat ? (
            <Stack gap="xs">
              <PasswordInput
                placeholder={t('env.form-pat-ph')}
                description={t('env.form-pat-help')}
                value={pat}
                onChange={(e) => setPat(e.currentTarget.value)}
              />
              <Group gap="xs">
                <Button
                  size="xs"
                  disabled={!pat.trim()}
                  title={!pat.trim() ? t('env.pat.save-reason') : undefined}
                  onClick={async () => {
                    const res = await attempt(() => saveEnvironmentPat(env.id, pat.trim()), t('env.form-pat-saved'))
                    if (res !== undefined) {
                      setPat('')
                      await onChanged()
                      setEditingPat(false)
                    }
                  }}
                >
                  {t('env.form-pat-change')}
                </Button>
                <Button size="xs" variant="default" onClick={() => setEditingPat(false)}>
                  {t('env.form-cancel')}
                </Button>
              </Group>
            </Stack>
          ) : (
            <Group gap="xs">
              <Button size="xs" variant="light" onClick={() => setEditingPat(true)}>
                {t('env.form-pat-change')}
              </Button>
              {env.has_pat ? (
                <ConfirmButton
                  size="xs"
                  variant="light"
                  color="red"
                  label={t('env.form-pat-delete')}
                  title={t('env.form-pat-delete')}
                  message={t('env.form-pat-help')}
                  confirmLabel={t('env.form-pat-delete')}
                  busyLabel={t('common.deleting')}
                  onConfirm={async () => {
                    const res = await attempt(() => deleteEnvironmentPat(env.id), t('env.form-pat-deleted'))
                    if (res !== undefined) await onChanged()
                  }}
                />
              ) : null}
            </Group>
          )}
        </Card>
      ) : null}
    </Stack>
  )
}

function EnvSessionsTasks({ env }: { env: EnvironmentRow }) {
  const t = useT()
  const sessions = useLoad(() => listChatSessions(), [])
  const tasks = useLoad(() => get<{ tasks: TaskRow[] }>('/api/tasks?limit=50'), [], 8000)
  const mine = (sessions.data ?? []).filter((s) => s.environment_id === env.id && s.status !== 'archived')
  const myTasks = (tasks.data?.tasks ?? []).filter((tk) => tk.environment_id === env.id)
  return (
    <Stack>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-recent-sessions')}
        </Text>
        {!sessions.data ? (
          <Loading error={sessions.error} variant="table" rows={3} onRetry={sessions.reload} />
        ) : mine.length ? (
          <Table highlightOnHover>
            <Table.Tbody>
              {mine.map((s) => (
                <Table.Tr key={s.kite_session_id} className="clickable" onClick={() => go(`/chat/${encodeURIComponent(s.kite_session_id)}`)}>
                  <Table.Td>
                    <Text size="sm">{s.title || s.kite_session_id}</Text>
                    <Text size="xs" c="dimmed">
                      {s.kind ?? 'chat'} · {s.status ?? 'active'}
                    </Text>
                  </Table.Td>
                  <Table.Td w={120}>
                    <SessionMoves sessionId={s.kite_session_id} />
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        ) : (
          <Empty>{t('env.detail-no-sessions')}</Empty>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-recent-tasks')}
        </Text>
        {!tasks.data ? (
          <Loading error={tasks.error} variant="table" rows={3} onRetry={tasks.reload} />
        ) : myTasks.length ? (
          <Table highlightOnHover>
            <Table.Tbody>
              {myTasks.map((tk) => (
                <Table.Tr key={tk.task_id} className="clickable" onClick={() => go(`/tasks/${encodeURIComponent(tk.task_id)}`)}>
                  <Table.Td>
                    <Text size="sm" lineClamp={2}>
                      {tk.goal || tk.task_id}
                    </Text>
                    <Text size="xs" c="dimmed">
                      {tk.task_id} · {tk.created}
                    </Text>
                  </Table.Td>
                  <Table.Td w={90}>
                    <StateBadge state={tk.state} />
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        ) : (
          <Empty>{t('env.detail-no-tasks')}</Empty>
        )}
      </Card>
    </Stack>
  )
}

function SessionMoves({ sessionId }: { sessionId: string }) {
  const t = useT()
  const { data, error } = useLoad(() => listSessionMoves(sessionId), [sessionId])
  const moves: SessionMove[] = data ?? []
  // Still loading: a bar, not the "no moves" dash the loaded-empty (or
  // failed) state shows.
  if (data === undefined && !error)
    return <span className="env-skel env-skel-line" style={{ width: 48 }} role="status" aria-label={t('common.loading')} />
  if (!moves.length) return <Text size="xs" c="dimmed">—</Text>
  return (
    <Text size="xs" c="dimmed" title={t('env.detail-moves')}>
      {moves.map((m) => `${m.from_env ?? '?'} → ${m.to_env ?? '?'} (${fmtTime(m.moved_at)})`).join('; ')}
    </Text>
  )
}

function EnvContext({ env }: { env: EnvironmentRow }) {
  const t = useT()
  const repoKey = envRepoLabel(env) ?? env.path ?? env.id
  const exp = useLoad(() => getExperience(repoKey), [repoKey])
  const git = useEnvGit(env)
  const cleanLabel = git.clean === true ? t('env.clean') : git.clean === false ? t('env.dirty') : t('env.clean-unknown')
  const isDefault = env.id === 'default'
  // The context endpoint is the single source for the 4 Điểm 9 blocks.
  // Poll while a codemap rebuild is running (same pattern as Knowledge's
  // converting poll); the flag lives in state so the interval follows it.
  const [building, setBuilding] = useState(false)
  const ctx = useLoad(() => getEnvContext(env.id), [env.id, building], building ? 3000 : undefined)
  const ctxData: EnvContextData | undefined = ctx.data
  useEffect(() => {
    if (ctxData) setBuilding(ctxData.codemap.status === 'building')
  }, [ctxData])
  // Description editing: null means "not edited yet" — the shown value then
  // comes from the server (context endpoint first, env row as fallback).
  const [desc, setDesc] = useState<string | null>(null)
  const [descSaved, setDescSaved] = useState(false)
  const shownDesc = desc ?? ctxData?.description ?? env.description ?? ''
  // Cùng luật mô tả 2000 ký tự như modal Sửa mô tả: lỗi tại trường +
  // khóa nút Lưu khi quá trần, không maxLength cắt lặng.
  const descError = envDescriptionErrorCode(shownDesc)
  const codemap = ctxData?.codemap
  const agentsMd = ctxData?.agents_md
  return (
    <Stack>
      {!isDefault ? (
        <Card withBorder>
          <Text fw={600} mb="xs">
            {t('env.context-description')}
          </Text>
          <Text size="sm" c="dimmed" mb="xs">
            {t('env.context-description-hint')}
          </Text>
          <Textarea
            value={shownDesc}
            onChange={(e) => {
              setDesc(e.currentTarget.value)
              setDescSaved(false)
            }}
            placeholder={t('env.context-description-placeholder')}
            autosize
            minRows={3}
            error={
              descError
                ? t('env.description-error-max', { count: envDescriptionLength(shownDesc) })
                : undefined
            }
          />
          <Group gap="xs" mt="xs">
            <Button
              size="xs"
              disabled={shownDesc === (ctxData?.description ?? env.description ?? '') || descError !== null}
              title={shownDesc === (ctxData?.description ?? env.description ?? '') && descError === null ? t('env.save.no-changes') : undefined}
              onClick={async () => {
                const res = await attempt(() => saveEnvDescription(env.id, shownDesc))
                if (res !== undefined) {
                  setDesc(null)
                  setDescSaved(true)
                  ctx.reload()
                }
              }}
            >
              {t('env.context-description-save')}
            </Button>
            {descSaved ? (
              <Text size="xs" c="dimmed">
                {t('env.context-description-saved')}
              </Text>
            ) : null}
          </Group>
        </Card>
      ) : null}
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.context-codemap')}
        </Text>
        {!ctxData ? (
          <Loading error={ctx.error} variant="detail" rows={3} onRetry={ctx.reload} />
        ) : !codemap || codemap.status === 'none' ? (
          <Empty>{t('env.context-codemap-none')}</Empty>
        ) : codemap.status === 'not_built' ? (
          <Stack gap="xs">
            <Text size="sm" c="dimmed">
              {t('env.context-codemap-not-built')}
            </Text>
            <CodemapRebuildButton envId={env.id} building={building} disabled={!codemap.graphify_available} onRebuilt={() => ctx.reload()} />
            {!codemap.graphify_available ? (
              <Text size="sm" c="dimmed">
                {t('env.context-codemap-unavailable')}
              </Text>
            ) : null}
          </Stack>
        ) : codemap.status === 'building' ? (
          <Loading label={t('env.context-codemap-building')} variant="block" height={180} />
        ) : codemap.status === 'failed' ? (
          <Stack gap="xs">
            <Text size="sm" c="red">
              {t('env.context-codemap-failed')} {codemap.error ? translateBeError(codemap.error) : '—'}
            </Text>
            <CodemapRebuildButton envId={env.id} building={building} disabled={!codemap.graphify_available} onRebuilt={() => ctx.reload()} />
          </Stack>
        ) : codemap.status === 'unavailable' ? (
          <Text size="sm" c="dimmed">
            {t('env.context-codemap-unavailable')}
          </Text>
        ) : (
          <Stack gap="xs">
            <KeyValue
              rows={[
                [t('env.context-codemap-files'), String(codemap.files ?? 0)],
                [t('env.context-codemap-symbols'), String(codemap.symbols.total ?? 0)],
                [t('env.context-codemap-built-at'), codemap.built_at ? fmtTime(codemap.built_at) : '—'],
              ]}
            />
            {codemap.top_files?.length ? (
              <div>
                <Text size="sm" fw={600} mt="xs">
                  {t('env.context-codemap-top-files')}
                </Text>
                <Code block>
                  {codemap.top_files.map((f) => `${f.path} (${f.symbols})`).join('\n')}
                </Code>
              </div>
            ) : null}
            <Group gap="xs">
              <CodemapRebuildButton envId={env.id} building={building} disabled={!codemap.graphify_available} onRebuilt={() => ctx.reload()} />
            </Group>
          </Stack>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.context-agents')}
        </Text>
        {!ctxData ? (
          <Loading error={ctx.error} variant="block" height={180} onRetry={ctx.reload} />
        ) : !agentsMd?.present ? (
          <Empty>{t('env.context-agents-none')}</Empty>
        ) : (
          <Stack gap="xs">
            {agentsMd.truncated ? (
              <Text size="sm" c="dimmed">
                {t('env.context-agents-truncated', { n: agentsMd.chars })}
              </Text>
            ) : null}
            <Code block>{agentsMd.content}</Code>
          </Stack>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.context-preview')}
        </Text>
        <Text size="sm" c="dimmed" mb="xs">
          {t('env.context-preview-hint')}
        </Text>
        {!ctxData ? (
          <Loading error={ctx.error} rows={4} onRetry={ctx.reload} />
        ) : (
          <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
            {ctxData.preview}
          </Text>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-git-info')}
        </Text>
        <KeyValue
          rows={[
            [t('env.branch'), git.branch ?? '—'],
            [t('env.head'), git.head ?? '—'],
            [t('env.clean'), cleanLabel],
            [t('env.last-sync'), envLastSync(env) ? fmtTime(envLastSync(env)) : t('env.never-synced')],
          ]}
        />
        {git.commits ? (
          <div>
            <Text size="sm" fw={600} mt="sm">
              {t('env.detail-recent-commits')}
            </Text>
            <Code block>{git.commits}</Code>
          </div>
        ) : null}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-experience')}
        </Text>
        {!exp.data ? (
          <Loading error={exp.error} rows={4} onRetry={exp.reload} />
        ) : exp.data.has_doc ? (
          <Stack gap="xs">
            <Text size="sm" c="dimmed">
              v{exp.data.version ?? '?'} · {exp.data.updated_at ?? ''}
            </Text>
            <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
              {(exp.data.content ?? '').slice(0, 2000)}
            </Text>
            <Button size="xs" variant="light" onClick={() => go(`/environments/${encodeURIComponent(env.id)}/lessons`)}>
              {t('env.view-lessons')}
            </Button>
          </Stack>
        ) : (
          <Empty>{t('env.detail-experience-none')}</Empty>
        )}
      </Card>
    </Stack>
  )
}

function CodemapRebuildButton({
  envId,
  building,
  disabled,
  onRebuilt,
}: {
  envId: string
  building: boolean
  disabled: boolean
  onRebuilt: () => void
}) {
  const t = useT()
  return (
    <Button
      size="xs"
      variant="light"
      disabled={disabled || building}
      onClick={async () => {
        const res = await attempt(() => rebuildCodemap(envId))
        if (res !== undefined) onRebuilt()
      }}
    >
      {building ? t('env.context-codemap-building') : t('env.context-codemap-rebuild')}
    </Button>
  )
}

function EnvLessons({ env }: { env: EnvironmentRow }) {
  const t = useT()
  const repoKey = envRepoLabel(env) ?? env.path ?? env.id
  const exp = useLoad(() => getExperience(repoKey), [repoKey])
  // The approved lessons + this repo's pending lessons come from
  // /api/repos/memory (N10): the backend filters pending by repo, so what
  // shows here belongs to this environment only. No path (Default) → the
  // call resolves null and the tab falls back to the count.
  const mem = useLoad(
    () => (env.path ? getRepoMemory(env.path) : Promise.resolve(null as RepoMemory | null)),
    [env.path],
  )
  const lessons = mem.data?.lessons ?? []
  const pendingLessons = (mem.data?.pending ?? []).filter((p) => p.kind === 'lesson')
  const [diff, setDiff] = useState<string | null>(null)
  const doc: ExperienceDoc | undefined = exp.data
  return (
    <Stack>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-experience')}
        </Text>
        {!doc ? (
          <Loading error={exp.error} rows={4} onRetry={exp.reload} />
        ) : doc.has_doc ? (
          <Stack gap="xs">
            <Text size="sm" c="dimmed">
              v{doc.version ?? '?'} · {doc.updated_at ?? ''}
            </Text>
            <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
              {doc.content ?? ''}
            </Text>
          </Stack>
        ) : (
          <Empty>{t('env.detail-experience-none')}</Empty>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-pending')}
        </Text>
        {!doc ? (
          <Loading error={exp.error} rows={3} onRetry={exp.reload} />
        ) : doc.pending?.id ? (
          <Stack gap="xs">
            <Text size="sm">
              v{doc.pending.version ?? '?'} · {doc.pending.created_at ?? ''}
            </Text>
            {diff !== null ? <Code block>{diff || '—'}</Code> : null}
            <Group gap="xs">
              <Button
                size="xs"
                variant="light"
                onClick={async () => {
                  const d = await attempt(() => getExperienceDiff(doc.pending!.id!))
                  if (d !== undefined) setDiff(d)
                }}
              >
                {t('env.detail-diff')}
              </Button>
              <Button
                size="xs"
                color="teal"
                onClick={async () => {
                  const res = await attempt(() => approveExperience(doc.pending!.id!))
                  if (res !== undefined) exp.reload()
                }}
              >
                {t('env.detail-approve')}
              </Button>
              <Button
                size="xs"
                variant="light"
                color="red"
                onClick={async () => {
                  const res = await attempt(() => rejectExperience(doc.pending!.id!))
                  if (res !== undefined) exp.reload()
                }}
              >
                {t('env.detail-reject')}
              </Button>
            </Group>
          </Stack>
        ) : (
          <Empty>{t('env.detail-pending-none')}</Empty>
        )}
      </Card>
      <Card withBorder>
        <Text fw={600} mb="xs">
          {t('env.detail-lessons')}
        </Text>
        <Text size="sm" c="dimmed">
          {num(envLessonCount(env))} {t('env.lessons')}
        </Text>
        {mem.loading ? (
          <Loading rows={4} />
        ) : mem.error ? (
          <Loading error={mem.error} onRetry={mem.reload} />
        ) : lessons.length ? (
          <Stack gap={4} mt="xs">
            {lessons.map((line, i) => (
              <Text key={i} size="sm" style={{ whiteSpace: 'pre-wrap' }}>
                {line}
              </Text>
            ))}
          </Stack>
        ) : (
          <Empty>{t('env.detail-lessons-none')}</Empty>
        )}
      </Card>
      {env.path ? (
        <Card withBorder>
          <Text fw={600} mb="xs">
            {t('env.detail-lessons-pending')}
          </Text>
          {mem.loading ? (
            <Loading rows={3} />
          ) : mem.error ? (
            <Loading error={mem.error} onRetry={mem.reload} />
          ) : pendingLessons.length ? (
            <Stack gap="xs">
              {pendingLessons.map((p) => (
                <div key={p.id}>
                  <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
                    {p.text}
                  </Text>
                  <Text size="xs" c="dimmed">
                    {p.id}
                    {p.task_id ? ` · ${p.task_id}` : ''}
                  </Text>
                  <Group gap="xs" mt={4}>
                    <Button
                      size="xs"
                      color="teal"
                      onClick={async () => {
                        const res = await attempt(
                          () => approvePendingLesson(p.id),
                          t('env.detail-lessons-approved'),
                        )
                        if (res !== undefined) mem.reload()
                      }}
                    >
                      {t('env.detail-approve')}
                    </Button>
                    <Button
                      size="xs"
                      variant="light"
                      color="red"
                      onClick={async () => {
                        const res = await attempt(
                          () => rejectPendingLesson(p.id),
                          t('env.detail-lessons-rejected'),
                        )
                        if (res !== undefined) mem.reload()
                      }}
                    >
                      {t('env.detail-reject')}
                    </Button>
                  </Group>
                </div>
              ))}
              <Text size="xs" c="dimmed">
                {t('env.detail-lessons-pending-hint')}
              </Text>
            </Stack>
          ) : (
            <Empty>{t('env.detail-lessons-pending-none')}</Empty>
          )}
        </Card>
      ) : null}
    </Stack>
  )
}
