// Trang Connect (UI rebuild): kho công cụ của agent trưởng - MCP, skill,
// nền tảng API. Mỗi mục mới được thêm ở trạng thái tắt và quét ngay lúc thêm;
// chỉ bật được khi lần quét gần nhất đạt và mã chưa đổi kể từ lúc quét
// (BE chặn giống vậy ở endpoint /enable). Công cụ ở đây chỉ phục vụ agent
// trưởng, không vào sandbox worker.
import {
  Alert,
  Badge,
  Button,
  Card,
  Code,
  Group,
  List,
  Loader,
  Modal,
  PasswordInput,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Tabs,
  Table,
  Text,
  Textarea,
  TextInput,
  Title,
} from '@mantine/core'
import { IconCheck, IconPencil, IconPlus, IconRefresh, IconShieldCheck, IconUpload } from '@tabler/icons-react'
import { useRef, useState } from 'react'
import {
  SCAN_STEPS,
  createConnectMcpFull,
  createConnectPlatform,
  createConnectSkill,
  deleteConnectMcp,
  deleteConnectPlatform,
  deleteConnectSkill,
  disableConnectMcp,
  disableConnectPlatform,
  disableConnectSkill,
  enableConnectMcp,
  enableConnectPlatform,
  enableConnectSkill,
  formatEnvVars,
  getConnectInventory,
  getConnectMcpScan,
  getConnectPlatformsView,
  getConnectSkillScan,
  isMissingEndpointError,
  parseEnvVars,
  parseSkillFile,
  scanConnectMcp,
  scanConnectSkill,
  testConnectMcp,
  testConnectPlatform,
  updateConnectMcp,
  updateConnectPlatform,
  updateConnectSkill,
  uploadConnectSkill,
  type ConnectMcpItem,
  type ConnectPlatformView,
  type ConnectSkillItem,
  type ConnectStatus,
  type McpTestResult,
  type PlatformCheck,
  type ScanReport,
  type SkillUploadResult,
} from './Connect.api'
import { ConfirmButton, Empty, Loading, Page } from '../components/common'
import { useT, type DictKey, type TFunction } from '../i18n'
import { attempt, fmtTime, notifyError, notifyOk, useLoad } from '../util'
import './Connect.css'

type T = TFunction
type TabKey = 'mcp' | 'skill' | 'platform'
type Item = ConnectMcpItem | ConnectSkillItem

const STATUS_COLOR: Record<ConnectStatus, string> = {
  enabled: 'teal',
  disabled: 'gray',
  pending_scan: 'yellow',
  pending_approval: 'blue',
}

const STATUS_KEYS: Record<ConnectStatus, DictKey> = {
  enabled: 'connect.status.enabled',
  disabled: 'connect.status.disabled',
  pending_scan: 'connect.status.pending-scan',
  pending_approval: 'connect.status.pending-approval',
}

const VERDICT_KEYS: Record<ScanReport['verdict'], DictKey> = {
  pass: 'connect.verdict.pass',
  fail: 'connect.verdict.fail',
  wait: 'connect.verdict.wait',
}

const PLATFORM_CATALOGUE = [
  { value: 'github', label: 'GitHub' },
  { value: 'ntfy', label: 'ntfy' },
  { value: 'drive', label: 'Google Drive' },
  { value: 'docs', label: 'Google Docs' },
]

function verdictColor(v: ScanReport['verdict']): string {
  return v === 'pass' ? 'teal' : v === 'fail' ? 'red' : 'yellow'
}

function canEnable(item: Item): { ok: boolean; reason?: DictKey } {
  if (item.lock_mismatch) return { ok: false, reason: 'connect.enable.blocked-lock' }
  if (item.last_scan?.verdict !== 'pass') return { ok: false, reason: 'connect.enable.blocked-scan' }
  return { ok: true }
}

function itemEnv(item: ConnectMcpItem): Record<string, string> | undefined {
  const config = (item as unknown as { config?: { env?: Record<string, string> } }).config
  return config?.env
}

type ScanProgress = { name: string; step: number; done: boolean; report: ScanReport | null }

export default function Connect() {
  const t = useT()
  const inv = useLoad(() => getConnectInventory(), [])
  const plat = useLoad(() => getConnectPlatformsView(), [])
  const [tab, setTab] = useState<TabKey>('mcp')
  const [search, setSearch] = useState<Record<TabKey, string>>({ mcp: '', skill: '', platform: '' })
  const [addingMcp, setAddingMcp] = useState(false)
  const [addingSkill, setAddingSkill] = useState(false)
  const [addingPlatform, setAddingPlatform] = useState(false)
  const [editingMcp, setEditingMcp] = useState<ConnectMcpItem | null>(null)
  const [editingSkill, setEditingSkill] = useState<ConnectSkillItem | null>(null)
  const [editingPlatform, setEditingPlatform] = useState<ConnectPlatformView | null>(null)
  const [report, setReport] = useState<{ name: string; report: ScanReport | null } | null>(null)
  const [scanProgress, setScanProgress] = useState<ScanProgress | null>(null)
  const [busy, setBusy] = useState<Record<string, boolean>>({})
  const [scanning, setScanning] = useState<Record<string, boolean>>({})
  const [tests, setTests] = useState<Record<string, McpTestResult>>({})
  const [platformTests, setPlatformTests] = useState<Record<string, PlatformCheck>>({})

  if (!inv.data || !plat.data) return <Loading error={inv.error ?? plat.error} />
  const { mcp, skills } = inv.data
  const platforms = plat.data
  const reload = () => {
    inv.reload()
    plat.reload()
  }
  const setBusyKey = (key: string, value: boolean) => setBusy((s) => ({ ...s, [key]: value }))
  const isBusy = (key: string) => !!busy[key]

  const setSearchKey = (key: TabKey, value: string) => setSearch((s) => ({ ...s, [key]: value }))

  // Quét với hộp tiến độ 3 bước: BE chỉ có một lần gọi POST /scan, 3 bước là
  // tiến độ hiển thị trong lúc chờ BE trả báo cáo, không phải 3 lần quét.
  const runScan = async (kind: 'mcp' | 'skill', item: Item) => {
    const key = `scan-${item.id}`
    setBusyKey(key, true)
    setScanning((s) => ({ ...s, [item.id]: true }))
    setScanProgress({ name: item.name, step: 0, done: false, report: null })
    const timer = window.setInterval(() => {
      setScanProgress((prev) =>
        prev && !prev.done ? { ...prev, step: Math.min(prev.step + 1, SCAN_STEPS.length - 1) } : prev,
      )
    }, 1200)
    try {
      const rep = kind === 'mcp' ? await scanConnectMcp(item.id) : await scanConnectSkill(item.id)
      setScanProgress((prev) => (prev ? { ...prev, step: SCAN_STEPS.length, done: true, report: rep } : prev))
      reload()
    } catch (e) {
      notifyError(e)
      setScanProgress(null)
    } finally {
      window.clearInterval(timer)
      setBusyKey(key, false)
      setScanning((s) => ({ ...s, [item.id]: false }))
    }
  }

  const openReport = async (kind: 'mcp' | 'skill', item: Item) => {
    if (item.last_scan) return setReport({ name: item.name, report: item.last_scan })
    const key = `view-${item.id}`
    setBusyKey(key, true)
    try {
      const rep = kind === 'mcp' ? await getConnectMcpScan(item.id) : await getConnectSkillScan(item.id)
      setReport({ name: item.name, report: rep })
    } catch (e) {
      notifyError(e)
    } finally {
      setBusyKey(key, false)
    }
  }

  const runTest = async (item: ConnectMcpItem) => {
    const key = `test-${item.id}`
    setBusyKey(key, true)
    try {
      const res = await testConnectMcp(item.id)
      setTests((s) => ({ ...s, [item.id]: res }))
    } catch (e) {
      notifyError(e)
    } finally {
      setBusyKey(key, false)
    }
  }

  const toggleEnable = async (kind: 'mcp' | 'skill', item: Item) => {
    const key = `enable-${item.id}`
    setBusyKey(key, true)
    try {
      if (item.enabled) {
        const res = await attempt<ConnectMcpItem | ConnectSkillItem>(
          () => (kind === 'mcp' ? disableConnectMcp(item.id) : disableConnectSkill(item.id)),
          t('connect.disabled.ok'),
        )
        if (res) reload()
      } else {
        const res = await attempt<ConnectMcpItem | ConnectSkillItem>(
          () => (kind === 'mcp' ? enableConnectMcp(item.id) : enableConnectSkill(item.id)),
          t('connect.enabled.ok'),
        )
        if (res) reload()
      }
    } finally {
      setBusyKey(key, false)
    }
  }

  const removeMcp = async (item: ConnectMcpItem) => {
    const res = await attempt(() => deleteConnectMcp(item.id), t('connect.removed.ok'))
    if (res) {
      setEditingMcp(null)
      reload()
    }
  }

  const removeSkill = async (item: ConnectSkillItem) => {
    const res = await attempt(() => deleteConnectSkill(item.id), t('connect.removed.ok'))
    if (res) {
      setEditingSkill(null)
      reload()
    }
  }

  // Upload skill: BE quét ngay rồi trả {tool, scan} nên không quét lại nữa,
  // chỉ hiện hộp kiểm tra ở trạng thái đã xong với báo cáo đó.
  const showCompletedScan = (name: string, scan: ScanReport) => {
    setScanProgress({ name, step: SCAN_STEPS.length, done: true, report: scan })
    reload()
  }

  const togglePlatform = async (item: ConnectPlatformView) => {
    const key = `platform-enable-${item.id}`
    setBusyKey(key, true)
    try {
      const res = await attempt(
        () => (item.enabled ? disableConnectPlatform(item.id) : enableConnectPlatform(item.id)),
        item.enabled ? t('connect.disabled.ok') : t('connect.enabled.ok'),
      )
      if (res) reload()
    } finally {
      setBusyKey(key, false)
    }
  }

  const testPlatform = async (item: ConnectPlatformView) => {
    const key = `platform-test-${item.id}`
    setBusyKey(key, true)
    try {
      const res = await testConnectPlatform(item.id)
      setPlatformTests((s) => ({ ...s, [item.id]: res }))
      reload()
    } catch (e) {
      if (isMissingEndpointError(e)) {
        notifyError(new Error('BE chưa có endpoint thử kết nối nền tảng.'))
      } else {
        notifyError(e)
      }
    } finally {
      setBusyKey(key, false)
    }
  }

  const removePlatform = async (item: ConnectPlatformView) => {
    const res = await attempt(() => deleteConnectPlatform(item.id), t('connect.removed.ok'))
    if (res) {
      setEditingPlatform(null)
      reload()
    }
  }

  const match = (q: string, hay: string) => !q.trim() || hay.toLowerCase().includes(q.trim().toLowerCase())
  const mcpFiltered = mcp.filter((i) => match(search.mcp, `${i.name} ${i.id} ${i.kind} ${i.command ?? ''} ${i.url ?? ''}`))
  const skillFiltered = skills.filter((i) => match(search.skill, `${i.name} ${i.id} ${i.path ?? ''}`))
  const platformFiltered = platforms.filter((p) => match(search.platform, `${p.name} ${p.id} ${p.kind ?? ''} ${p.apiUrl ?? ''}`))
  const mcpOn = mcp.filter((i) => i.enabled).length
  const skillOn = skills.filter((i) => i.enabled).length
  const platformOn = platforms.filter((p) => p.enabled).length

  return (
    <div className="connect-page">
      <Page
        title={t('connect.title')}
        actions={
          <Button variant="default" size="xs" onClick={reload} leftSection={<IconRefresh size={14} />}>
            {t('connect.reload')}
          </Button>
        }
      >
        <Text size="sm" c="dimmed">
          {t('connect.subtitle')}
        </Text>
        <Alert color="blue" icon={<IconShieldCheck size={18} />}>
          {t('connect.lead-only')}
        </Alert>

        <Tabs value={tab} onChange={(v) => v && setTab(v as TabKey)}>
          <Tabs.List>
            <Tabs.Tab value="mcp">MCP</Tabs.Tab>
            <Tabs.Tab value="skill">Skill</Tabs.Tab>
            <Tabs.Tab value="platform">Công cụ</Tabs.Tab>
          </Tabs.List>

          <Tabs.Panel value="mcp" pt="sm">
            <TabToolbar
              search={search.mcp}
              onSearch={(v) => setSearchKey('mcp', v)}
              searchPlaceholder="Tìm MCP theo tên, lệnh, URL…"
              count={`${mcpFiltered.length} mục · ${mcpOn} đang bật`}
              addLabel={t('connect.add-mcp')}
              onAdd={() => setAddingMcp(true)}
            />
            {mcpFiltered.length ? (
              <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} mt="sm">
                {mcpFiltered.map((item) => (
                  <McpCard
                    key={item.id}
                    t={t}
                    item={item}
                    test={tests[item.id]}
                    scanning={!!scanning[item.id]}
                    isBusy={isBusy}
                    onScan={() => runScan('mcp', item)}
                    onView={() => openReport('mcp', item)}
                    onTest={() => runTest(item)}
                    onToggle={() => toggleEnable('mcp', item)}
                    onEdit={() => setEditingMcp(item)}
                  />
                ))}
              </SimpleGrid>
            ) : (
              <Empty>{t('connect.inventory.empty-mcp')}</Empty>
            )}
            <Alert color="orange" title={t('connect.package-limits.title')} mt="md">
              <List size="sm" spacing={2}>
                <List.Item>{t('connect.package-limits.limit-1')}</List.Item>
                <List.Item>{t('connect.package-limits.limit-2')}</List.Item>
                <List.Item>{t('connect.package-limits.limit-3')}</List.Item>
                <List.Item>{t('connect.package-limits.limit-4')}</List.Item>
                <List.Item>{t('connect.package-limits.limit-5')}</List.Item>
              </List>
            </Alert>
          </Tabs.Panel>

          <Tabs.Panel value="skill" pt="sm">
            <TabToolbar
              search={search.skill}
              onSearch={(v) => setSearchKey('skill', v)}
              searchPlaceholder="Tìm skill theo tên, đường dẫn…"
              count={`${skillFiltered.length} mục · ${skillOn} đang bật`}
              addLabel={t('connect.add-skill')}
              onAdd={() => setAddingSkill(true)}
            />
            {skillFiltered.length ? (
              <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} mt="sm">
                {skillFiltered.map((item) => (
                  <SkillCard
                    key={item.id}
                    t={t}
                    item={item}
                    scanning={!!scanning[item.id]}
                    isBusy={isBusy}
                    onScan={() => runScan('skill', item)}
                    onView={() => openReport('skill', item)}
                    onToggle={() => toggleEnable('skill', item)}
                    onEdit={() => setEditingSkill(item)}
                  />
                ))}
              </SimpleGrid>
            ) : (
              <Empty>{t('connect.inventory.empty-skills')}</Empty>
            )}
          </Tabs.Panel>

          <Tabs.Panel value="platform" pt="sm">
            <TabToolbar
              search={search.platform}
              onSearch={(v) => setSearchKey('platform', v)}
              searchPlaceholder="Tìm nền tảng theo tên…"
              count={`${platformFiltered.length} mục · ${platformOn} đang bật`}
              addLabel="Thêm nền tảng"
              onAdd={() => setAddingPlatform(true)}
            />
            {platformFiltered.length ? (
              <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} mt="sm">
                {platformFiltered.map((p) => (
                  <PlatformCard
                    key={p.id}
                    t={t}
                    item={p}
                    test={platformTests[p.id]}
                    isBusy={isBusy}
                    onToggle={() => togglePlatform(p)}
                    onTest={() => testPlatform(p)}
                    onEdit={() => setEditingPlatform(p)}
                  />
                ))}
              </SimpleGrid>
            ) : (
              <Empty>{t('connect.inventory.empty-platforms')}</Empty>
            )}
            <Alert color="yellow" title={t('connect.platform-checklist.title')} mt="md">
              <List size="sm" spacing={2}>
                <List.Item>{t('connect.platform-checklist.scope')}</List.Item>
                <List.Item>{t('connect.platform-checklist.secret')}</List.Item>
                <List.Item>{t('connect.platform-checklist.official')}</List.Item>
              </List>
            </Alert>
          </Tabs.Panel>
        </Tabs>

        {addingMcp ? (
          <AddMcpModal
            t={t}
            onClose={() => setAddingMcp(false)}
            onAdded={(item) => {
              setAddingMcp(false)
              runScan('mcp', item)
            }}
          />
        ) : null}
        {addingSkill ? (
          <AddSkillModal
            t={t}
            onClose={() => setAddingSkill(false)}
            onAdded={(item) => {
              setAddingSkill(false)
              runScan('skill', item)
            }}
            onUploaded={(result) => {
              setAddingSkill(false)
              showCompletedScan(result.tool.name, result.scan)
            }}
          />
        ) : null}
        {addingPlatform ? (
          <AddPlatformModal
            t={t}
            platforms={platforms}
            onClose={() => setAddingPlatform(false)}
            onSaved={() => {
              setAddingPlatform(false)
              reload()
            }}
          />
        ) : null}
        {editingPlatform ? (
          <EditPlatformModal
            t={t}
            item={editingPlatform}
            onClose={() => setEditingPlatform(null)}
            onSaved={() => {
              setEditingPlatform(null)
              reload()
            }}
            onRemove={() => removePlatform(editingPlatform)}
          />
        ) : null}
        {editingMcp ? (
          <EditMcpModal
            t={t}
            item={editingMcp}
            onClose={() => setEditingMcp(null)}
            onSaved={(item, rescanned) => {
              setEditingMcp(null)
              if (rescanned) {
                notifyOk('Đã lưu và quét lại — mục đang tắt cho tới khi quét đạt.')
                runScan('mcp', item)
              } else {
                reload()
              }
            }}
            onRemove={() => removeMcp(editingMcp)}
          />
        ) : null}
        {editingSkill ? (
          <EditSkillModal
            t={t}
            item={editingSkill}
            onClose={() => setEditingSkill(null)}
            onSaved={(item, rescanned) => {
              setEditingSkill(null)
              if (rescanned) {
                notifyOk('Đã lưu và quét lại — mục đang tắt cho tới khi quét đạt.')
                runScan('skill', item)
              } else {
                reload()
              }
            }}
            onRemove={() => removeSkill(editingSkill)}
          />
        ) : null}
        {scanProgress ? (
          <ScanProgressModal
            progress={scanProgress}
            onClose={() => setScanProgress(null)}
            onViewReport={() => {
              if (scanProgress.report) setReport({ name: scanProgress.name, report: scanProgress.report })
              setScanProgress(null)
            }}
          />
        ) : null}
        {report ? <ScanReportModal t={t} name={report.name} report={report.report} onClose={() => setReport(null)} /> : null}
      </Page>
    </div>
  )
}

function TabToolbar({
  search,
  onSearch,
  searchPlaceholder,
  count,
  addLabel,
  onAdd,
}: {
  search: string
  onSearch: (v: string) => void
  searchPlaceholder: string
  count: string
  addLabel: string
  onAdd: () => void
}) {
  return (
    <Group gap="sm" wrap="wrap">
      <TextInput
        style={{ flex: 1, minWidth: 200 }}
        placeholder={searchPlaceholder}
        value={search}
        onChange={(e) => onSearch(e.currentTarget.value)}
      />
      <Text size="sm" c="dimmed">
        {count}
      </Text>
      <Button size="xs" onClick={onAdd} leftSection={<IconPlus size={14} />}>
        {addLabel}
      </Button>
    </Group>
  )
}

function StatusBadge({ t, status }: { t: T; status: ConnectStatus }) {
  return (
    <Badge color={STATUS_COLOR[status]} variant="light">
      {t(STATUS_KEYS[status])}
    </Badge>
  )
}

// Nhãn quét bảo mật trên thẻ: đang quét / chưa quét / an toàn kèm ngày quét
// và phiên bản scanner / cảnh báo kèm rule đầu tiên / chờ duyệt.
function ScanLabel({ t, item, scanning, onView }: { t: T; item: Item; scanning: boolean; onView: () => void }) {
  const scan = item.last_scan
  if (scanning)
    return (
      <Badge color="yellow" variant="light">
        Đang quét…
      </Badge>
    )
  if (!scan)
    return (
      <Badge color="gray" variant="light">
        Chưa quét
      </Badge>
    )
  if (scan.verdict === 'pass')
    return (
      <Button variant="subtle" size="compact-xs" color="teal" onClick={onView}>
        {`An toàn · ${fmtTime(scan.scanned_at)} · ${scan.scanner} ${scan.scanner_version}`}
      </Button>
    )
  if (scan.verdict === 'fail') {
    const first = scan.findings[0]
    return (
      <Stack gap={2}>
        <Button variant="subtle" size="compact-xs" color="red" onClick={onView}>
          Cảnh báo
        </Button>
        {first ? (
          <Group gap="xs">
            <Code>{first.rule}</Code>
            <Badge
              color={first.severity === 'critical' || first.severity === 'high' ? 'red' : first.severity === 'medium' ? 'orange' : 'gray'}
              variant="light"
            >
              {first.severity}
            </Badge>
          </Group>
        ) : null}
      </Stack>
    )
  }
  return (
    <Button variant="subtle" size="compact-xs" color="yellow" onClick={onView}>
      Chờ duyệt
    </Button>
  )
}

function CardFoot({
  t,
  item,
  isBusy,
  onScan,
  onToggle,
  onEdit,
  onTest,
}: {
  t: T
  item: Item
  isBusy: (key: string) => boolean
  onScan: () => void
  onToggle: () => void
  onEdit: () => void
  onTest?: () => void
}) {
  const gate = canEnable(item)
  const enableDisabled = !item.enabled && !gate.ok
  return (
    <Group justify="space-between" className="connect-card-foot">
      <Switch
        size="sm"
        checked={item.enabled}
        disabled={isBusy(`enable-${item.id}`) || enableDisabled}
        onChange={onToggle}
        aria-label={item.enabled ? t('connect.disable') : t('connect.enable')}
        title={!item.enabled && gate.reason ? t(gate.reason) : undefined}
      />
      <Group gap="xs">
        {onTest ? (
          <Button size="xs" variant="default" loading={isBusy(`test-${item.id}`)} onClick={onTest}>
            {t('connect.test')}
          </Button>
        ) : null}
        <Button size="xs" variant="light" loading={isBusy(`scan-${item.id}`)} onClick={onScan}>
          Quét lại
        </Button>
        <Button size="xs" variant="default" leftSection={<IconPencil size={13} />} onClick={onEdit}>
          Sửa
        </Button>
      </Group>
    </Group>
  )
}

function McpCard({
  t,
  item,
  test,
  scanning,
  isBusy,
  onScan,
  onView,
  onTest,
  onToggle,
  onEdit,
}: {
  t: T
  item: ConnectMcpItem
  test?: McpTestResult
  scanning: boolean
  isBusy: (key: string) => boolean
  onScan: () => void
  onView: () => void
  onTest: () => void
  onToggle: () => void
  onEdit: () => void
}) {
  const builtin = item.kind === 'builtin'
  const rows: [string, string][] = []
  if (item.source) rows.push(['Nguồn', item.source])
  if (item.command) rows.push([t('connect.command'), [item.command, ...(item.args ?? [])].join(' ')])
  if (item.package_name) rows.push([t('connect.add-mcp.package'), `${item.package_name}@${item.version ?? '?'}`])
  if (item.url) rows.push([t('connect.url'), item.url])
  const gate = canEnable(item)
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start">
          <div>
            <Text fw={600}>{item.name}</Text>
            <Text size="xs" c="dimmed">
              {item.kind} · {item.id}
            </Text>
          </div>
          <StatusBadge t={t} status={item.status} />
        </Group>
        {rows.map(([k, v]) => (
          <Text key={k} size="sm" lineClamp={2}>
            <Text span c="dimmed">
              {k}:{' '}
            </Text>
            <Code>{v}</Code>
          </Text>
        ))}
        <Text size="sm">
          <Text span c="dimmed">
            {t('connect.tools')}:{' '}
          </Text>
          {item.tools?.length ? item.tools.join(', ') : t('connect.tools.none')}
        </Text>
        <ScanLabel t={t} item={item} scanning={scanning} onView={onView} />
        {item.lock_mismatch ? (
          <Text size="xs" c="red">
            {t('connect.lock.mismatch')}
          </Text>
        ) : null}
        {!item.enabled && !gate.ok && gate.reason ? (
          <Text size="xs" c="orange">
            {t(gate.reason)}
          </Text>
        ) : null}
        {test ? (
          <Alert color={test.ok ? 'teal' : 'red'} title={test.ok ? t('connect.test.ok') : t('connect.test.fail')}>
            <Text size="sm">{test.detail ?? ''}</Text>
            {test.tools?.length ? (
              <Text size="xs" mt={4}>
                {`${t('connect.tools')}: ${test.tools.join(', ')}`}
              </Text>
            ) : null}
          </Alert>
        ) : null}
      </Stack>
      {builtin ? null : (
        <CardFoot t={t} item={item} isBusy={isBusy} onScan={onScan} onToggle={onToggle} onEdit={onEdit} onTest={onTest} />
      )}
    </Card>
  )
}

function SkillCard({
  t,
  item,
  scanning,
  isBusy,
  onScan,
  onView,
  onToggle,
  onEdit,
}: {
  t: T
  item: ConnectSkillItem
  scanning: boolean
  isBusy: (key: string) => boolean
  onScan: () => void
  onView: () => void
  onToggle: () => void
  onEdit: () => void
}) {
  const gate = canEnable(item)
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start">
          <div>
            <Text fw={600}>{item.name}</Text>
            <Text size="xs" c="dimmed">
              skill · {item.id}
            </Text>
          </div>
          <StatusBadge t={t} status={item.status} />
        </Group>
        {item.path ? (
          <Text size="sm">
            <Text span c="dimmed">
              {t('connect.add-skill.path')}:{' '}
            </Text>
            <Code>{item.path}</Code>
          </Text>
        ) : null}
        <ScanLabel t={t} item={item} scanning={scanning} onView={onView} />
        {item.lock_mismatch ? (
          <Text size="xs" c="red">
            {t('connect.lock.mismatch')}
          </Text>
        ) : null}
        {!item.enabled && !gate.ok && gate.reason ? (
          <Text size="xs" c="orange">
            {t(gate.reason)}
          </Text>
        ) : null}
      </Stack>
      <CardFoot t={t} item={item} isBusy={isBusy} onScan={onScan} onToggle={onToggle} onEdit={onEdit} />
    </Card>
  )
}

function PlatformCard({
  t,
  item,
  test,
  isBusy,
  onToggle,
  onTest,
  onEdit,
}: {
  t: T
  item: ConnectPlatformView
  test?: PlatformCheck
  isBusy: (key: string) => boolean
  onToggle: () => void
  onTest: () => void
  onEdit: () => void
}) {
  const custom = item.source === 'custom'
  const check = test ?? item.lastCheck
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start">
          <div>
            <Text fw={600}>{item.name}</Text>
            <Text size="xs" c="dimmed">
              {custom ? 'nền tảng tự thêm' : 'nền tảng'}
              {item.kind ? ` · ${item.kind}` : ''}
            </Text>
          </div>
          <Badge color={item.status === 'configured' ? 'teal' : 'gray'} variant="light">
            {item.status === 'configured' ? t('connect.status.configured') : t('connect.status.not-configured')}
          </Badge>
        </Group>
        {item.apiUrl ? (
          <Text size="sm">
            <Text span c="dimmed">
              Địa chỉ API:{' '}
            </Text>
            <Code>{item.apiUrl}</Code>
          </Text>
        ) : null}
        {item.detail ? (
          <Text size="sm" c="dimmed">
            {item.detail}
          </Text>
        ) : null}
        {check ? (
          <Text size="sm" c={check.ok ? 'teal' : 'red'}>
            {check.ok
              ? `Kiểm tra gần nhất: tới được${check.status != null ? ` (HTTP ${check.status}` : ''}${check.ms != null ? ` · ${check.ms} ms` : ''}${check.status != null ? ')' : ''}${check.checked_at ? ` · ${fmtTime(check.checked_at)}` : ''}`
              : `Kiểm tra gần nhất: không tới được${check.error ? ` - ${check.error}` : ''}`}
          </Text>
        ) : null}
        {check?.note ? (
          <Text size="xs" c="dimmed">
            {check.note}
          </Text>
        ) : null}
        <Text size="xs" c="dimmed">
          Platform là địa chỉ API, không phải mã chạy nên không qua cổng quét mã.
        </Text>
      </Stack>
      <Group justify="space-between" className="connect-card-foot">
        <Switch
          size="sm"
          checked={item.enabled}
          disabled={isBusy(`platform-enable-${item.id}`)}
          onChange={onToggle}
          aria-label={item.enabled ? t('connect.disable') : t('connect.enable')}
        />
        <Group gap="xs">
          <Button size="xs" variant="default" loading={isBusy(`platform-test-${item.id}`)} onClick={onTest}>
            Thử kết nối
          </Button>
          {custom ? (
            <Button size="xs" variant="default" leftSection={<IconPencil size={13} />} onClick={onEdit}>
              Sửa
            </Button>
          ) : null}
        </Group>
      </Group>
    </Card>
  )
}

function ScanProgressModal({
  progress,
  onClose,
  onViewReport,
}: {
  progress: ScanProgress
  onClose: () => void
  onViewReport: () => void
}) {
  return (
    <Modal opened onClose={onClose} title={`Kiểm tra bảo mật: ${progress.name}`} size="md" closeOnClickOutside={false}>
      <Stack>
        {SCAN_STEPS.map((step, i) => {
          const done = progress.done || i < progress.step
          const active = !progress.done && i === progress.step
          return (
            <Group key={step.id} gap="sm" className="connect-scan-step">
              {done ? <IconCheck size={16} color="teal" /> : active ? <Loader size="xs" /> : <Text size="sm" c="dimmed">·</Text>}
              <Text size="sm" c={done || active ? undefined : 'dimmed'}>
                {step.label}
              </Text>
            </Group>
          )
        })}
        {progress.done && progress.report ? (
          <Alert color={verdictColor(progress.report.verdict)}>
            {progress.report.verdict === 'pass'
              ? `An toàn — quét xong lúc ${fmtTime(progress.report.scanned_at)} bằng ${progress.report.scanner} ${progress.report.scanner_version}.`
              : progress.report.verdict === 'fail'
                ? `Cảnh báo — ${progress.report.findings.length} phát hiện, xem chi tiết trong báo cáo.`
                : 'Chờ duyệt — mục này chưa đủ điều kiện bật.'}
          </Alert>
        ) : null}
        <Group justify="flex-end">
          {progress.done && progress.report ? (
            <Button variant="default" onClick={onViewReport}>
              Xem báo cáo
            </Button>
          ) : null}
          <Button onClick={onClose} disabled={!progress.done}>
            Đóng
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function ScanReportModal({ t, name, report, onClose }: { t: T; name: string; report: ScanReport | null; onClose: () => void }) {
  return (
    <Modal opened onClose={onClose} title={`${t('connect.scan.view')}: ${name}`} size="lg">
      {!report ? (
        <Empty>{t('connect.scan.none')}</Empty>
      ) : (
        <Stack>
          <Group gap="xs">
            <Badge color={verdictColor(report.verdict)} variant="light">
              {t(VERDICT_KEYS[report.verdict])}
            </Badge>
            <Text size="sm" c="dimmed">
              {t('connect.scan.scanner')}: {report.scanner} {report.scanner_version}
            </Text>
            <Text size="sm" c="dimmed">
              {t('connect.scan.scanned-at')}: {fmtTime(report.scanned_at)}
            </Text>
          </Group>
          {report.verdict === 'wait' ? (
            <Alert color="yellow" title={t('connect.wait.reason')}>
              {report.wait_reason ?? t('connect.wait.quarantine')}
            </Alert>
          ) : null}
          <Title order={4}>{t('connect.scan.findings')}</Title>
          {report.findings.length ? (
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t('connect.scan.rule')}</Table.Th>
                  <Table.Th>{t('connect.scan.severity')}</Table.Th>
                  <Table.Th>{t('connect.scan.message')}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {report.findings.map((f, i) => (
                  <Table.Tr key={i}>
                    <Table.Td>
                      <Code>{f.rule}</Code>
                    </Table.Td>
                    <Table.Td>
                      <Badge color={f.severity === 'critical' || f.severity === 'high' ? 'red' : f.severity === 'medium' ? 'orange' : 'gray'} variant="light">
                        {f.severity}
                      </Badge>
                    </Table.Td>
                    <Table.Td>{f.message}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          ) : (
            <Empty>{t('connect.scan.findings.none')}</Empty>
          )}
          <Group justify="flex-end">
            <Button onClick={onClose}>{t('connect.cancel')}</Button>
          </Group>
        </Stack>
      )}
    </Modal>
  )
}

function AddMcpModal({ t, onClose, onAdded }: { t: T; onClose: () => void; onAdded: (item: ConnectMcpItem) => void }) {
  const [name, setName] = useState('')
  const [kind, setKind] = useState<'local' | 'remote'>('local')
  const [command, setCommand] = useState('')
  const [args, setArgs] = useState('')
  const [envText, setEnvText] = useState('')
  const [url, setUrl] = useState('')
  const [auth, setAuth] = useState('')
  const [draftId, setDraftId] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<McpTestResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [testBusy, setTestBusy] = useState(false)

  const buildBody = () =>
    kind === 'local'
      ? {
          name: name.trim(),
          kind: 'source' as const,
          command: command.trim(),
          args: args.trim() ? args.split('\n').map((a) => a.trim()).filter(Boolean) : undefined,
          env: parseEnvVars(envText),
        }
      : {
          name: name.trim(),
          kind: 'remote' as const,
          url: url.trim(),
          auth_header: auth.trim() ? auth.trim() : undefined,
        }

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error('Cần tên cho MCP.'))
    if (kind === 'local' && !command.trim()) return notifyError(new Error('MCP local cần lệnh chạy.'))
    if (kind === 'remote' && !url.trim()) return notifyError(new Error('MCP remote cần URL.'))
    if (kind === 'remote' && !url.trim().startsWith('https://')) return notifyError(new Error('MCP remote phải dùng https://'))
    setBusy(true)
    try {
      // Đã thử kết nối trước đó thì mục nháp đã tạo rồi: quét luôn mục đó.
      const created = draftId
        ? { id: draftId, name: name.trim() } as ConnectMcpItem
        : await createConnectMcpFull(buildBody())
      onAdded(created)
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  const testConnection = async () => {
    if (kind !== 'remote') return
    if (!url.trim()) return notifyError(new Error('Nhập URL trước khi thử kết nối.'))
    if (!url.trim().startsWith('https://')) return notifyError(new Error('MCP remote phải dùng https://'))
    if (!name.trim()) return notifyError(new Error('Cần tên cho MCP trước khi thử kết nối.'))
    setTestBusy(true)
    try {
      let id = draftId
      if (!id) {
        const created = await createConnectMcpFull(buildBody())
        id = created.id
        setDraftId(id)
      }
      const res = await testConnectMcp(id)
      setTestResult(res)
    } catch (e) {
      notifyError(e)
    } finally {
      setTestBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={t('connect.add-mcp.title')} size="lg">
      <Stack>
        <TextInput label={t('connect.add-mcp.name')} placeholder={t('connect.add-mcp.name.placeholder')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <Select
          label={t('connect.add-mcp.kind')}
          data={[
            { value: 'local', label: 'Local' },
            { value: 'remote', label: 'Remote' },
          ]}
          value={kind}
          onChange={(v) => setKind((v as 'local' | 'remote') ?? 'local')}
          allowDeselect={false}
        />
        {kind === 'local' ? (
          <>
            <TextInput label={t('connect.add-mcp.command')} placeholder={t('connect.add-mcp.command.placeholder')} value={command} onChange={(e) => setCommand(e.currentTarget.value)} required />
            <Textarea label={t('connect.add-mcp.args')} value={args} onChange={(e) => setArgs(e.currentTarget.value)} autosize minRows={2} />
            <Textarea
              label="Biến môi trường (mỗi dòng KEY=VALUE)"
              placeholder={'vd: API_KEY=…'}
              value={envText}
              onChange={(e) => setEnvText(e.currentTarget.value)}
              autosize
              minRows={2}
            />
            <Text size="xs" c="dimmed">
              Biến môi trường được lưu kèm cấu hình; runtime stdio hiện chưa export các biến này, cần BE hỗ trợ mới có tác dụng thật.
            </Text>
          </>
        ) : null}
        {kind === 'remote' ? (
          <>
            <TextInput label={t('connect.add-mcp.url')} placeholder={t('connect.add-mcp.url.placeholder')} value={url} onChange={(e) => setUrl(e.currentTarget.value)} required />
            <PasswordInput label={t('connect.add-mcp.auth')} placeholder={t('connect.add-mcp.auth.placeholder')} value={auth} onChange={(e) => setAuth(e.currentTarget.value)} autoComplete="off" />
            <Group>
              <Button variant="default" loading={testBusy} onClick={testConnection}>
                Thử kết nối
              </Button>
              {draftId ? (
                <Text size="xs" c="dimmed">
                  Đã tạo mục nháp (đang tắt) để thử kết nối.
                </Text>
              ) : null}
            </Group>
            {testResult ? (
              <Alert color={testResult.ok ? 'teal' : 'red'} title={testResult.ok ? t('connect.test.ok') : t('connect.test.fail')}>
                <Text size="sm">{testResult.detail ?? ''}</Text>
                {testResult.tools?.length ? (
                  <Text size="xs" mt={4}>
                    {`${t('connect.tools')}: ${testResult.tools.join(', ')}`}
                  </Text>
                ) : null}
              </Alert>
            ) : null}
          </>
        ) : null}
        <Text size="xs" c="dimmed">
          {t('connect.added-next')}
        </Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t('connect.cancel')}
          </Button>
          <Button loading={busy} onClick={submit}>
            {t('connect.add-mcp.submit')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function AddSkillModal({
  t,
  onClose,
  onAdded,
  onUploaded,
}: {
  t: T
  onClose: () => void
  onAdded: (item: ConnectSkillItem) => void
  onUploaded: (result: SkillUploadResult) => void
}) {
  const [fileName, setFileName] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [metaName, setMetaName] = useState('')
  const [metaDesc, setMetaDesc] = useState('')
  const [metaVersion, setMetaVersion] = useState('')
  const [serverPath, setServerPath] = useState('')
  const [dragging, setDragging] = useState(false)
  const [busy, setBusy] = useState(false)
  const inputRef = useRef<HTMLInputElement | null>(null)

  const takeFile = async (f: File) => {
    setFile(f)
    setFileName(f.name)
    if (/\.md$/i.test(f.name)) {
      const text = await f.text()
      const meta = parseSkillFile(text, f.name)
      setMetaName(meta.name)
      setMetaDesc(meta.description)
      setMetaVersion(meta.version)
    } else if (/\.zip$/i.test(f.name)) {
      setMetaName(f.name.replace(/\.zip$/i, '').replace(/[-_]+/g, ' ').trim())
      notifyOk('Đã nhận file .zip — tên/mô tả/phiên bản lấy từ file .md trong zip khi tải lên.')
    } else {
      notifyError(new Error('Chỉ nhận file .md hoặc .zip.'))
    }
  }

  const submit = async () => {
    if (!metaName.trim() && !file) return notifyError(new Error('Chọn file .md/.zip hoặc nhập đường dẫn thư mục skill trên server.'))
    setBusy(true)
    try {
      // Ưu tiên tải file lên: BE tự trích tên/mô tả/phiên bản từ nội dung,
      // lưu file rồi QUÉT NGAY và trả {tool, scan} nên FE không quét lại nữa.
      if (file) {
        try {
          const result = await uploadConnectSkill(file)
          onUploaded(result)
          return
        } catch (e) {
          if (!isMissingEndpointError(e)) throw e
          if (!serverPath.trim()) {
            notifyError(new Error('BE chưa có endpoint tải file skill lên — nhập đường dẫn thư mục skill trên server để thêm.'))
            return
          }
          // Rơi xuống tạo bằng đường dẫn server bên dưới.
        }
      }
      if (!metaName.trim()) return notifyError(new Error('Cần tên cho skill.'))
      if (!serverPath.trim()) {
        notifyError(new Error('Chọn file .md/.zip hoặc nhập đường dẫn thư mục skill trên server.'))
        return
      }
      const created = await createConnectSkill({ name: metaName.trim(), path: serverPath.trim() })
      onAdded(created)
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={t('connect.add-skill.title')} size="lg">
      <Stack>
        <div
          className={`connect-dropzone${dragging ? ' dragging' : ''}`}
          onClick={() => inputRef.current?.click()}
          onDragOver={(e) => {
            e.preventDefault()
            setDragging(true)
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault()
            setDragging(false)
            const f = e.dataTransfer.files?.[0]
            if (f) void takeFile(f)
          }}
        >
          <IconUpload size={20} />
          <Text size="sm" mt="xs">
            {fileName ? `Đã chọn: ${fileName}` : 'Kéo-thả file .md/.zip vào đây, hoặc bấm để chọn file'}
          </Text>
          <Text size="xs" c="dimmed">
            Tên, mô tả và phiên bản tự điền từ nội dung file, sửa tay lại được. Khi tải file lên, BE tự trích lại từ nội dung file.
          </Text>
        </div>
        <input
          ref={inputRef}
          type="file"
          accept=".md,.zip"
          hidden
          onChange={(e) => {
            const f = e.target.files?.[0]
            if (f) void takeFile(f)
          }}
        />
        <TextInput label={t('connect.add-skill.name')} value={metaName} onChange={(e) => setMetaName(e.currentTarget.value)} required />
        <TextInput label="Mô tả" value={metaDesc} onChange={(e) => setMetaDesc(e.currentTarget.value)} />
        <TextInput label="Phiên bản" placeholder="vd: 1.0.0" value={metaVersion} onChange={(e) => setMetaVersion(e.currentTarget.value)} />
        <TextInput
          label="Đường dẫn thư mục skill trên server (dùng khi file đã có sẵn trên server)"
          placeholder={t('connect.add-skill.path.placeholder')}
          value={serverPath}
          onChange={(e) => setServerPath(e.currentTarget.value)}
        />
        <Text size="xs" c="dimmed">
          {t('connect.added-next')}
        </Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t('connect.cancel')}
          </Button>
          <Button loading={busy} onClick={submit}>
            {t('connect.add-skill.submit')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function AddPlatformModal({
  t,
  platforms,
  onClose,
  onSaved,
}: {
  t: T
  platforms: ConnectPlatformView[]
  onClose: () => void
  onSaved: () => void
}) {
  const [platformId, setPlatformId] = useState<string>('github')
  const [name, setName] = useState('')
  const [apiUrl, setApiUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [draftId, setDraftId] = useState<string | null>(null)
  // Key đã gửi kèm lúc tạo nháp (để submit biết key có đổi sau đó không —
  // PUT không nhận api_key nên đổi key sau khi tạo nháp thì tạo lại mục).
  const [draftApiKey, setDraftApiKey] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<PlatformCheck | null>(null)
  const [busy, setBusy] = useState(false)
  const [testBusy, setTestBusy] = useState(false)
  const isCustom = platformId === 'custom'
  const selected = platforms.find((p) => p.id === platformId)

  const testConnection = async () => {
    setTestBusy(true)
    try {
      let id = draftId
      if (isCustom) {
        if (!name.trim()) return notifyError(new Error('Cần tên cho nền tảng.'))
        if (!apiUrl.trim()) return notifyError(new Error('Cần địa chỉ API.'))
        if (!id) {
          const created = await createConnectPlatform({
            name: name.trim(),
            api_url: apiUrl.trim(),
            ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
          })
          id = created.id
          setDraftId(id)
          setDraftApiKey(apiKey.trim() || null)
        }
      } else {
        id = platformId
      }
      const res = await testConnectPlatform(id)
      setTestResult(res)
    } catch (e) {
      if (isMissingEndpointError(e)) {
        setTestResult({
          ok: false,
          error: 'BE chưa có endpoint thử kết nối nền tảng.',
        })
      } else {
        notifyError(e)
      }
    } finally {
      setTestBusy(false)
    }
  }

  const submit = async () => {
    setBusy(true)
    try {
      if (isCustom) {
        if (!name.trim()) return notifyError(new Error('Cần tên cho nền tảng.'))
        if (!apiUrl.trim()) return notifyError(new Error('Cần địa chỉ API.'))
        if (draftId) {
          if (apiKey.trim() !== (draftApiKey ?? '')) {
            // Key đã đổi sau khi tạo nháp (PUT không nhận api_key): xóa nháp
            // rồi tạo lại với key hiện tại để key đã lưu khớp ô nhập.
            await deleteConnectPlatform(draftId)
            await createConnectPlatform({
              name: name.trim(),
              api_url: apiUrl.trim(),
              ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
            })
          } else {
            await updateConnectPlatform(draftId, { name: name.trim(), api_url: apiUrl.trim() })
          }
        } else {
          await createConnectPlatform({
            name: name.trim(),
            api_url: apiUrl.trim(),
            ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
          })
        }
        notifyOk('Đã thêm nền tảng.')
        onSaved()
      } else {
        await enableConnectPlatform(platformId)
        notifyOk('Đã bật nền tảng.')
        onSaved()
      }
    } catch (e) {
      if (isMissingEndpointError(e)) {
        notifyError(new Error('BE chưa có endpoint nền tảng tự thêm.'))
      } else {
        notifyError(e)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title="Thêm nền tảng" size="lg">
      <Stack>
        <Select
          label="Loại nền tảng"
          data={[...PLATFORM_CATALOGUE, { value: 'custom', label: 'Nền tảng khác (tự thêm)' }]}
          value={platformId}
          onChange={(v) => {
            setPlatformId(v ?? 'github')
            setTestResult(null)
          }}
          allowDeselect={false}
        />
        {isCustom ? (
          <>
            <TextInput label="Tên" placeholder="vd: Acme API" value={name} onChange={(e) => setName(e.currentTarget.value)} required />
            <TextInput label="Địa chỉ API" placeholder="https://api.… " value={apiUrl} onChange={(e) => setApiUrl(e.currentTarget.value)} required />
            {draftId ? (
              <Text size="xs" c="dimmed">
                Đã tạo mục nháp (đang tắt) để thử kết nối.
              </Text>
            ) : null}
          </>
        ) : (
          <Text size="sm" c="dimmed">
            {selected ? `${selected.name} - ${selected.status === 'configured' ? t('connect.status.configured') : t('connect.status.not-configured')}` : ''}
            {selected?.apiUrl ? ` · ${selected.apiUrl}` : ' · địa chỉ kiểm tra công khai của hãng'}
          </Text>
        )}
        {isCustom ? (
          <>
            <PasswordInput label="API key" placeholder="Nhập API key" value={apiKey} onChange={(e) => setApiKey(e.currentTarget.value)} autoComplete="off" />
            <Text size="xs" c="dimmed">
              API key được niêm phong trên server (file riêng, không bao giờ trả về hay ghi vào DB). Thử kết nối không gửi secret theo request.
            </Text>
          </>
        ) : null}
        <Group>
          <Button variant="default" loading={testBusy} onClick={testConnection}>
            Thử kết nối
          </Button>
        </Group>
        {testResult ? (
          <Alert color={testResult.ok ? 'teal' : 'red'} title={testResult.ok ? t('connect.test.ok') : t('connect.test.fail')}>
            <Text size="sm">
              {testResult.ok
                ? `Tới được${testResult.status != null ? ` (HTTP ${testResult.status}` : ''}${testResult.ms != null ? ` · ${testResult.ms} ms` : ''}${testResult.status != null ? ')' : ''}${testResult.url ? ` · ${testResult.url}` : ''}`
                : (testResult.error ?? 'Không tới được.')}
            </Text>
            {testResult.note ? (
              <Text size="xs" mt={4}>
                {testResult.note}
              </Text>
            ) : null}
          </Alert>
        ) : null}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t('connect.cancel')}
          </Button>
          <Button loading={busy} onClick={submit}>
            {isCustom ? 'Thêm nền tảng' : 'Bật nền tảng'}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function EditPlatformModal({
  t,
  item,
  onClose,
  onSaved,
  onRemove,
}: {
  t: T
  item: ConnectPlatformView
  onClose: () => void
  onSaved: () => void
  onRemove: () => void
}) {
  const [name, setName] = useState(item.name)
  const [apiUrl, setApiUrl] = useState(item.apiUrl ?? '')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error('Cần tên cho nền tảng.'))
    if (!apiUrl.trim()) return notifyError(new Error('Cần địa chỉ API.'))
    setBusy(true)
    try {
      await updateConnectPlatform(item.id, { name: name.trim(), api_url: apiUrl.trim() })
      notifyOk('Đã lưu nền tảng.')
      onSaved()
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={`Sửa nền tảng: ${item.name}`} size="lg">
      <Stack>
        <TextInput label="Tên" value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <TextInput label="Địa chỉ API" value={apiUrl} onChange={(e) => setApiUrl(e.currentTarget.value)} required />
        <Text size="xs" c="dimmed">
          Đổi địa chỉ thì lần kiểm tra cũ hết giá trị.
        </Text>
        <Group justify="space-between">
          <ConfirmButton
            size="xs"
            variant="subtle"
            color="red"
            label={t('connect.remove')}
            title={t('connect.remove.title')}
            message={t('connect.remove.message')}
            confirmLabel={t('connect.remove.confirm')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button loading={busy} onClick={submit}>
              Lưu
            </Button>
          </Group>
        </Group>
      </Stack>
    </Modal>
  )
}

function EditMcpModal({
  t,
  item,
  onClose,
  onSaved,
  onRemove,
}: {
  t: T
  item: ConnectMcpItem
  onClose: () => void
  onSaved: (item: ConnectMcpItem, rescanned: boolean) => void
  onRemove: () => void
}) {
  const isPackage = item.kind === 'package'
  const isRemote = item.kind === 'remote'
  const [name, setName] = useState(item.name)
  const [command, setCommand] = useState(item.command ?? '')
  const [args, setArgs] = useState((item.args ?? []).join('\n'))
  const [envText, setEnvText] = useState(formatEnvVars(itemEnv(item)))
  const [packageName, setPackageName] = useState(item.package_name ?? '')
  const [version, setVersion] = useState(item.version ?? '')
  const [url, setUrl] = useState(item.url ?? '')
  const [auth, setAuth] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error('Cần tên cho MCP.'))
    setBusy(true)
    try {
      const changed =
        name.trim() !== item.name ||
        (isRemote ? url.trim() !== (item.url ?? '') : false) ||
        (!isRemote && !isPackage ? command.trim() !== (item.command ?? '') : false) ||
        (isPackage ? version.trim() !== (item.version ?? '') || packageName.trim() !== (item.package_name ?? '') : false)
      const body = isRemote
        ? { name: name.trim(), kind: 'remote' as const, url: url.trim(), auth_header: auth.trim() ? auth.trim() : undefined }
        : isPackage
          ? { name: name.trim(), kind: 'package' as const, package_name: packageName.trim(), version: version.trim() }
          : {
              name: name.trim(),
              kind: 'source' as const,
              command: command.trim(),
              args: args.trim() ? args.split('\n').map((a) => a.trim()).filter(Boolean) : undefined,
              env: parseEnvVars(envText),
            }
      const { item: saved, recreated } = await updateConnectMcp(item.id, body)
      // Đổi phiên bản/địa chỉ/lệnh chạy thì BE tự vô hiệu lần quét cũ
      // (last_scan=None, enabled=False). Mục tạo lại (fallback) đã quét xong
      // trong lúc lưu nên chỉ cần tải lại; mục sửa tại chỗ mà mất lần quét
      // thì quét lại ngay.
      if (recreated) {
        notifyOk('Đã lưu - mục cũ đã thay bằng mục mới và quét lại.')
        onSaved(saved, false)
      } else if (changed && !saved.last_scan) {
        onSaved(saved, true)
      } else {
        onSaved(saved, false)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={`Sửa MCP: ${item.name}`} size="lg">
      <Stack>
        <TextInput label={t('connect.add-mcp.name')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        {isPackage ? (
          <>
            <TextInput label={t('connect.add-mcp.package')} value={packageName} onChange={(e) => setPackageName(e.currentTarget.value)} required />
            <TextInput label={t('connect.add-mcp.version')} value={version} onChange={(e) => setVersion(e.currentTarget.value)} required />
          </>
        ) : isRemote ? (
          <>
            <TextInput label={t('connect.add-mcp.url')} value={url} onChange={(e) => setUrl(e.currentTarget.value)} required />
            <PasswordInput label="Header Authorization mới (để trống = giữ nguyên)" placeholder="Bearer …" value={auth} onChange={(e) => setAuth(e.currentTarget.value)} autoComplete="off" />
          </>
        ) : (
          <>
            <TextInput label={t('connect.add-mcp.command')} value={command} onChange={(e) => setCommand(e.currentTarget.value)} required />
            <Textarea label={t('connect.add-mcp.args')} value={args} onChange={(e) => setArgs(e.currentTarget.value)} autosize minRows={2} />
            <Textarea label="Biến môi trường (mỗi dòng KEY=VALUE)" value={envText} onChange={(e) => setEnvText(e.currentTarget.value)} autosize minRows={2} />
          </>
        )}
        <Text size="xs" c="dimmed">
          Đổi phiên bản, địa chỉ hoặc lệnh chạy thì mục bị tắt, nhãn quét về “Chưa quét” và tự quét lại.
        </Text>
        <Group justify="space-between">
          <ConfirmButton
            size="xs"
            variant="subtle"
            color="red"
            label={t('connect.remove')}
            title={t('connect.remove.title')}
            message={t('connect.remove.message')}
            confirmLabel={t('connect.remove.confirm')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button loading={busy} onClick={submit}>
              Lưu
            </Button>
          </Group>
        </Group>
      </Stack>
    </Modal>
  )
}

function EditSkillModal({
  t,
  item,
  onClose,
  onSaved,
  onRemove,
}: {
  t: T
  item: ConnectSkillItem
  onClose: () => void
  onSaved: (item: ConnectSkillItem, rescanned: boolean) => void
  onRemove: () => void
}) {
  const [name, setName] = useState(item.name)
  const [path, setPath] = useState(item.path ?? '')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error('Cần tên cho skill.'))
    if (!path.trim()) return notifyError(new Error('Cần đường dẫn thư mục skill.'))
    setBusy(true)
    try {
      const changed = name.trim() !== item.name || path.trim() !== (item.path ?? '')
      const { item: saved, recreated } = await updateConnectSkill(item.id, { name: name.trim(), path: path.trim() })
      if (recreated) {
        notifyOk('Đã lưu - mục cũ đã thay bằng mục mới và quét lại.')
        onSaved(saved, false)
      } else if (changed && !saved.last_scan) {
        onSaved(saved, true)
      } else {
        onSaved(saved, false)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={`Sửa skill: ${item.name}`} size="lg">
      <Stack>
        <TextInput label={t('connect.add-skill.name')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <TextInput label={t('connect.add-skill.path')} value={path} onChange={(e) => setPath(e.currentTarget.value)} required />
        <Text size="xs" c="dimmed">
          Đổi đường dẫn thì mục bị tắt, nhãn quét về “Chưa quét” và tự quét lại.
        </Text>
        <Group justify="space-between">
          <ConfirmButton
            size="xs"
            variant="subtle"
            color="red"
            label={t('connect.remove')}
            title={t('connect.remove.title')}
            message={t('connect.remove.message')}
            confirmLabel={t('connect.remove.confirm')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button loading={busy} onClick={submit}>
              Lưu
            </Button>
          </Group>
        </Group>
      </Stack>
    </Modal>
  )
}
