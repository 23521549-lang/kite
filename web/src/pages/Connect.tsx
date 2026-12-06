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
  Modal,
  PasswordInput,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Table,
  Text,
  Textarea,
  TextInput,
  Title,
} from '@mantine/core'
import { IconCheck, IconPlus, IconUpload } from '@tabler/icons-react'
import { useEffect, useRef, useState } from 'react'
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
  formatEnvKeys,
  getConnectInventory,
  getConnectMcpScan,
  getConnectPlatformsView,
  getConnectSkillScan,
  isExactPackageVersion,
  isMissingEndpointError,
  isValidPackageName,
  packageArgsFromServerCommand,
  parseEnvVars,
  parsePackageCommand,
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
import {
  canEnableConnect,
  effectiveOn,
  enableSwitchDisabled,
  filterBySearch,
  mcpHaystack,
  platformHaystack,
  scanLabelState,
  shouldAutoRescan,
  showRescanHint,
  skillHaystack,
  tabCounts,
} from './connectLogic'
import { ApiError } from '../api'
import { ConfirmButton, Empty, Page } from '../components/common'
import { useLanguage, useT, type DictKey, type TFunction } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { connectDraftKey } from '../formDraft'
import { useFormDraft } from '../useFormDraft'
import { attempt, fmtTime, notifyError, notifyOk, toDate, useLoad } from '../util'
import './Connect.css'

type T = TFunction
type TabKey = 'mcp' | 'skill' | 'platform'
type Item = ConnectMcpItem | ConnectSkillItem

const VERDICT_KEYS: Record<ScanReport['verdict'], DictKey> = {
  pass: 'connect.verdict.pass',
  fail: 'connect.verdict.fail',
  wait: 'connect.verdict.wait',
}

const SCAN_STEP_KEYS: Record<string, DictKey> = {
  read: 'connect.scan.step.read',
  vuln: 'connect.scan.step.vuln',
  lock: 'connect.scan.step.lock',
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

// Cổng Bật phía client + máy trạng thái nhãn quét + tìm kiếm/đếm +
// quyết định quét-lại-tự-động nằm ở connectLogic.ts (logic thuần, có
// test đơn vị node) — xem canEnableConnect/enableSwitchDisabled/
// scanLabelState/filterBySearch/tabCounts/shouldAutoRescan.

/** F1: tên các biến môi trường đã lưu — chỉ tên key, không bao giờ có giá
 * trị (BE chỉ trả `env_keys`; giá trị là secret niêm phong). Fallback đọc
 * key từ `config.env` cũ cho BE chưa cập nhật: cũng chỉ lấy tên key, không
 * bao giờ đọc giá trị, nên modal Sửa không thể hiện lại giá trị dù BE cũ
 * có trả về. */
function itemEnvKeys(item: ConnectMcpItem): string[] {
  const keys = (item as unknown as { env_keys?: unknown }).env_keys
  if (Array.isArray(keys)) return keys.map((k) => String(k))
  const config = (item as unknown as { config?: { env?: Record<string, string> } }).config
  return config?.env ? Object.keys(config.env) : []
}

/** F2: lỗi 400 validate đường dẫn mã nguồn từ BE (`web/connect.py` khi thêm,
 * `connect_api.py` khi sửa — cùng thông điệp "đường dẫn mã nguồn MCP không
 * phải thư mục: ..."). Form hiện lỗi này ngay dưới trường path để chủ sửa
 * tại chỗ, thay vì toast trôi mất; lỗi khác vẫn qua notifyError. Chuỗi so
 * khớp dưới đây là bộ nhận diện thông điệp BE, không phải chữ UI. */
function isSourcePathError(e: unknown): e is ApiError {
  return e instanceof ApiError && e.status === 400 && e.message.includes('đường dẫn mã nguồn')
}

/** Package: lỗi 400 validate spec gói từ BE (`validate_package_spec` —
 * tên gói, version ghim tuyệt đối, registry chính thức, ecosystem). Form
 * hiện lỗi ngay dưới trường gói/phiên bản thay vì toast trôi mất; lỗi
 * khác vẫn qua notifyError. Chuỗi so khớp là bộ nhận diện thông điệp BE,
 * không phải chữ UI. */
function isPackageSpecError(e: unknown): e is ApiError {
  return (
    e instanceof ApiError &&
    e.status === 400 &&
    (e.message.includes('tên package') ||
      e.message.includes('version phải ghim') ||
      e.message.includes('ecosystem không hỗ trợ') ||
      e.message.includes('registry chính thức'))
  )
}

/** Hệ sinh thái của mục package (BE giữ trong `config.ecosystem`, không
 * flatten ra ngoài): chỉ 'pypi' mới là PyPI, còn lại coi là npm. */
function itemEcosystem(item: ConnectMcpItem): 'npm' | 'pypi' {
  return item.config?.ecosystem === 'pypi' ? 'pypi' : 'npm'
}

/** Tham số server của mục package, tách từ `config.server_command` đã lưu. */
function itemPackageArgs(item: ConnectMcpItem): string[] {
  return packageArgsFromServerCommand(
    itemEcosystem(item),
    item.package_name ?? '',
    item.version ?? '',
    item.config?.server_command,
  )
}

/** Token của lệnh chạy ở form: ô lệnh (có thể chứa cả dòng lệnh) gộp với
 * các dòng tham số — đầu vào cho nhận diện npx/uvx. */
function commandTokens(command: string, argsText: string): string[] {
  return [
    ...command.split(/\s+/).filter(Boolean),
    ...argsText.split('\n').map((a) => a.trim()).filter(Boolean),
  ]
}

type ScanProgress = { name: string; step: number; done: boolean; report: ScanReport | null }

export default function Connect() {
  const t = useT()
  // Một lượt nạp cho cả hai phần (mục MCP/skill + danh sách platform):
  // inventory và danh sách platform gọi song song ngay từ đầu; lần gọi
  // inventory thứ hai bên trong getConnectPlatformsView được khử trùng ở
  // api.ts nên một lượt mở trang chỉ còn đúng một request inventory
  // (trước đây: 2 lần inventory + chuỗi 5 hop nối tiếp — Việc 8, perf-fe).
  const load = useLoad(async () => {
    const [inventory, platforms] = await Promise.all([getConnectInventory(), getConnectPlatformsView()])
    return { inventory, platforms }
  }, [])
  const [tab, setTab] = useState<TabKey>('mcp')
  const [search, setSearch] = useState<Record<TabKey, string>>({ mcp: '', skill: '', platform: '' })
  const [addingMcp, setAddingMcp] = useState(false)
  const [addingSkill, setAddingSkill] = useState(false)
  const [addingPlatform, setAddingPlatform] = useState(false)
  const [editingMcp, setEditingMcp] = useState<ConnectMcpItem | null>(null)
  const [editingSkill, setEditingSkill] = useState<ConnectSkillItem | null>(null)
  const [editingPlatform, setEditingPlatform] = useState<ConnectPlatformView | null>(null)
  const [report, setReport] = useState<{ name: string; report: ScanReport | null } | null>(null)
  const [reportLoading, setReportLoading] = useState(false)
  // Token chống mở lại modal sau khi chủ đã đóng trong lúc fetch báo cáo.
  const reportReqRef = useRef(0)
  const [scanProgress, setScanProgress] = useState<ScanProgress | null>(null)
  const [busy, setBusy] = useState<Record<string, boolean>>({})
  const [scanning, setScanning] = useState<Record<string, boolean>>({})
  const [platformTests, setPlatformTests] = useState<Record<string, PlatformCheck>>({})
  // Một mục chỉ có đúng một lần quét chạy tại một thời điểm: lời gọi chen
  // vào (bấm đôi, quét tự động sau sửa trùng tay bấm) bị bỏ qua thay vì
  // mở POST /scan thứ hai. Hook phải nằm TRƯỚC early-return skeleton bên
  // dưới: để sau return thì lượt render đầu (chưa có dữ liệu) bỏ qua hook,
  // lượt render khi dữ liệu về thêm hook -> React #310 sập trang.
  const scanInFlightRef = useRef<Set<string>>(new Set())

  if (!load.data) return <ConnectPageSkeleton t={t} error={load.error} onRetry={load.reload} />
  const { mcp, skills } = load.data.inventory
  const platforms = load.data.platforms
  const reload = () => {
    load.reload()
  }
  // Thao tác MCP/skill (quét, bật/tắt, xóa, lưu sửa) chỉ đổi inventory:
  // nạp lại riêng inventory (1 GET) thay vì cả lượt reload đầy đủ 6 GET
  // (inventory + danh sách platform custom + 4 chi tiết catalogue) mà
  // dữ liệu platform trong đó không đổi theo thao tác MCP/skill. Thao tác
  // platform vẫn reload đầy đủ. Lỗi nạp lại: giữ dữ liệu cũ như
  // useLoad.reload.
  const reloadInventory = async () => {
    try {
      const inventory = await getConnectInventory()
      load.setData((prev) => (prev ? { ...prev, inventory } : prev))
    } catch {
      // Giữ dữ liệu cũ; lượt reload sau sẽ lấy số mới.
    }
  }
  const setBusyKey = (key: string, value: boolean) => setBusy((s) => ({ ...s, [key]: value }))
  const isBusy = (key: string) => !!busy[key]

  const setSearchKey = (key: TabKey, value: string) => setSearch((s) => ({ ...s, [key]: value }))

  // Quét với hộp tiến độ 3 bước: BE chỉ có một lần gọi POST /scan, 3 bước là
  // tiến độ hiển thị trong lúc chờ BE trả báo cáo, không phải 3 lần quét.
  const runScan = async (kind: 'mcp' | 'skill', item: Item) => {
    if (scanInFlightRef.current.has(item.id)) return
    scanInFlightRef.current.add(item.id)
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
      reloadInventory()
    } catch (e) {
      notifyError(e)
      setScanProgress(null)
    } finally {
      window.clearInterval(timer)
      scanInFlightRef.current.delete(item.id)
      setBusyKey(key, false)
      setScanning((s) => ({ ...s, [item.id]: false }))
    }
  }

  const openReport = async (kind: 'mcp' | 'skill', item: Item) => {
    if (item.last_scan) return setReport({ name: item.name, report: item.last_scan })
    // Chưa có báo cáo trong inventory: mở modal ngay với skeleton bảng quét
    // thay vì chờ fetch trong im lặng (khóa busy view- cũ không hiện ở đâu).
    const req = ++reportReqRef.current
    setReport({ name: item.name, report: null })
    setReportLoading(true)
    try {
      const rep = kind === 'mcp' ? await getConnectMcpScan(item.id) : await getConnectSkillScan(item.id)
      if (reportReqRef.current === req) setReport({ name: item.name, report: rep })
    } catch (e) {
      if (reportReqRef.current === req) {
        setReport(null)
        notifyError(e)
      }
    } finally {
      if (reportReqRef.current === req) setReportLoading(false)
    }
  }

  const closeReport = () => {
    reportReqRef.current += 1
    setReportLoading(false)
    setReport(null)
  }

  const toggleEnable = async (kind: 'mcp' | 'skill', item: Item) => {
    const key = `enable-${item.id}`
    setBusyKey(key, true)
    try {
      // Quyết định bật/tắt theo trạng thái hiệu lực BE dẫn xuất, không
      // theo cờ thô: cờ còn bật mà mã đã đổi (Chờ quét) thì bấm là thử
      // bật lại — BE từ chối kèm lý do quét lại.
      if (effectiveOn(item)) {
        const res = await attempt<ConnectMcpItem | ConnectSkillItem>(
          () => (kind === 'mcp' ? disableConnectMcp(item.id) : disableConnectSkill(item.id)),
          t('connect.disabled.ok'),
        )
        if (res) reloadInventory()
      } else {
        const res = await attempt<ConnectMcpItem | ConnectSkillItem>(
          () => (kind === 'mcp' ? enableConnectMcp(item.id) : enableConnectSkill(item.id)),
          t('connect.enabled.ok'),
        )
        if (res) reloadInventory()
      }
    } finally {
      setBusyKey(key, false)
    }
  }

  const removeMcp = async (item: ConnectMcpItem) => {
    const res = await attempt(() => deleteConnectMcp(item.id), t('connect.removed.ok'))
    if (res) {
      setEditingMcp(null)
      reloadInventory()
    }
  }

  const removeSkill = async (item: ConnectSkillItem) => {
    const res = await attempt(() => deleteConnectSkill(item.id), t('connect.removed.ok'))
    if (res) {
      setEditingSkill(null)
      reloadInventory()
    }
  }

  // Upload skill: BE quét ngay rồi trả {tool, scan} nên không quét lại nữa,
  // chỉ hiện hộp kiểm tra ở trạng thái đã xong với báo cáo đó.
  const showCompletedScan = (name: string, scan: ScanReport) => {
    setScanProgress({ name, step: SCAN_STEPS.length, done: true, report: scan })
    reloadInventory()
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
        notifyError(new Error(t('connect.platform-test.unavailable')))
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

  // Tìm kiếm từng tab độc lập, gấp dấu tiếng Việt (connectLogic):
  // "cong cu" khớp "Công cụ", MCP package tìm được theo tên gói.
  // Đếm "X mục · Y đang bật" trên cùng tập đang hiển thị sau lọc.
  const mcpFiltered = filterBySearch(mcp, search.mcp, mcpHaystack)
  const skillFiltered = filterBySearch(skills, search.skill, skillHaystack)
  const platformFiltered = filterBySearch(platforms, search.platform, platformHaystack)
  const mcpOn = tabCounts(mcpFiltered).on
  const skillOn = tabCounts(skillFiltered).on
  const platformOn = tabCounts(platformFiltered).on

  return (
    <div className="connect-page">
      <Page title={t('connect.title')}>
        <div className="cn-tabs" role="tablist" aria-label={t('connect.title')}>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'mcp'}
            className={`cn-tab${tab === 'mcp' ? ' on' : ''}`}
            onClick={() => setTab('mcp')}
          >
            MCP <span className="cn-tab-count">{mcp.length}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'skill'}
            className={`cn-tab${tab === 'skill' ? ' on' : ''}`}
            onClick={() => setTab('skill')}
          >
            Skill <span className="cn-tab-count">{skills.length}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'platform'}
            className={`cn-tab${tab === 'platform' ? ' on' : ''}`}
            onClick={() => setTab('platform')}
          >
            {t('connect.tab.tools')} <span className="cn-tab-count">{platforms.length}</span>
          </button>
        </div>

        {tab === 'mcp' ? (
          <div className="cn-panel" role="tabpanel">
            <TabToolbar
              t={t}
              search={search.mcp}
              onSearch={(v) => setSearchKey('mcp', v)}
              searchPlaceholder={t('connect.search.mcp')}
              total={mcpFiltered.length}
              on={mcpOn}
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
                    scanning={!!scanning[item.id]}
                    isBusy={isBusy}
                    onScan={() => runScan('mcp', item)}
                    onView={() => openReport('mcp', item)}
                    onToggle={() => toggleEnable('mcp', item)}
                    onEdit={() => setEditingMcp(item)}
                  />
                ))}
              </SimpleGrid>
            ) : (
              <Empty>{t('connect.inventory.empty-mcp')}</Empty>
            )}
          </div>
        ) : null}

        {tab === 'skill' ? (
          <div className="cn-panel" role="tabpanel">
            <TabToolbar
              t={t}
              search={search.skill}
              onSearch={(v) => setSearchKey('skill', v)}
              searchPlaceholder={t('connect.search.skill')}
              total={skillFiltered.length}
              on={skillOn}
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
          </div>
        ) : null}

        {tab === 'platform' ? (
          <div className="cn-panel" role="tabpanel">
            <TabToolbar
              t={t}
              search={search.platform}
              onSearch={(v) => setSearchKey('platform', v)}
              searchPlaceholder={t('connect.search.platform')}
              total={platformFiltered.length}
              on={platformOn}
              addLabel={t('connect.add-tool')}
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
          </div>
        ) : null}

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
                notifyOk(t('connect.saved-rescan'))
                runScan('mcp', item)
              } else {
                reloadInventory()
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
                notifyOk(t('connect.saved-rescan'))
                runScan('skill', item)
              } else {
                reloadInventory()
              }
            }}
            onRemove={() => removeSkill(editingSkill)}
          />
        ) : null}
        {scanProgress ? (
          <ScanProgressModal
            t={t}
            progress={scanProgress}
            onClose={() => setScanProgress(null)}
            onViewReport={() => {
              if (scanProgress.report) setReport({ name: scanProgress.name, report: scanProgress.report })
              setScanProgress(null)
            }}
          />
        ) : null}
        {report ? (
          <ScanReportModal t={t} name={report.name} report={report.report} loading={reportLoading} onClose={closeReport} />
        ) : null}
      </Page>
    </div>
  )
}

// Skeleton cấp trang (V4-1, vòng 3): thanh tab + toolbar + lưới thẻ đúng
// hình dạng trang thật, thay vòng quay + chữ "Đang tải" trơ. Thanh
// trang trí aria-hidden; container mang role="status". Lỗi nạp giữ Alert
// như Loading cũ. Chỉ hiện ở lượt nạp đầu — reload giữ dữ liệu cũ (useLoad).
function ConnectPageSkeleton({ t, error, onRetry }: { t: T; error: string | null; onRetry: () => void }) {
  if (error)
    return (
      <div className="connect-page">
        <Page title={t('connect.title')}>
          <Alert color="red" title={t('common.load-error')}>
            {error}
            <div style={{ marginTop: 8 }}>
              <Button size="xs" variant="default" onClick={onRetry}>
                {t('common.retry')}
              </Button>
            </div>
          </Alert>
        </Page>
      </div>
    )
  return (
    <div className="connect-page">
      <Page title={t('connect.title')}>
        <div role="status" aria-label={t('common.loading')}>
          <div className="cn-tabs" aria-hidden="true">
            <span className="cn-skel cn-skel-tab" />
            <span className="cn-skel cn-skel-tab" />
            <span className="cn-skel cn-skel-tab" />
          </div>
          <div className="cn-panel" aria-hidden="true">
            <Group gap="sm" wrap="wrap" className="connect-toolbar">
              <span className="cn-skel cn-skel-search" />
              <span className="cn-skel cn-skel-count" />
              <span className="cn-skel cn-skel-add" />
            </Group>
            <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} mt="sm">
              {['58%', '44%', '66%', '50%', '62%', '40%'].map((w, i) => (
                <ConnectCardSkeleton key={i} titleWidth={w} />
              ))}
            </SimpleGrid>
          </div>
        </div>
      </Page>
    </div>
  )
}

// Thẻ skeleton khớp McpCard: chấm + tiêu đề + chip loại, dòng lệnh, chip
// nhỏ, hàng trạng thái + badge quét, hàng nút + toggle.
function ConnectCardSkeleton({ titleWidth }: { titleWidth: string }) {
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start" className="connect-card-head">
          <Group gap="xs" className="connect-card-title" style={{ flex: 1 }}>
            <span className="cn-skel cn-skel-dot" />
            <span className="cn-skel cn-skel-title" style={{ width: titleWidth }} />
          </Group>
          <span className="cn-skel cn-skel-kind" />
        </Group>
        <span className="cn-skel cn-skel-line" style={{ width: '88%' }} />
        <span className="cn-skel cn-skel-line" style={{ width: '57%' }} />
        <Group gap="xs" className="cn-chips">
          <span className="cn-skel cn-skel-chip" />
          <span className="cn-skel cn-skel-chip" />
        </Group>
        <div className="cn-status-row">
          <span className="cn-skel cn-skel-status" />
          <span className="cn-skel cn-skel-badge" />
        </div>
      </Stack>
      <Group justify="space-between" className="connect-card-foot">
        <Group gap="xs">
          <span className="cn-skel cn-skel-btn" />
          <span className="cn-skel cn-skel-btn" />
        </Group>
        <span className="cn-skel cn-skel-switch" />
      </Group>
    </Card>
  )
}

function TabToolbar({
  t,
  search,
  onSearch,
  searchPlaceholder,
  total,
  on,
  addLabel,
  onAdd,
}: {
  t: T
  search: string
  onSearch: (v: string) => void
  searchPlaceholder: string
  total: number
  on: number
  addLabel: string
  onAdd: () => void
}) {
  return (
    <Group gap="sm" wrap="wrap" className="connect-toolbar">
      <TextInput
        className="connect-search"
        placeholder={searchPlaceholder}
        value={search}
        onChange={(e) => onSearch(e.currentTarget.value)}
      />
      <Text size="sm" c="dimmed" className="connect-count">
        <b>{total}</b> {t('connect.count.items')} · <b>{on}</b> {t('connect.status.enabled')}
      </Text>
      <Button className="cn-add-btn" onClick={onAdd} leftSection={<IconPlus size={14} />}>
        {addLabel}
      </Button>
    </Group>
  )
}

// Dòng trạng thái trên thẻ theo demo: MCP bật là "Đã kết nối", skill/công cụ
// bật là "Đang bật", tắt là "Đã tắt"; chờ quét/duyệt giữ chữ riêng.
function StatusLine({ t, status, kind }: { t: T; status: ConnectStatus; kind: 'mcp' | 'skill' | 'platform' }) {
  const label =
    status === 'enabled'
      ? kind === 'mcp'
        ? t('connect.status.connected')
        : t('connect.status.on')
      : status === 'disabled'
        ? t('connect.status.off')
        : status === 'pending_scan'
          ? t('connect.status.pending-scan-label')
          : t('connect.status.pending-approval-label')
  const tone = status === 'enabled' ? 'on' : status === 'disabled' ? 'off' : 'wait'
  return (
    <span className={`cn-status cn-status-${tone}`}>
      <span className="cn-dot" aria-hidden="true" />
      {label}
    </span>
  )
}

// Nhãn quét bảo mật trên thẻ (demo §6): pill viền — xanh "An toàn · quét
// dd/mm/yyyy · vX.Y", vàng "Cảnh báo · quét …", xám "Chưa quét". Bấm vào
// pill thì mở báo cáo quét đầy đủ (modal đã có sẵn).
function scanDate(scan: ScanReport, language: 'vi' | 'en'): string {
  const d = toDate(scan.scanned_at)
  return d ? d.toLocaleDateString(language === 'en' ? 'en-US' : 'vi-VN') : '—'
}

function ScanLabel({ t, item, scanning, onView }: { t: T; item: Item; scanning: boolean; onView: () => void }) {
  const { language } = useLanguage()
  const scan = item.last_scan
  const state = scanLabelState(item, scanning)
  if (state === 'scanning')
    return <span className="cn-scan-badge scanning">{t('connect.scan.running')}</span>
  if (state === 'unscanned' || !scan) return <span className="cn-scan-badge">{t('connect.scan.unscanned')}</span>
  if (state === 'safe')
    return (
      <button type="button" className="cn-scan-badge pass" onClick={onView}>
        {t('connect.scan.safe', { date: scanDate(scan, language), version: scan.scanner_version })}
      </button>
    )
  if (state === 'warning')
    return (
      <button type="button" className="cn-scan-badge fail" onClick={onView}>
        {t('connect.scan.warning', { date: scanDate(scan, language), version: scan.scanner_version })}
      </button>
    )
  return (
    <button type="button" className="cn-scan-badge wait" onClick={onView}>
      {t('connect.status.pending-approval-label')}
    </button>
  )
}

function CardFoot({
  t,
  item,
  isBusy,
  onScan,
  onToggle,
  onEdit,
}: {
  t: T
  item: Item
  isBusy: (key: string) => boolean
  onScan: () => void
  onToggle: () => void
  onEdit: () => void
}) {
  const gate = canEnableConnect(item)
  const on = effectiveOn(item)
  // Công tắc khóa cả trong lúc mục đang quét: kết quả quét sắp tới mới
  // quyết định bật được hay không (connectLogic.enableSwitchDisabled).
  const enableDisabled = enableSwitchDisabled({
    enabled: on,
    gateOk: gate.ok,
    enableBusy: isBusy(`enable-${item.id}`),
    scanBusy: isBusy(`scan-${item.id}`),
  })
  return (
    <Group justify="space-between" className="connect-card-foot">
      <Group gap="xs">
        <Button size="xs" variant="default" className="cn-foot-btn" disabled={isBusy(`scan-${item.id}`)} aria-busy={isBusy(`scan-${item.id}`)} onClick={onScan}>
          {isBusy(`scan-${item.id}`) ? t('connect.scan.running') : t('connect.rescan')}
        </Button>
        <Button size="xs" variant="default" className="cn-foot-btn" onClick={onEdit}>
          {t('connect.edit')}
        </Button>
      </Group>
      <Switch
        size="sm"
        className="cn-toggle"
        withThumbIndicator={false}
        checked={on}
        disabled={enableDisabled}
        onChange={onToggle}
        aria-label={on ? t('connect.disable') : t('connect.enable')}
        title={!on && gate.reason ? t(gate.reason) : undefined}
      />
    </Group>
  )
}

function McpCard({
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
  item: ConnectMcpItem
  scanning: boolean
  isBusy: (key: string) => boolean
  onScan: () => void
  onView: () => void
  onToggle: () => void
  onEdit: () => void
}) {
  const builtin = item.kind === 'builtin'
  // Demo chỉ hiện MỘT dòng lệnh/URL (mono, #a5a5f5): lệnh + tham số với MCP
  // local, URL với MCP remote, package@version với MCP dạng package.
  const cmdLine = item.command
    ? [item.command, ...(item.args ?? [])].join(' ')
    : (item.url ?? (item.package_name ? `${item.package_name}@${item.version ?? '?'}` : ''))
  const gate = canEnableConnect(item)
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start" className="connect-card-head">
          <Group gap="xs" className="connect-card-title">
            <span className={`cn-dot${effectiveOn(item) ? ' on' : ''}`} aria-hidden="true" />
            <Text fw={600}>{item.name}</Text>
          </Group>
          <span className="cn-kind-chip">
            {item.kind === 'remote' ? 'REMOTE' : item.kind === 'package' ? 'PACKAGE' : 'LOCAL'}
          </span>
        </Group>
        {cmdLine ? (
          <Text size="sm" className="cn-cmd" lineClamp={2}>
            {cmdLine}
          </Text>
        ) : null}
        <Group gap="xs" className="cn-chips">
          <span className="cn-mini-chip">{`${item.tools?.length ?? 0} tool`}</span>
          {item.version ? <span className="cn-mini-chip">v{item.version}</span> : null}
        </Group>
        {item.lock_mismatch ? (
          <Text size="xs" className="cn-warn">
            {t('connect.lock.mismatch')}
          </Text>
        ) : null}
        {!effectiveOn(item) && ((!gate.ok && gate.reason) || showRescanHint(item)) ? (
          <Text size="xs" className="cn-warn">
            {t(gate.reason ?? 'connect.enable.blocked-changed')}
          </Text>
        ) : null}
        <div className="cn-status-row">
          <StatusLine t={t} status={item.status} kind="mcp" />
          <ScanLabel t={t} item={item} scanning={scanning} onView={onView} />
        </div>
      </Stack>
      {builtin ? null : (
        <CardFoot t={t} item={item} isBusy={isBusy} onScan={onScan} onToggle={onToggle} onEdit={onEdit} />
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
  const gate = canEnableConnect(item)
  return (
    <Card withBorder className="connect-card">
      <Stack gap="xs" className="connect-card-body">
        <Group justify="space-between" align="flex-start" className="connect-card-head">
          <Group gap="xs" className="connect-card-title">
            <span className={`cn-dot${effectiveOn(item) ? ' on' : ''}`} aria-hidden="true" />
            <Text fw={600}>{item.name}</Text>
          </Group>
          {item.lock?.version ? <span className="cn-kind-chip">V{item.lock.version}</span> : null}
        </Group>
        {item.path ? (
          <Text size="sm" className="cn-desc" lineClamp={2}>
            {item.path}
          </Text>
        ) : null}
        {item.lock_mismatch ? (
          <Text size="xs" className="cn-warn">
            {t('connect.lock.mismatch')}
          </Text>
        ) : null}
        {!effectiveOn(item) && ((!gate.ok && gate.reason) || showRescanHint(item)) ? (
          <Text size="xs" className="cn-warn">
            {t(gate.reason ?? 'connect.enable.blocked-changed')}
          </Text>
        ) : null}
        <div className="cn-status-row">
          <StatusLine t={t} status={item.status} kind="skill" />
          <ScanLabel t={t} item={item} scanning={scanning} onView={onView} />
        </div>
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
        <Group justify="space-between" align="flex-start" className="connect-card-head">
          <Group gap="xs" className="connect-card-title">
            <span className={`cn-dot${item.enabled ? ' on' : ''}`} aria-hidden="true" />
            <Text fw={600}>{item.name}</Text>
          </Group>
          <span className="cn-kind-chip">{(item.kind ?? t('connect.kind.platform')).toUpperCase()}</span>
        </Group>
        {item.detail ? (
          <Text size="sm" className="cn-desc" lineClamp={2}>
            {translateBeError(item.detail)}
          </Text>
        ) : item.apiUrl ? (
          <Text size="sm" className="cn-cmd" lineClamp={1}>
            {item.apiUrl}
          </Text>
        ) : null}
        <div className="cn-status-row">
          <StatusLine t={t} status={item.enabled ? 'enabled' : 'disabled'} kind="platform" />
          {check ? (
            <span className={check.ok ? 'cn-check-ok' : 'cn-check-bad'}>
              {check.ok
                ? `${t('connect.check.reachable')}${check.status != null ? ` · HTTP ${check.status}` : ''}${check.ms != null ? ` · ${check.ms} ms` : ''}`
                : t('connect.check.unreachable')}
            </span>
          ) : (
            <span className="cn-check-none">{t('connect.check.none')}</span>
          )}
        </div>
      </Stack>
      <Group justify="space-between" className="connect-card-foot">
        <Group gap="xs">
          <Button size="xs" variant="default" className="cn-foot-btn" disabled={isBusy(`platform-test-${item.id}`)} aria-busy={isBusy(`platform-test-${item.id}`)} onClick={onTest}>
            {isBusy(`platform-test-${item.id}`) ? t('connect.test.running') : t('connect.test-button')}
          </Button>
          {custom ? (
            <Button size="xs" variant="default" className="cn-foot-btn" onClick={onEdit}>
              {t('connect.edit')}
            </Button>
          ) : null}
        </Group>
        <Switch
          size="sm"
          className="cn-toggle"
          withThumbIndicator={false}
          checked={item.enabled}
          disabled={isBusy(`platform-enable-${item.id}`)}
          onChange={onToggle}
          aria-label={item.enabled ? t('connect.disable') : t('connect.enable')}
        />
      </Group>
    </Card>
  )
}

function ScanProgressModal({
  t,
  progress,
  onClose,
  onViewReport,
}: {
  t: T
  progress: ScanProgress
  onClose: () => void
  onViewReport: () => void
}) {
  return (
    <Modal opened onClose={onClose} title={t('connect.scan-progress.title', { name: progress.name })} size="md" closeOnClickOutside={false}>
      <Stack aria-busy={!progress.done}>
        {SCAN_STEPS.map((step, i) => {
          const done = progress.done || i < progress.step
          const active = !progress.done && i === progress.step
          return (
            <Group key={step.id} gap="sm" className="connect-scan-step">
              {done ? (
                <IconCheck size={16} color="teal" />
              ) : active ? (
                <span className="cn-skel cn-skel-step" aria-hidden="true" />
              ) : (
                <Text size="sm" c="dimmed">
                  ·
                </Text>
              )}
              <Text size="sm" c={done || active ? undefined : 'dimmed'}>
                {t(SCAN_STEP_KEYS[step.id])}
              </Text>
            </Group>
          )
        })}
        {progress.done && progress.report ? (
          <Alert color={verdictColor(progress.report.verdict)}>
            {progress.report.verdict === 'pass'
              ? t('connect.scan.done-safe', {
                  time: fmtTime(progress.report.scanned_at),
                  scanner: progress.report.scanner,
                  version: progress.report.scanner_version,
                })
              : progress.report.verdict === 'fail'
                ? t('connect.scan.done-warning', { n: progress.report.findings.length })
                : t('connect.scan.done-wait')}
          </Alert>
        ) : !progress.done ? (
          // Khối kết quả cỡ Alert trong lúc chờ BE trả báo cáo: bố cục không
          // nhảy khi Alert thật hiện, không vòng tròn chờ.
          <span className="cn-skel cn-skel-alert" aria-hidden="true" />
        ) : null}
        <Group justify="flex-end">
          {progress.done && progress.report ? (
            <Button variant="default" onClick={onViewReport}>
              {t('connect.scan.view-report')}
            </Button>
          ) : null}
          <Button onClick={onClose} disabled={!progress.done}>
            {t('connect.close')}
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}

function ScanReportModal({
  t,
  name,
  report,
  loading,
  onClose,
}: {
  t: T
  name: string
  report: ScanReport | null
  loading?: boolean
  onClose: () => void
}) {
  return (
    <Modal opened onClose={onClose} title={`${t('connect.scan.view')}: ${name}`} size="lg">
      {loading ? (
        <ScanReportSkeleton t={t} onClose={onClose} />
      ) : !report ? (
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
              {report.wait_reason ? translateBeError(report.wait_reason) : t('connect.wait.quarantine')}
            </Alert>
          ) : null}
          <Title order={4}>{t('connect.scan.findings')}</Title>
          {report.findings.length ? (
            <Table className="cn-scan-table">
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
                    {/* data-label: nhãn cột cho bố cục xếp chồng ở viewport
                        hẹp (≤524px, Connect.css .cn-scan-table) — desktop
                        không dùng, bảng 3 cột giữ nguyên. */}
                    <Table.Td data-label={t('connect.scan.rule')}>
                      <Code>{f.rule}</Code>
                    </Table.Td>
                    <Table.Td data-label={t('connect.scan.severity')}>
                      <Badge color={f.severity === 'critical' || f.severity === 'high' ? 'red' : f.severity === 'medium' ? 'orange' : 'gray'} variant="light">
                        {f.severity}
                      </Badge>
                    </Table.Td>
                    <Table.Td data-label={t('connect.scan.message')}>{translateBeError(f.message)}</Table.Td>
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

// Skeleton báo cáo quét: badge verdict + meta, tiêu đề Phát hiện, bảng 3
// cột đúng .cn-scan-table (tiêu đề cột là chữ thật vì tĩnh), nút đóng thật
// để chủ đóng được ngay trong lúc chờ fetch.
function ScanReportSkeleton({ t, onClose }: { t: T; onClose: () => void }) {
  return (
    <Stack>
      <Stack role="status" aria-label={t('common.loading')}>
        <Group gap="xs" aria-hidden="true">
          <span className="cn-skel cn-skel-verdict" />
          <span className="cn-skel cn-skel-meta" />
          <span className="cn-skel cn-skel-meta" style={{ width: 150 }} />
        </Group>
        <span className="cn-skel cn-skel-findings-title" aria-hidden="true" />
        <Table className="cn-scan-table" aria-hidden="true">
          <Table.Thead>
            <Table.Tr>
              <Table.Th>{t('connect.scan.rule')}</Table.Th>
              <Table.Th>{t('connect.scan.severity')}</Table.Th>
              <Table.Th>{t('connect.scan.message')}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {['92%', '74%', '84%'].map((w, i) => (
              <Table.Tr key={i}>
                <Table.Td data-label={t('connect.scan.rule')}>
                  <span className="cn-skel cn-skel-rule" />
                </Table.Td>
                <Table.Td data-label={t('connect.scan.severity')}>
                  <span className="cn-skel cn-skel-severity" />
                </Table.Td>
                <Table.Td data-label={t('connect.scan.message')}>
                  <span className="cn-skel cn-skel-message" style={{ width: w }} />
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Stack>
      <Group justify="flex-end">
        <Button onClick={onClose}>{t('connect.cancel')}</Button>
      </Group>
    </Stack>
  )
}

function AddMcpModal({ t, onClose, onAdded }: { t: T; onClose: () => void; onAdded: (item: ConnectMcpItem) => void }) {
  // Bản nháp form (fix-draft-language): đóng modal/đổi ngôn ngữ rồi mở
  // lại là còn nguyên; thêm thành công mới xóa nháp.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('mcp', 'new'), {
    name: '',
    kind: 'local' as 'local' | 'package' | 'remote',
    command: '',
    sourcePath: '',
    args: '',
    ecosystem: 'npm' as 'npm' | 'pypi',
    packageName: '',
    packageArgs: '',
    suggestionDismissedFor: null as string | null,
    envText: '',
    url: '',
    auth: '',
    version: '',
    draftId: null as string | null,
  })
  const [name, setName] = useState(d.name)
  const [kind, setKind] = useState<'local' | 'package' | 'remote'>(d.kind)
  const [command, setCommand] = useState(d.command)
  const [sourcePath, setSourcePath] = useState(d.sourcePath)
  const [pathError, setPathError] = useState<string | null>(null)
  const [args, setArgs] = useState(d.args)
  const [ecosystem, setEcosystem] = useState<'npm' | 'pypi'>(d.ecosystem)
  const [packageName, setPackageName] = useState(d.packageName)
  const [packageArgs, setPackageArgs] = useState(d.packageArgs)
  const [packageError, setPackageError] = useState<string | null>(null)
  const [versionError, setVersionError] = useState<string | null>(null)
  const [suggestionDismissedFor, setSuggestionDismissedFor] = useState<string | null>(d.suggestionDismissedFor)
  const [envText, setEnvText] = useState(d.envText)
  const [url, setUrl] = useState(d.url)
  const [auth, setAuth] = useState(d.auth)
  const [version, setVersion] = useState(d.version)
  const [draftId, setDraftId] = useState<string | null>(d.draftId)
  const [testResult, setTestResult] = useState<McpTestResult | null>(null)
  const [busy, setBusy] = useState(false)
  const [testBusy, setTestBusy] = useState(false)
  useEffect(() => {
    saveDraft({ name, kind, command, sourcePath, args, ecosystem, packageName, packageArgs, suggestionDismissedFor, envText, url, auth, version, draftId })
  }, [name, kind, command, sourcePath, args, ecosystem, packageName, packageArgs, suggestionDismissedFor, envText, url, auth, version, draftId, saveDraft])

  // Gợi ý Package: lệnh Local bắt đầu bằng npx/uvx là gói registry, khai
  // Local thì quét luôn fail source-missing. Gợi ý chỉ hiện; bấm nút mới
  // chuyển loại + điền sẵn (không tự đổi khi chưa bấm). Đóng gợi ý thì
  // ẩn cho đúng lệnh hiện tại, sửa lệnh là gợi ý hiện lại.
  const suggestion = kind === 'local' ? parsePackageCommand(commandTokens(command, args)) : null
  const suggestionKey = `${command}\n${args}`
  const showSuggestion = suggestion !== null && suggestionDismissedFor !== suggestionKey

  const applySuggestion = () => {
    if (!suggestion) return
    setEcosystem(suggestion.ecosystem)
    setPackageName(suggestion.packageName)
    if (suggestion.version) setVersion(suggestion.version)
    setPackageArgs(suggestion.args.join('\n'))
    setPackageError(null)
    setVersionError(null)
    setKind('package')
  }

  const switchKind = (next: 'local' | 'package' | 'remote') => {
    // Chuyển tay sang Package khi form gói còn trống mà lệnh Local là
    // npx/uvx: điền sẵn như bấm gợi ý, khỏi gõ lại.
    if (next === 'package' && !packageName.trim()) {
      const parsed = parsePackageCommand(commandTokens(command, args))
      if (parsed) {
        setEcosystem(parsed.ecosystem)
        setPackageName(parsed.packageName)
        if (parsed.version) setVersion(parsed.version)
        setPackageArgs(parsed.args.join('\n'))
      }
    }
    setKind(next)
  }

  const buildBody = () =>
    kind === 'local'
      ? {
          name: name.trim(),
          kind: 'source' as const,
          command: command.trim(),
          // F2: trống = không khai path (undefined → payload không đặt
          // config.path); có chữ thì BE kiểm thư mục thật, sai là 400.
          source_path: sourcePath.trim() || undefined,
          args: args.trim() ? args.split('\n').map((a) => a.trim()).filter(Boolean) : undefined,
          version: version.trim() || undefined,
          env: parseEnvVars(envText),
        }
      : kind === 'package'
        ? {
            name: name.trim(),
            kind: 'package' as const,
            ecosystem,
            package_name: packageName.trim(),
            version: version.trim(),
            args: packageArgs.trim()
              ? packageArgs.split('\n').map((a) => a.trim()).filter(Boolean)
              : undefined,
            env: parseEnvVars(envText),
          }
        : {
            name: name.trim(),
            kind: 'remote' as const,
            url: url.trim(),
            version: version.trim() || undefined,
            auth_header: auth.trim() ? auth.trim() : undefined,
          }

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error(t('connect.mcp.name-required')))
    if (kind === 'local' && !command.trim()) return notifyError(new Error(t('connect.mcp.command-required')))
    if (kind === 'remote' && !url.trim()) return notifyError(new Error(t('connect.mcp.url-required')))
    if (kind === 'remote' && !url.trim().startsWith('https://')) return notifyError(new Error(t('connect.mcp.https-required')))
    if (kind === 'package') {
      // Cùng luật BE (validate_package_spec): tên gói hợp lệ theo hệ sinh
      // thái + phiên bản ghim tuyệt đối. Chặn ngay tại trường, không gửi
      // để nhận 400.
      if (!packageName.trim()) return setPackageError(t('connect.add-mcp.package.required'))
      if (!isValidPackageName(ecosystem, packageName.trim())) return setPackageError(t('connect.add-mcp.package.invalid'))
      if (!isExactPackageVersion(version.trim())) return setVersionError(t('connect.add-mcp.version.required'))
    }
    setBusy(true)
    setPathError(null)
    setPackageError(null)
    setVersionError(null)
    try {
      // Đã thử kết nối Remote trước đó thì mục nháp đã tạo rồi: quét luôn
      // mục đó. Đã chuyển sang Local/Package thì nháp Remote không còn
      // đúng cấu hình đang khai — tạo mục mới thay vì quét nhầm nháp.
      const created = draftId && kind === 'remote'
        ? { id: draftId, name: name.trim() } as ConnectMcpItem
        : await createConnectMcpFull(buildBody())
      clearDraft()
      onAdded(created)
    } catch (e) {
      // F2: BE 400 vì path không phải thư mục → hiện ngay dưới trường path,
      // form giữ nguyên để sửa; lỗi spec gói hiện dưới trường gói/phiên
      // bản; lỗi khác vẫn toast như cũ.
      if (isSourcePathError(e)) setPathError(translateBeError(e.message))
      else if (isPackageSpecError(e)) {
        if (e.message.includes('version phải ghim')) setVersionError(translateBeError(e.message))
        else setPackageError(translateBeError(e.message))
      } else notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  const testConnection = async () => {
    if (kind !== 'remote') return
    if (!url.trim()) return notifyError(new Error(t('connect.mcp.url-before-test')))
    if (!url.trim().startsWith('https://')) return notifyError(new Error(t('connect.mcp.https-required')))
    if (!name.trim()) return notifyError(new Error(t('connect.mcp.name-before-test')))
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

  const envField = (
    <>
      <Textarea
        label={t('connect.mcp.env-label')}
        placeholder={t('connect.mcp.env-ph')}
        value={envText}
        onChange={(e) => setEnvText(e.currentTarget.value)}
        autosize
        minRows={2}
      />
      <Text size="xs" c="dimmed">
        {t('connect.mcp.env-note')}
      </Text>
    </>
  )

  return (
    <Modal opened onClose={onClose} title={t('connect.add-mcp.title')} size="lg">
      <Stack>
        <Text size="sm" className="cn-modal-note">
          {t('connect.mcp.add-note')}
        </Text>
        <TextInput label={t('connect.add-mcp.name')} placeholder={t('connect.add-mcp.name.placeholder')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <div>
          <Text size="sm" fw={500} mb={4}>
            {t('connect.add-mcp.kind')}
          </Text>
          <div className="cn-segmented" role="group" aria-label={t('connect.add-mcp.kind')}>
            <button type="button" className={kind === 'local' ? 'on' : ''} onClick={() => switchKind('local')}>
              Local
            </button>
            <button type="button" className={kind === 'package' ? 'on' : ''} onClick={() => switchKind('package')}>
              Package
            </button>
            <button type="button" className={kind === 'remote' ? 'on' : ''} onClick={() => switchKind('remote')}>
              Remote
            </button>
          </div>
        </div>
        {kind === 'local' ? (
          <>
            <TextInput label={t('connect.add-mcp.command')} placeholder={t('connect.add-mcp.command.placeholder')} value={command} onChange={(e) => setCommand(e.currentTarget.value)} required />
            {showSuggestion && suggestion ? (
              <Alert color="blue" withCloseButton onClose={() => setSuggestionDismissedFor(suggestionKey)}>
                <Stack gap="xs">
                  <Text size="sm">
                    {t('connect.add-mcp.package-suggestion', { package: suggestion.packageName, runner: suggestion.runner })}
                    {!suggestion.version ? ` ${t('connect.add-mcp.package-suggestion.no-version')}` : ''}
                  </Text>
                  <Group>
                    <Button size="xs" onClick={applySuggestion}>
                      {t('connect.add-mcp.package-suggestion.action')}
                    </Button>
                  </Group>
                </Stack>
              </Alert>
            ) : null}
            <TextInput
              label={t('connect.add-mcp.source-path')}
              placeholder={t('connect.add-mcp.source-path.placeholder')}
              description={t('connect.add-mcp.source-path.hint')}
              value={sourcePath}
              onChange={(e) => {
                setSourcePath(e.currentTarget.value)
                setPathError(null)
              }}
              error={pathError}
            />
            <Textarea label={t('connect.add-mcp.args')} value={args} onChange={(e) => setArgs(e.currentTarget.value)} autosize minRows={2} />
            {envField}
          </>
        ) : null}
        {kind === 'package' ? (
          <>
            <Select
              label={t('connect.add-mcp.ecosystem')}
              data={[
                { value: 'npm', label: 'npm' },
                { value: 'pypi', label: 'PyPI' },
              ]}
              value={ecosystem}
              onChange={(v) => {
                if (v === 'npm' || v === 'pypi') {
                  setEcosystem(v)
                  setPackageError(null)
                }
              }}
              allowDeselect={false}
            />
            <TextInput
              label={t('connect.add-mcp.package')}
              placeholder={t('connect.add-mcp.package.placeholder')}
              value={packageName}
              onChange={(e) => {
                setPackageName(e.currentTarget.value)
                setPackageError(null)
              }}
              required
              error={packageError}
            />
            <TextInput
              label={t('connect.add-mcp.version')}
              placeholder={t('connect.add-mcp.version.placeholder')}
              description={t('connect.add-mcp.version.hint')}
              value={version}
              onChange={(e) => {
                setVersion(e.currentTarget.value)
                setVersionError(null)
              }}
              required
              error={versionError}
            />
            <Textarea
              label={t('connect.add-mcp.args')}
              description={t('connect.add-mcp.package-args.hint')}
              value={packageArgs}
              onChange={(e) => setPackageArgs(e.currentTarget.value)}
              autosize
              minRows={2}
            />
            {envField}
          </>
        ) : null}
        {kind === 'remote' ? (
          <>
            <TextInput label={t('connect.add-mcp.url')} placeholder={t('connect.add-mcp.url.placeholder')} value={url} onChange={(e) => setUrl(e.currentTarget.value)} required />
            <PasswordInput label={t('connect.add-mcp.auth')} placeholder={t('connect.add-mcp.auth.placeholder')} value={auth} onChange={(e) => setAuth(e.currentTarget.value)} autoComplete="off" />
          </>
        ) : null}
        <Group grow>
          {kind !== 'package' ? (
            <TextInput label={t('connect.mcp.version')} placeholder={t('connect.mcp.version-ph')} value={version} onChange={(e) => setVersion(e.currentTarget.value)} />
          ) : null}
          <TextInput
            label={t('connect.mcp.tools-provided')}
            value={testResult?.tools?.length ? t('connect.mcp.tools-count', { n: testResult.tools.length }) : t('connect.mcp.not-tested')}
            readOnly
          />
        </Group>
        {kind === 'remote' ? (
          <>
            <Group>
              <Button variant="default" disabled={testBusy} aria-busy={testBusy} onClick={testConnection}>
                {testBusy ? t('connect.test.running') : t('connect.test-button')}
              </Button>
              {draftId ? (
                <Text size="xs" c="dimmed">
                  {t('connect.draft-created')}
                </Text>
              ) : null}
            </Group>
            {testResult ? (
              <Alert color={testResult.ok ? 'teal' : 'red'} title={testResult.ok ? t('connect.test.ok') : t('connect.test.fail')}>
                <Text size="sm">{translateBeError(testResult.detail ?? '')}</Text>
                {testResult.tools?.length ? (
                  <Text size="xs" mt={4}>
                    {`${t('connect.tools')}: ${testResult.tools.join(', ')}`}
                  </Text>
                ) : null}
              </Alert>
            ) : null}
          </>
        ) : null}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t('connect.cancel')}
          </Button>
          <Button disabled={busy} aria-busy={busy} onClick={submit}>
            {busy ? t('connect.add-mcp.submitting') : t('connect.add-mcp.submit')}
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
  // Bản nháp form (fix-draft-language): kể cả File đã chọn; thêm thành
  // công mới xóa nháp.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('skill', 'new'), {
    fileName: '',
    file: null as File | null,
    metaName: '',
    metaDesc: '',
    metaVersion: '',
    serverPath: '',
  })
  const [fileName, setFileName] = useState(d.fileName)
  const [file, setFile] = useState<File | null>(d.file)
  const [metaName, setMetaName] = useState(d.metaName)
  const [metaDesc, setMetaDesc] = useState(d.metaDesc)
  const [metaVersion, setMetaVersion] = useState(d.metaVersion)
  const [serverPath, setServerPath] = useState(d.serverPath)
  const [dragging, setDragging] = useState(false)
  const [busy, setBusy] = useState(false)
  const inputRef = useRef<HTMLInputElement | null>(null)
  useEffect(() => {
    saveDraft({ fileName, file, metaName, metaDesc, metaVersion, serverPath })
  }, [fileName, file, metaName, metaDesc, metaVersion, serverPath, saveDraft])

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
      notifyOk(t('connect.skill.zip-received'))
    } else {
      notifyError(new Error(t('connect.skill.file-type')))
    }
  }

  const submit = async () => {
    if (!metaName.trim() && !file) return notifyError(new Error(t('connect.skill.pick-or-path')))
    setBusy(true)
    try {
      // Ưu tiên tải file lên: BE tự trích tên/mô tả/phiên bản từ nội dung,
      // lưu file rồi QUÉT NGAY và trả {tool, scan} nên FE không quét lại nữa.
      if (file) {
        try {
          const result = await uploadConnectSkill(file)
          clearDraft()
          onUploaded(result)
          return
        } catch (e) {
          if (!isMissingEndpointError(e)) throw e
          if (!serverPath.trim()) {
            notifyError(new Error(t('connect.skill-upload.unavailable')))
            return
          }
          // Rơi xuống tạo bằng đường dẫn server bên dưới.
        }
      }
      if (!metaName.trim()) return notifyError(new Error(t('connect.skill.name-required')))
      if (!serverPath.trim()) {
        notifyError(new Error(t('connect.skill.pick-or-path')))
        return
      }
      const created = await createConnectSkill({ name: metaName.trim(), path: serverPath.trim() })
      clearDraft()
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
            {fileName ? t('connect.skill.selected', { name: fileName }) : t('connect.skill.dropzone')}
          </Text>
          <Text size="xs" c="dimmed">
            {t('connect.skill.meta-note')}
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
        <TextInput label={t('connect.skill.desc')} value={metaDesc} onChange={(e) => setMetaDesc(e.currentTarget.value)} />
        <TextInput label={t('connect.skill.version')} placeholder={t('connect.skill.version-ph')} value={metaVersion} onChange={(e) => setMetaVersion(e.currentTarget.value)} />
        <TextInput
          label={t('connect.skill.server-path')}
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
          <Button disabled={busy} aria-busy={busy} onClick={submit}>
            {busy ? t('connect.add-skill.submitting') : t('connect.add-skill.submit')}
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
  // Bản nháp form (fix-draft-language): thêm/bật thành công mới xóa.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('platform', 'new'), {
    platformId: 'github',
    name: '',
    apiUrl: '',
    apiKey: '',
    draftId: null as string | null,
    draftApiKey: null as string | null,
  })
  const [platformId, setPlatformId] = useState<string>(d.platformId)
  const [name, setName] = useState(d.name)
  const [apiUrl, setApiUrl] = useState(d.apiUrl)
  const [apiKey, setApiKey] = useState(d.apiKey)
  const [draftId, setDraftId] = useState<string | null>(d.draftId)
  // Key đã gửi kèm lúc tạo nháp (để submit biết key có đổi sau đó không —
  // PUT không nhận api_key nên đổi key sau khi tạo nháp thì tạo lại mục).
  const [draftApiKey, setDraftApiKey] = useState<string | null>(d.draftApiKey)
  const [testResult, setTestResult] = useState<PlatformCheck | null>(null)
  const [busy, setBusy] = useState(false)
  const [testBusy, setTestBusy] = useState(false)
  useEffect(() => {
    saveDraft({ platformId, name, apiUrl, apiKey, draftId, draftApiKey })
  }, [platformId, name, apiUrl, apiKey, draftId, draftApiKey, saveDraft])
  const isCustom = platformId === 'custom'
  const selected = platforms.find((p) => p.id === platformId)

  const testConnection = async () => {
    setTestBusy(true)
    try {
      let id = draftId
      if (isCustom) {
        if (!name.trim()) return notifyError(new Error(t('connect.platform.name-required')))
        if (!apiUrl.trim()) return notifyError(new Error(t('connect.platform.api-required')))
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
          error: t('connect.platform-test.unavailable'),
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
        if (!name.trim()) return notifyError(new Error(t('connect.platform.name-required')))
        if (!apiUrl.trim()) return notifyError(new Error(t('connect.platform.api-required')))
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
        notifyOk(t('connect.platform.added'))
        clearDraft()
        onSaved()
      } else {
        await enableConnectPlatform(platformId)
        notifyOk(t('connect.platform.enabled-ok'))
        clearDraft()
        onSaved()
      }
    } catch (e) {
      if (isMissingEndpointError(e)) {
        notifyError(new Error(t('connect.platform-custom.unavailable')))
      } else {
        notifyError(e)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={t('connect.platform.add-title')} size="lg">
      <Stack>
        <Select
          label={t('connect.platform.kind')}
          data={[...PLATFORM_CATALOGUE, { value: 'custom', label: t('connect.platform.custom') }]}
          value={platformId}
          onChange={(v) => {
            setPlatformId(v ?? 'github')
            setTestResult(null)
          }}
          allowDeselect={false}
        />
        {isCustom ? (
          <>
            <TextInput label={t('connect.platform.name')} placeholder={t('connect.platform.name-ph')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
            <TextInput label={t('connect.platform.api-url')} placeholder="https://api.… " value={apiUrl} onChange={(e) => setApiUrl(e.currentTarget.value)} required />
            {draftId ? (
              <Text size="xs" c="dimmed">
                {t('connect.draft-created')}
              </Text>
            ) : null}
          </>
        ) : (
          <Text size="sm" c="dimmed">
            {selected ? `${selected.name} - ${selected.status === 'configured' ? t('connect.status.configured') : t('connect.status.not-configured')}` : ''}
            {selected?.apiUrl ? ` · ${selected.apiUrl}` : ` · ${t('connect.platform.public-check')}`}
          </Text>
        )}
        {isCustom ? (
          <>
            <PasswordInput label="API key" placeholder={t('connect.platform.api-key-ph')} value={apiKey} onChange={(e) => setApiKey(e.currentTarget.value)} autoComplete="off" />
            <Text size="xs" c="dimmed">
              {t('connect.platform.key-note')}
            </Text>
          </>
        ) : null}
        <Group>
          <Button variant="default" disabled={testBusy} aria-busy={testBusy} onClick={testConnection}>
            {testBusy ? t('connect.test.running') : t('connect.test-button')}
          </Button>
        </Group>
        {testResult ? (
          <Alert color={testResult.ok ? 'teal' : 'red'} title={testResult.ok ? t('connect.test.ok') : t('connect.test.fail')}>
            <Text size="sm">
              {testResult.ok
                ? `${t('connect.check.reachable')}${testResult.status != null ? ` (HTTP ${testResult.status}` : ''}${testResult.ms != null ? ` · ${testResult.ms} ms` : ''}${testResult.status != null ? ')' : ''}${testResult.url ? ` · ${testResult.url}` : ''}`
                : translateBeError(testResult.error ?? t('connect.check.unreachable-period'))}
            </Text>
            {testResult.note ? (
              <Text size="xs" mt={4}>
                {translateBeError(testResult.note)}
              </Text>
            ) : null}
          </Alert>
        ) : null}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            {t('connect.cancel')}
          </Button>
          <Button disabled={busy} aria-busy={busy} onClick={submit}>
            {busy ? (isCustom ? t('connect.platform.adding') : t('connect.platform.enabling')) : isCustom ? t('connect.platform.add-title') : t('connect.platform.enable')}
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
  // Bản nháp sửa dở (fix-draft-language): nháp thắng giá trị mục hiện
  // tại; lưu thành công mới xóa.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('platform', item.id), {
    name: item.name,
    apiUrl: item.apiUrl ?? '',
  })
  const [name, setName] = useState(d.name)
  const [apiUrl, setApiUrl] = useState(d.apiUrl)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    saveDraft({ name, apiUrl })
  }, [name, apiUrl, saveDraft])

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error(t('connect.platform.name-required')))
    if (!apiUrl.trim()) return notifyError(new Error(t('connect.platform.api-required')))
    setBusy(true)
    try {
      await updateConnectPlatform(item.id, { name: name.trim(), api_url: apiUrl.trim() })
      notifyOk(t('connect.platform.saved'))
      clearDraft()
      onSaved()
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal opened onClose={onClose} title={t('connect.platform.edit-title', { name: item.name })} size="lg">
      <Stack>
        <TextInput label={t('connect.platform.name')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <TextInput label={t('connect.platform.api-url')} value={apiUrl} onChange={(e) => setApiUrl(e.currentTarget.value)} required />
        <Text size="xs" c="dimmed">
          {t('connect.platform.url-change-note')}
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
            busyLabel={t('common.deleting')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button disabled={busy} aria-busy={busy} onClick={submit}>
              {busy ? t('connect.saving') : t('connect.save')}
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
  // Bản nháp sửa dở (fix-draft-language): nháp thắng giá trị mục hiện
  // tại; lưu thành công mới xóa.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('mcp', item.id), {
    kind: (item.kind === 'package' ? 'package' : item.kind === 'remote' ? 'remote' : 'local') as 'local' | 'package' | 'remote',
    name: item.name,
    command: item.command ?? '',
    sourcePath: item.path ?? item.source ?? '',
    args: (item.args ?? []).join('\n'),
    envText: formatEnvKeys(itemEnvKeys(item)),
    ecosystem: itemEcosystem(item),
    packageName: item.package_name ?? '',
    packageArgs: itemPackageArgs(item).join('\n'),
    version: item.version ?? '',
    url: item.url ?? '',
    auth: '',
  })
  const [kind, setKind] = useState<'local' | 'package' | 'remote'>(d.kind)
  const [name, setName] = useState(d.name)
  const [command, setCommand] = useState(d.command)
  // F2: điền sẵn path hiện tại (BE trả cả `path` lẫn `source`); xóa trắng
  // rồi Lưu = gửi "" để BE gỡ path.
  const [sourcePath, setSourcePath] = useState(d.sourcePath)
  const [pathError, setPathError] = useState<string | null>(null)
  const [args, setArgs] = useState(d.args)
  const [envText, setEnvText] = useState(d.envText)
  const [ecosystem, setEcosystem] = useState<'npm' | 'pypi'>(d.ecosystem)
  const [packageName, setPackageName] = useState(d.packageName)
  const [packageArgs, setPackageArgs] = useState(d.packageArgs)
  const [packageError, setPackageError] = useState<string | null>(null)
  const [versionError, setVersionError] = useState<string | null>(null)
  const [version, setVersion] = useState(d.version)
  const [url, setUrl] = useState(d.url)
  const [auth, setAuth] = useState(d.auth)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    saveDraft({ kind, name, command, sourcePath, args, envText, ecosystem, packageName, packageArgs, version, url, auth })
  }, [kind, name, command, sourcePath, args, envText, ecosystem, packageName, packageArgs, version, url, auth, saveDraft])

  // Kind gửi trong PUT: họ Local giữ nguyên 'local'/'source' của mục cũ
  // (gửi 'source' cho mục local cũng tính là đổi kind, bắt quét lại oan);
  // chuyển họ thì gửi kind đích để BE đổi loại tại chỗ.
  const putKind =
    kind === 'package'
      ? ('package' as const)
      : kind === 'remote'
        ? ('remote' as const)
        : item.kind === 'local'
          ? ('local' as const)
          : ('source' as const)
  const kindChanged = putKind !== item.kind

  const switchKind = (next: 'local' | 'package' | 'remote') => {
    // Local -> Package khi form gói còn trống: tách gói từ lệnh npx/uvx
    // hiện tại (mục npx cũ chuyển loại không phải gõ lại).
    if (next === 'package' && !packageName.trim()) {
      const parsed = parsePackageCommand(commandTokens(command, args))
      if (parsed) {
        setEcosystem(parsed.ecosystem)
        setPackageName(parsed.packageName)
        if (parsed.version) setVersion(parsed.version)
        setPackageArgs(parsed.args.join('\n'))
      }
    }
    // Package -> Local khi chưa có lệnh: điền lệnh chạy tương ứng gói.
    if (next === 'local' && !command.trim() && packageName.trim()) {
      const rest = packageArgs.split('\n').map((a) => a.trim()).filter(Boolean)
      if (ecosystem === 'npm') {
        setCommand('npx')
        setArgs(['-y', version.trim() ? `${packageName.trim()}@${version.trim()}` : packageName.trim(), ...rest].join('\n'))
      } else {
        setCommand('uvx')
        setArgs([version.trim() ? `${packageName.trim()}==${version.trim()}` : packageName.trim(), ...rest].join('\n'))
      }
    }
    setKind(next)
  }

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error(t('connect.mcp.name-required')))
    if (kind === 'local' && !command.trim()) return notifyError(new Error(t('connect.mcp.command-required')))
    if (kind === 'remote' && !url.trim().startsWith('https://')) return notifyError(new Error(t('connect.mcp.https-required')))
    if (kind === 'package') {
      if (!packageName.trim()) return setPackageError(t('connect.add-mcp.package.required'))
      if (!isValidPackageName(ecosystem, packageName.trim())) return setPackageError(t('connect.add-mcp.package.invalid'))
      if (!isExactPackageVersion(version.trim())) return setVersionError(t('connect.add-mcp.version.required'))
    }
    setBusy(true)
    setPathError(null)
    setPackageError(null)
    setVersionError(null)
    try {
      const lines = (s: string) => s.split('\n').map((a) => a.trim()).filter(Boolean).join('\n')
      // Chỉ trường quyết định mã chạy mới tính là đổi mã; đổi tên hiển
      // thị riêng không kích hoạt quét lại (connectLogic.shouldAutoRescan
      // quyết định cuối cùng theo last_scan BE trả về).
      const codeChanged =
        kindChanged ||
        (kind === 'remote' ? url.trim() !== (item.url ?? '') : false) ||
        (kind === 'local'
          ? command.trim() !== (item.command ?? '') ||
            sourcePath.trim() !== (item.path ?? item.source ?? '') ||
            lines(args) !== lines((item.args ?? []).join('\n'))
          : false) ||
        (kind === 'package'
          ? ecosystem !== itemEcosystem(item) ||
            packageName.trim() !== (item.package_name ?? '') ||
            version.trim() !== (item.version ?? '') ||
            lines(packageArgs) !== lines(itemPackageArgs(item).join('\n'))
          : false)
      const body =
        kind === 'remote'
          ? { name: name.trim(), kind: 'remote' as const, put_kind: putKind, url: url.trim(), auth_header: auth.trim() ? auth.trim() : undefined }
          : kind === 'package'
            ? {
                name: name.trim(),
                kind: 'package' as const,
                put_kind: putKind,
                ecosystem,
                package_name: packageName.trim(),
                version: version.trim(),
                args: packageArgs.trim()
                  ? packageArgs.split('\n').map((a) => a.trim()).filter(Boolean)
                  : [],
                env: parseEnvVars(envText),
              }
            : {
                name: name.trim(),
                kind: 'source' as const,
                put_kind: putKind,
                command: command.trim(),
                // F2: luôn gửi tường minh (kể cả "") — PUT gộp config nên
                // vắng key là BE giữ path cũ; "" = gỡ path.
                source_path: sourcePath.trim(),
                args: args.trim() ? args.split('\n').map((a) => a.trim()).filter(Boolean) : undefined,
                env: parseEnvVars(envText),
              }
      const { item: saved, recreated } = await updateConnectMcp(item.id, body)
      clearDraft()
      // Đổi phiên bản/địa chỉ/lệnh chạy thì BE tự vô hiệu lần quét cũ
      // (last_scan=None, enabled=False). Mục tạo lại (fallback) đã quét xong
      // trong lúc lưu nên chỉ cần tải lại; mục sửa tại chỗ mà lần quét bị
      // vô hiệu (kể cả do mã nguồn stale sửa ngoài API) thì quét lại ngay
      // đúng một lần.
      if (recreated) {
        notifyOk(t('connect.saved-recreated'))
        onSaved(saved, false)
      } else if (shouldAutoRescan(item, saved, codeChanged)) {
        onSaved(saved, true)
      } else {
        onSaved(saved, false)
      }
    } catch (e) {
      // F2: như form Thêm — 400 path hiện ngay dưới trường path, lỗi spec
      // gói hiện dưới trường gói/phiên bản.
      if (isSourcePathError(e)) setPathError(translateBeError(e.message))
      else if (isPackageSpecError(e)) {
        if (e.message.includes('version phải ghim')) setVersionError(translateBeError(e.message))
        else setPackageError(translateBeError(e.message))
      } else notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  const envField = (
    <>
      <Textarea
        label={t('connect.mcp.env-edit-label')}
        placeholder={t('connect.mcp.env-edit-ph')}
        value={envText}
        onChange={(e) => setEnvText(e.currentTarget.value)}
        autosize
        minRows={2}
      />
      <Text size="xs" c="dimmed">
        {t('connect.mcp.env-edit-note')}
      </Text>
    </>
  )

  return (
    <Modal opened onClose={onClose} title={t('connect.mcp.edit-title', { name: item.name })} size="lg">
      <Stack>
        <TextInput label={t('connect.add-mcp.name')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <div>
          <Text size="sm" fw={500} mb={4}>
            {t('connect.add-mcp.kind')}
          </Text>
          <div className="cn-segmented" role="group" aria-label={t('connect.add-mcp.kind')}>
            <button type="button" className={kind === 'local' ? 'on' : ''} onClick={() => switchKind('local')}>
              Local
            </button>
            <button type="button" className={kind === 'package' ? 'on' : ''} onClick={() => switchKind('package')}>
              Package
            </button>
            <button type="button" className={kind === 'remote' ? 'on' : ''} onClick={() => switchKind('remote')}>
              Remote
            </button>
          </div>
        </div>
        {kindChanged ? (
          <Alert color="yellow">
            <Text size="sm">{t('connect.edit-mcp.kind-change-note')}</Text>
          </Alert>
        ) : null}
        {kind === 'package' ? (
          <>
            <Select
              label={t('connect.add-mcp.ecosystem')}
              data={[
                { value: 'npm', label: 'npm' },
                { value: 'pypi', label: 'PyPI' },
              ]}
              value={ecosystem}
              onChange={(v) => {
                if (v === 'npm' || v === 'pypi') {
                  setEcosystem(v)
                  setPackageError(null)
                }
              }}
              allowDeselect={false}
            />
            <TextInput
              label={t('connect.add-mcp.package')}
              placeholder={t('connect.add-mcp.package.placeholder')}
              value={packageName}
              onChange={(e) => {
                setPackageName(e.currentTarget.value)
                setPackageError(null)
              }}
              required
              error={packageError}
            />
            <TextInput
              label={t('connect.add-mcp.version')}
              placeholder={t('connect.add-mcp.version.placeholder')}
              description={t('connect.add-mcp.version.hint')}
              value={version}
              onChange={(e) => {
                setVersion(e.currentTarget.value)
                setVersionError(null)
              }}
              required
              error={versionError}
            />
            <Textarea
              label={t('connect.add-mcp.args')}
              description={t('connect.add-mcp.package-args.hint')}
              value={packageArgs}
              onChange={(e) => setPackageArgs(e.currentTarget.value)}
              autosize
              minRows={2}
            />
            {envField}
          </>
        ) : kind === 'remote' ? (
          <>
            <TextInput label={t('connect.add-mcp.url')} value={url} onChange={(e) => setUrl(e.currentTarget.value)} required />
            <PasswordInput label={t('connect.mcp.auth-new')} placeholder="Bearer …" value={auth} onChange={(e) => setAuth(e.currentTarget.value)} autoComplete="off" />
          </>
        ) : (
          <>
            <TextInput label={t('connect.add-mcp.command')} value={command} onChange={(e) => setCommand(e.currentTarget.value)} required />
            <TextInput
              label={t('connect.add-mcp.source-path')}
              placeholder={t('connect.add-mcp.source-path.placeholder')}
              description={t('connect.add-mcp.source-path.hint')}
              value={sourcePath}
              onChange={(e) => {
                setSourcePath(e.currentTarget.value)
                setPathError(null)
              }}
              error={pathError}
            />
            <Textarea label={t('connect.add-mcp.args')} value={args} onChange={(e) => setArgs(e.currentTarget.value)} autosize minRows={2} />
            {envField}
          </>
        )}
        <Text size="xs" c="dimmed">
          {t('connect.edit-mcp.rescan-note')}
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
            busyLabel={t('common.deleting')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button disabled={busy} aria-busy={busy} onClick={submit}>
              {busy ? t('connect.saving') : t('connect.save')}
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
  // Bản nháp sửa dở (fix-draft-language): lưu thành công mới xóa.
  const { initial: d, save: saveDraft, clear: clearDraft } = useFormDraft(connectDraftKey('skill', item.id), {
    name: item.name,
    path: item.path ?? '',
  })
  const [name, setName] = useState(d.name)
  const [path, setPath] = useState(d.path)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    saveDraft({ name, path })
  }, [name, path, saveDraft])

  const submit = async () => {
    if (!name.trim()) return notifyError(new Error(t('connect.skill.name-required')))
    if (!path.trim()) return notifyError(new Error(t('connect.skill.path-required')))
    setBusy(true)
    try {
      // Đổi đường dẫn là đổi mã chạy; đổi tên riêng thì không.
      const codeChanged = path.trim() !== (item.path ?? '')
      const { item: saved, recreated } = await updateConnectSkill(item.id, { name: name.trim(), path: path.trim() })
      clearDraft()
      if (recreated) {
        notifyOk(t('connect.saved-recreated'))
        onSaved(saved, false)
      } else if (shouldAutoRescan(item, saved, codeChanged)) {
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
    <Modal opened onClose={onClose} title={t('connect.skill.edit-title', { name: item.name })} size="lg">
      <Stack>
        <TextInput label={t('connect.add-skill.name')} value={name} onChange={(e) => setName(e.currentTarget.value)} required />
        <TextInput label={t('connect.add-skill.path')} value={path} onChange={(e) => setPath(e.currentTarget.value)} required />
        <Text size="xs" c="dimmed">
          {t('connect.skill.path-change-note')}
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
            busyLabel={t('common.deleting')}
            onConfirm={onRemove}
          />
          <Group>
            <Button variant="default" onClick={onClose}>
              {t('connect.cancel')}
            </Button>
            <Button disabled={busy} aria-busy={busy} onClick={submit}>
              {busy ? t('connect.saving') : t('connect.save')}
            </Button>
          </Group>
        </Group>
      </Stack>
    </Modal>
  )
}
