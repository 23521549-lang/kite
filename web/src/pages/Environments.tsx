// Trang Môi trường (UI rebuild): mỗi môi trường là một khung trong lưới
// 3/2/1 cột; khung Mặc định đứng đầu, không gắn repo. Mỗi khung hiện tên,
// loại, repo, nhánh + HEAD, trạng thái sạch/bẩn, 4 ô số liệu (Phiên chat tĩnh,
// Task -> Chat, Bài học -> Kiến thức, Số node) và menu ⋯ mở lên trên.
// Ngữ cảnh mở bằng modal 4 dòng (Codemap / Bài học áp dụng / Mô tả / Repo).
// Detail route /environments/<id> giữ nguyên các tab cũ (Overview |
// Sessions & Tasks | Context | Lessons). Không hiện chi tháng.
import {
  ActionIcon,
  Alert,
  Badge,
  Button,
  Card,
  Code,
  Divider,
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
  IconBrandGithub,
  IconCode,
  IconDotsVertical,
  IconEye,
  IconFolder,
  IconKey,
  IconMap,
  IconPencil,
  IconPlus,
  IconRefresh,
  IconSearch,
  IconTrash,
} from '@tabler/icons-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import './Environments.css'
import {
  createEnvironmentFull,
  envCounts,
  fetchContextBundle,
  isDefaultEnv,
  kindLabel,
  knowledgeUrlForEnv,
  loadDeleteBlockers,
  loadEnvironments,
  nodeCountOf,
  openChatForEnv,
  removeEnvironment,
  splitLesson,
  type CreateEnvInput,
  type DeleteBlockers,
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
import { go } from '../router'
import { attempt, fmtTime, notifyError, num, useLoad } from '../util'
import { get } from '../api'

export default function Environments({ parts }: { parts: string[] }) {
  const t = useT()
  const id = parts[0] ?? null
  const tab = parts[1] ?? 'overview'
  const { data, error, reload } = useLoad(() => loadEnvironments(), [])
  const envs = data ?? null
  const sessionsAll = useLoad(() => listChatSessions().catch(() => [] as KiteChatSession[]), [])
  const [createOpen, setCreateOpen] = useState(parts[0] === 'new')
  useEffect(() => {
    if (parts[0] === 'new') setCreateOpen(true)
  }, [parts[0]])
  const env = id && id !== 'new' ? envs?.find((e) => e.id === id) : null
  if (!envs) return <Page title={t('env.title')}>{<Loading error={error} />}</Page>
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
          <Button leftSection={<IconPlus size={16} />} onClick={() => setCreateOpen(true)}>
            Tạo môi trường
          </Button>
        }
      >
        <Text size="sm" c="dimmed" mb="md">
          {t('env.subtitle')}
        </Text>
        {envs.length <= 1 ? <Empty>{t('env.empty')}</Empty> : null}
        <Grid>
          {envs.map((e) => (
            <Grid.Col key={e.id} span={{ base: 12, sm: 6, lg: 4 }}>
              <EnvCard env={e} sessions={sessionsAll.data ?? []} onChanged={reload} />
            </Grid.Col>
          ))}
        </Grid>
      </Page>
      {createOpen ? (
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
      ) : null}
    </div>
  )
}

type MenuPos = { top?: number; bottom?: number; left: number }

function EnvCard({
  env,
  sessions,
  onChanged,
}: {
  env: EnvironmentRow
  sessions: KiteChatSession[]
  onChanged: () => void
}) {
  const isDefault = isDefaultEnv(env)
  const counts = envCounts(env)
  const repoLabel = envRepoLabel(env)
  const menuBtnRef = useRef<HTMLButtonElement>(null)
  const [menu, setMenu] = useState<MenuPos | null>(null)
  const [modal, setModal] = useState<'context' | 'delete' | 'pat' | 'desc' | null>(null)
  const [syncing, setSyncing] = useState(false)
  const [rebuilding, setRebuilding] = useState(false)
  // "Số node" lấy từ codemap của chính môi trường này (GET .../context);
  // chưa build / lỗi / Default không repo -> hiện "—", không bịa số.
  const ctx = useLoad(
    () =>
      isDefault
        ? Promise.resolve(null as EnvContextData | null)
        : getEnvContext(env.id).catch(() => null as EnvContextData | null),
    [env.id, isDefault],
  )
  const nodes = nodeCountOf(ctx.data)
  const codemapBuilding = ctx.data?.codemap?.status === 'building'

  function openMenu() {
    const r = menuBtnRef.current?.getBoundingClientRect()
    if (!r) return
    const width = 248
    const height = 320
    const left = Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8))
    // Mặc định mở lên trên; không đủ chỗ phía trên thì mở xuống dưới.
    if (r.top >= height + 12) setMenu({ bottom: window.innerHeight - r.top + 6, left })
    else setMenu({ top: r.bottom + 6, left })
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
    const sid = await attempt(() => openChatForEnv(env.id, sessions))
    if (sid) go(`/chat/${encodeURIComponent(sid)}`)
  }

  async function doSync() {
    setMenu(null)
    setSyncing(true)
    await attempt(() => syncEnvironment(env.id), 'Đã đồng bộ')
    setSyncing(false)
    onChanged()
  }

  async function doRebuild() {
    setMenu(null)
    setRebuilding(true)
    await attempt(() => rebuildCodemap(env.id), 'Đã gửi yêu cầu tạo lại bản đồ code')
    setRebuilding(false)
    ctx.reload()
    onChanged()
  }

  return (
    <Card withBorder className="env-card">
      <Group justify="space-between" align="flex-start" wrap="nowrap">
        <div style={{ minWidth: 0 }}>
          <Group gap="xs">
            <Text fw={600} truncate>
              {isDefault ? 'Mặc định' : envDisplayName(env)}
            </Text>
            <Badge variant="light" size="sm">
              {kindLabel(env)}
            </Badge>
          </Group>
          <Text size="sm" c="dimmed" truncate className="env-mono">
            {repoLabel ?? env.path ?? '—'}
          </Text>
        </div>
        <ActionIcon
          ref={menuBtnRef}
          variant="subtle"
          aria-label="Mở menu môi trường"
          onClick={() => (menu ? setMenu(null) : openMenu())}
        >
          <IconDotsVertical size={16} />
        </ActionIcon>
      </Group>
      <Stack gap={2} mt="sm">
        <Group gap="xs">
          <Text size="sm">
            Nhánh: <Code>{env.branch ?? '—'}</Code>
          </Text>
          <Text size="sm">
            HEAD: <Code>{env.head ? env.head.slice(0, 8) : '—'}</Code>
          </Text>
          {env.clean === true ? (
            <Badge color="teal" size="sm">
              sạch
            </Badge>
          ) : env.clean === false ? (
            <Badge color="orange" size="sm">
              có thay đổi chưa commit
            </Badge>
          ) : null}
        </Group>
      </Stack>
      <Grid mt="md" gap="xs">
        <Grid.Col span={6}>
          <div className="env-stat">
            <span className="env-stat-label">Phiên chat</span>
            <span className="env-stat-value">{num(counts.sessions)}</span>
          </div>
        </Grid.Col>
        <Grid.Col span={6}>
          <button
            type="button"
            className="env-stat env-stat-btn"
            aria-label="Phiên và Task — mở Chat"
            onClick={openChat}
          >
            <span className="env-stat-label">Task</span>
            <span className="env-stat-value">{num(counts.tasks)}</span>
          </button>
        </Grid.Col>
        <Grid.Col span={6}>
          <button
            type="button"
            className="env-stat env-stat-btn"
            aria-label="Bài học — mở Kiến thức"
            onClick={() => go(knowledgeUrlForEnv())}
          >
            <span className="env-stat-label">Bài học</span>
            <span className="env-stat-value">{num(counts.lessons)}</span>
          </button>
        </Grid.Col>
        <Grid.Col span={6}>
          <div className="env-stat">
            <span className="env-stat-label">Số node</span>
            <span className="env-stat-value">{nodes === null ? '—' : num(nodes)}</span>
          </div>
        </Grid.Col>
      </Grid>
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
              <IconEye size={15} /> Xem chi tiết
            </button>
            <button
              type="button"
              onClick={() => {
                setMenu(null)
                setModal('context')
              }}
            >
              <IconMap size={15} /> Ngữ cảnh
            </button>
            <button type="button" disabled={isDefault || syncing} onClick={doSync}>
              <IconRefresh size={15} /> Đồng bộ
            </button>
            <button
              type="button"
              disabled={isDefault || env.kind !== 'github'}
              title={
                isDefault
                  ? 'Môi trường Mặc định không dùng PAT'
                  : env.kind !== 'github'
                    ? 'Chỉ repo GitHub mới dùng PAT'
                    : undefined
              }
              onClick={() => {
                setMenu(null)
                setModal('pat')
              }}
            >
              <IconKey size={15} /> Quản lý PAT
            </button>
            <button
              type="button"
              disabled={isDefault}
              title={isDefault ? 'Môi trường Mặc định không có mô tả riêng' : undefined}
              onClick={() => {
                setMenu(null)
                setModal('desc')
              }}
            >
              <IconPencil size={15} /> Sửa mô tả
            </button>
            <button
              type="button"
              disabled={isDefault || rebuilding || codemapBuilding}
              title={isDefault ? 'Môi trường Mặc định không có repo để tạo bản đồ code' : undefined}
              onClick={doRebuild}
            >
              <IconCode size={15} /> Xây lại codemap
            </button>
            <Divider my={4} />
            <button
              type="button"
              className="env-menu-danger"
              disabled={isDefault}
              title={isDefault ? 'Không xóa được môi trường Mặc định' : undefined}
              onClick={() => {
                setMenu(null)
                setModal('delete')
              }}
            >
              <IconTrash size={15} /> Xóa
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

function CreateEnvironmentModal({
  onClose,
  onCreated,
}: {
  onClose: () => void
  onCreated: (env: EnvironmentRow) => void
}) {
  const [kind, setKind] = useState<'github' | 'local'>('github')
  const [name, setName] = useState('')
  const [branch, setBranch] = useState('main')
  const [url, setUrl] = useState('')
  const [path, setPath] = useState('')
  const [pat, setPat] = useState('')
  const [description, setDescription] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Nhánh bắt buộc khi GitHub (clone từ URL); với Local back end từ chối
  // branch khi không có URL nên ô Nhánh được ẩn hẳn (xem Environments.api.ts).
  const valid =
    name.trim() !== '' && (kind === 'github' ? url.trim() !== '' && branch.trim() !== '' : path.trim() !== '')
  async function submit() {
    setBusy(true)
    setError(null)
    try {
      const input: CreateEnvInput = { name, kind, branch, url, path, pat, description }
      const { env, descriptionSaved } = await createEnvironmentFull(input)
      if (!descriptionSaved) {
        notifyError('Đã tạo môi trường nhưng chưa lưu được mô tả — sửa lại ở menu ⋯ > Sửa mô tả.')
      }
      onCreated(env)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal opened onClose={onClose} title="Tạo môi trường" size="md">
      <Stack gap="xs">
        {error ? <Alert color="red">{error}</Alert> : null}
        <TextInput
          label={
            <span>
              Tên môi trường <RequiredMark />
            </span>
          }
          placeholder="vd: kite"
          description="Chỉ gồm chữ, số, '.', '_' , '-'."
          value={name}
          onChange={(e) => setName(e.currentTarget.value)}
        />
        <Select
          label={
            <span>
              Loại <RequiredMark />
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
        {kind === 'github' ? (
          <>
            <TextInput
              label={
                <span>
                  URL repo <RequiredMark />
                </span>
              }
              placeholder="https://github.com/owner/repo"
              value={url}
              onChange={(e) => setUrl(e.currentTarget.value)}
              leftSection={<IconBrandGithub size={16} />}
            />
            <TextInput
              label={
                <span>
                  Nhánh <RequiredMark />
                </span>
              }
              placeholder="main"
              value={branch}
              onChange={(e) => setBranch(e.currentTarget.value)}
            />
            <PasswordInput
              label="Token GitHub (PAT)"
              placeholder="ghp_… hoặc github_pat_…"
              description="Repo riêng cần PAT để clone/pull. PAT được lưu kín, không hiển thị lại."
              value={pat}
              onChange={(e) => setPat(e.currentTarget.value)}
            />
          </>
        ) : (
          <TextInput
            label={
              <span>
                Đường dẫn repo <RequiredMark />
              </span>
            }
            placeholder="/home/ubuntu/sweetpaw"
            description="Thư mục repo trên máy Kite (repo Git đã có ít nhất một commit)."
            value={path}
            onChange={(e) => setPath(e.currentTarget.value)}
            leftSection={<IconFolder size={16} />}
          />
        )}
        <Textarea
          label="Mô tả"
          placeholder="Repo này để làm gì, kiến trúc tóm tắt, quy ước…"
          value={description}
          onChange={(e) => setDescription(e.currentTarget.value)}
          autosize
          minRows={3}
          maxLength={2000}
        />
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Thôi
          </Button>
          <Button leftSection={<IconPlus size={16} />} loading={busy} disabled={!valid} onClick={submit}>
            Tạo môi trường
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

type CtxView = 'list' | 'codemap' | 'lessons' | 'desc' | 'repo'

function ContextModal({ env, onClose }: { env: EnvironmentRow; onClose: () => void }) {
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
    <Modal opened onClose={onClose} title={`Ngữ cảnh — ${isDefault ? 'Mặc định' : envDisplayName(env)}`} size="lg">
      {view !== 'list' ? (
        <Button variant="subtle" size="xs" mb="sm" onClick={back}>
          ‹ Quay lại
        </Button>
      ) : null}
      {view === 'list' ? (
        <Stack gap="xs">
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('codemap')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Codemap
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed">
                {isDefault
                  ? '—'
                  : codemap?.status === 'ready'
                    ? `${num(codemap.files)} file · ${num(codemap.symbols.total)} node`
                    : codemap?.status === 'building'
                      ? 'Đang tạo bản đồ code…'
                      : 'Chưa tạo bản đồ code'}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('lessons')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Bài học áp dụng
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed">
                {isDefault ? '—' : `${num(lessons.length)} bài học`}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('desc')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Mô tả
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed" lineClamp={1}>
                {isDefault ? '—' : description || 'Chưa có mô tả.'}
              </Text>
            </span>
          </button>
          <button type="button" className="env-ctx-row" disabled={isDefault} onClick={() => setView('repo')}>
            <span>
              <Text component="span" style={{ display: "block" }} fw={600} size="sm">
                Repo
              </Text>
              <Text component="span" style={{ display: "block" }} size="xs" c="dimmed" lineClamp={1}>
                {isDefault ? '—' : (repoLabel ?? env.path ?? '—')}
              </Text>
            </span>
          </button>
        </Stack>
      ) : null}
      {view === 'codemap' ? (
        <Stack gap="xs">
          {bundle.loading ? (
            <Loading />
          ) : !codemap || codemap.status === 'none' ? (
            <Empty>Môi trường Mặc định không có repo nên không có bản đồ code.</Empty>
          ) : codemap.status === 'not_built' ? (
            <Stack gap="xs">
              <Text size="sm" c="dimmed">
                Chưa tạo bản đồ code cho repo này.
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  loading={rebuilding}
                  disabled={!codemap.graphify_available}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), 'Đã gửi yêu cầu tạo lại bản đồ code')
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  Tạo bản đồ code
                </Button>
              </div>
              {!codemap.graphify_available ? (
                <Text size="sm" c="dimmed">
                  Chưa cài graphify — cài thêm bằng `pip install -e &quot;.[codemap]&quot;` để tạo bản đồ code.
                </Text>
              ) : null}
            </Stack>
          ) : codemap.status === 'building' ? (
            <Loading label="Đang tạo bản đồ code…" />
          ) : codemap.status === 'failed' ? (
            <Stack gap="xs">
              <Text size="sm" c="red">
                Tạo bản đồ code thất bại: {codemap.error ?? '—'}
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  loading={rebuilding}
                  disabled={!codemap.graphify_available}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), 'Đã gửi yêu cầu tạo lại bản đồ code')
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  Tạo lại bản đồ code
                </Button>
              </div>
            </Stack>
          ) : codemap.status === 'unavailable' ? (
            <Empty>Chưa cài graphify — cài thêm bằng `pip install -e &quot;.[codemap]&quot;` để tạo bản đồ code.</Empty>
          ) : (
            <Stack gap="xs">
              <Text size="sm" c="dimmed">
                {num(codemap.files)} file · {num(codemap.symbols.total)} node · tạo lúc{' '}
                {codemap.built_at ? fmtTime(codemap.built_at) : '—'}
              </Text>
              <TextInput
                placeholder="Tìm theo tên file…"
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
                          {num(f.symbols)} node
                        </Badge>
                      </Group>
                    ))}
                  </Stack>
                ) : (
                  <Empty>Không tìm thấy file nào khớp.</Empty>
                )}
              </ScrollArea.Autosize>
              <Text size="xs" c="dimmed">
                Chỉ hiện các file nhiều ký hiệu nhất do back end trả về; tìm theo tên hàm cần endpoint liệt kê ký hiệu
                (xem Environments.api.ts).
              </Text>
              <div>
                <Button
                  size="xs"
                  variant="light"
                  loading={rebuilding}
                  onClick={async () => {
                    setRebuilding(true)
                    await attempt(() => rebuildCodemap(env.id), 'Đã gửi yêu cầu tạo lại bản đồ code')
                    setRebuilding(false)
                    bundle.reload()
                  }}
                >
                  Tạo lại bản đồ code
                </Button>
              </div>
            </Stack>
          )}
        </Stack>
      ) : null}
      {view === 'lessons' ? (
        <Stack gap="xs">
          {bundle.loading ? (
            <Loading />
          ) : (
            <>
              <TextInput
                placeholder="Tìm trong bài học…"
                leftSection={<IconSearch size={15} />}
                value={query}
                onChange={(e) => setQuery(e.currentTarget.value)}
              />
              <ScrollArea.Autosize mah={420} type="auto" className="env-scroll">
                {expShown ? (
                  <Card withBorder mb="xs">
                    <Text fw={600} size="sm">
                      Tài liệu kinh nghiệm đã duyệt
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
                  <Empty>Chưa có bài học nào.</Empty>
                ) : null}
              </ScrollArea.Autosize>
            </>
          )}
        </Stack>
      ) : null}
      {view === 'desc' ? (
        <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
          {bundle.loading ? 'Đang tải…' : description || 'Chưa có mô tả.'}
        </Text>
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
              Đường dẫn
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
  onChanged: () => void
}) {
  const [pat, setPat] = useState('')
  const [busy, setBusy] = useState(false)
  return (
    <Modal opened onClose={onClose} title={`Quản lý PAT — ${envDisplayName(env)}`} size="md">
      <Stack gap="xs">
        <Text size="sm" c="dimmed">
          {env.has_pat
            ? 'Đã lưu PAT cho môi trường này.'
            : 'Chưa có PAT. Repo công khai không cần PAT; repo riêng cần PAT để clone/pull.'}
        </Text>
        <PasswordInput
          label="Token GitHub (PAT)"
          placeholder="ghp_… hoặc github_pat_…"
          description="Mỗi môi trường một PAT riêng, chỉ quyền đọc nội dung repo đó. PAT đã lưu không bao giờ hiển thị lại."
          value={pat}
          onChange={(e) => setPat(e.currentTarget.value)}
          required
        />
        <Group gap="xs">
          <Button
            size="sm"
            disabled={!pat.trim() || busy}
            loading={busy}
            onClick={async () => {
              setBusy(true)
              const res = await attempt(() => saveEnvironmentPat(env.id, pat.trim()), 'Đã lưu PAT')
              setBusy(false)
              if (res !== undefined) {
                onChanged()
                onClose()
              }
            }}
          >
            Lưu PAT
          </Button>
          {env.has_pat ? (
            <Button
              size="sm"
              variant="light"
              color="red"
              onClick={async () => {
                const res = await attempt(() => deleteEnvironmentPat(env.id), 'Đã xóa PAT')
                if (res !== undefined) {
                  onChanged()
                  onClose()
                }
              }}
            >
              Xóa PAT
            </Button>
          ) : null}
          <Button size="sm" variant="default" onClick={onClose}>
            Đóng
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
  onChanged: () => void
}) {
  const ctx = useLoad(() => getEnvContext(env.id).catch(() => null as EnvContextData | null), [env.id])
  const [desc, setDesc] = useState<string | null>(null)
  const shown = desc ?? ctx.data?.description ?? env.description ?? ''
  const original = ctx.data?.description ?? env.description ?? ''
  return (
    <Modal opened onClose={onClose} title={`Sửa mô tả — ${envDisplayName(env)}`} size="md">
      <Stack gap="xs">
        <Textarea
          value={shown}
          onChange={(e) => setDesc(e.currentTarget.value)}
          placeholder="Repo này để làm gì, kiến trúc tóm tắt, quy ước…"
          autosize
          minRows={4}
          maxLength={2000}
        />
        <Group justify="flex-end" gap="xs">
          <Button variant="default" onClick={onClose}>
            Thôi
          </Button>
          <Button
            disabled={shown === original}
            onClick={async () => {
              const res = await attempt(() => saveEnvDescription(env.id, shown), 'Đã lưu mô tả')
              if (res !== undefined) {
                onChanged()
                onClose()
              }
            }}
          >
            Lưu mô tả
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
  onChanged: () => void
}) {
  const t = useT()
  const blockers = useLoad(() => loadDeleteBlockers(env.id), [env.id])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const b: DeleteBlockers | undefined = blockers.data
  return (
    <Modal opened onClose={onClose} title={t('env.delete-title')} size="md">
      <Stack gap="xs">
        <Text size="sm">{t('env.delete-message')}</Text>
        {blockers.loading ? (
          <Loading />
        ) : blockers.error ? (
          <Alert color="red">{blockers.error}</Alert>
        ) : b?.blocked ? (
          <Alert color="yellow" title="Không xóa được">
            {b.reasons.join('; ')} — đóng phiên / chờ task xong rồi thử lại.
          </Alert>
        ) : (
          <Text size="sm" c="dimmed">
            Không còn phiên hay task đang hoạt động trong môi trường này.
          </Text>
        )}
        {error ? <Alert color="red">{error}</Alert> : null}
        <Group justify="flex-end" gap="xs">
          <Button variant="default" onClick={onClose}>
            Thôi
          </Button>
          <Button
            color="red"
            loading={busy}
            disabled={!b || b.blocked}
            onClick={async () => {
              setBusy(true)
              setError(null)
              try {
                await removeEnvironment(env.id)
                onChanged()
                onClose()
              } catch (e) {
                setError(e instanceof Error ? e.message : String(e))
              } finally {
                setBusy(false)
              }
            }}
          >
            {t('env.delete')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

// ---------------------------------------------------------------- detail
function EnvDetail({ env, tab, onChanged }: { env: EnvironmentRow; tab: string; onChanged: () => void }) {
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

function EnvOverview({ env, onChanged }: { env: EnvironmentRow; onChanged: () => void }) {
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
                  onClick={async () => {
                    const res = await attempt(() => saveEnvironmentPat(env.id, pat.trim()), t('env.form-pat-saved'))
                    if (res !== undefined) {
                      setPat('')
                      setEditingPat(false)
                      onChanged()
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
                  onConfirm={async () => {
                    const res = await attempt(() => deleteEnvironmentPat(env.id), t('env.form-pat-deleted'))
                    if (res !== undefined) onChanged()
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
          <Loading error={sessions.error} />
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
          <Loading error={tasks.error} />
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
  const { data } = useLoad(() => listSessionMoves(sessionId), [sessionId])
  const moves: SessionMove[] = data ?? []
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
            maxLength={2000}
          />
          <Group gap="xs" mt="xs">
            <Button
              size="xs"
              disabled={shownDesc === (ctxData?.description ?? env.description ?? '')}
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
          <Loading error={ctx.error} />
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
          <Loading label={t('env.context-codemap-building')} />
        ) : codemap.status === 'failed' ? (
          <Stack gap="xs">
            <Text size="sm" c="red">
              {t('env.context-codemap-failed')} {codemap.error ?? '—'}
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
          <Loading error={ctx.error} />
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
          <Loading error={ctx.error} />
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
          <Loading error={exp.error} />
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
          <Loading error={exp.error} />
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
          <Loading error={exp.error} />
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
          <Loading />
        ) : mem.error ? (
          <Loading error={mem.error} />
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
            <Loading />
          ) : mem.error ? (
            <Loading error={mem.error} />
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
