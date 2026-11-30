// Trang Cài đặt — 4 khung theo spec demo đã duyệt:
//   (1) Tài khoản — đổi mật khẩu, TOTP 2FA (bật/đổi + mã khôi phục), các nơi
//       đang đăng nhập + đăng xuất nơi khác (đưa lại 30/11, quyết định 5b)
//   (2) Thông báo — ntfy + ngưỡng cảnh báo
//   (3) Hệ thống — khởi động lại gateway + kite-workflow-worker (đưa lại 30/11),
//       sao lưu cấu hình (tải file JSON), cập nhật Kite + dọn ổ đĩa (đưa lại 30/11)
//   (4) Giới hạn & Chi phí — trần ngày/tháng + trần quota Kaggle
// Mọi nút lưu đều toast xác nhận. Không có thanh cuộn riêng trong trang.
// API xem web/src/pages/Settings.api.ts: endpoint thật + 1 contract BE chưa có
// (tắt 2FA — bị chặn bởi app.py, xem Settings.api.ts). Mã khôi phục: xác nhận
// TOTP lần đầu trả 8 mã, tái sinh mã trả 10 mã (khác biệt cố tình); UI hiển
// thị đúng số API trả về, không hard-code số lượng.
// Chuỗi mới viết thẳng tiếng Việt trong file này (không sửa file i18n dùng
// chung — lane khác cùng worktree; wave 2 gom chuỗi vào i18n sau); chuỗi cũ
// dùng lại key i18n sẵn có.
import {
  Alert,
  Badge,
  Button,
  Card,
  Code,
  CopyButton,
  Group,
  NumberInput,
  PasswordInput,
  Select,
  SimpleGrid,
  Stack,
  Table,
  Text,
  TextInput,
  Title,
} from '@mantine/core'
import { useEffect, useState, type ReactNode } from 'react'
import { ConfirmButton, Empty, JsonView, KeyValue, Loading, Page } from '../components/common'
import { loadMe, useKite } from '../store'
import { ago, attempt, fmtTime, notifyError, notifyOk, useLoad, usd } from '../util'
import { useT, type DictKey } from '../i18n'
import {
  checkAlerts,
  createAlertRule,
  deleteAlertRule,
  downloadConfigBackup,
  getCleanupPlan,
  getLimits,
  getMonitor,
  getNotifications,
  getSettings,
  getUpdatePlan,
  isConflict,
  listAlertRules,
  logoutOthers,
  regenerateRecoveryCodes,
  restartServices,
  runCleanup,
  runUpdate,
  saveWorkerCaps,
  testNtfy,
  totpBegin,
  totpConfirm,
  changePassword,
  updateLimits,
  updateNotifications,
  type AlertMetric,
  type AlertRule,
  type MonitorWorker,
  type UpdatePlan,
} from './Settings.api'

// Panel theo spec: nền #17171d trên nền trang tối, primary indigo của theme.
const PANEL_BG = '#17171d'

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card withBorder bg={PANEL_BG}>
      <Title order={5} mb="xs">
        {title}
      </Title>
      {children}
    </Card>
  )
}

export default function Settings() {
  const t = useT()
  return (
    <Page title={t('settings.title')}>
      <SimpleGrid cols={{ base: 1, lg: 2 }}>
        <Stack>
          <Account />
          <Notifications />
        </Stack>
        <Stack>
          <System />
          <Limits />
        </Stack>
      </SimpleGrid>
    </Page>
  )
}

// ---------------------------------------------------------------- (1) Tài khoản
function Account() {
  const t = useT()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [again, setAgain] = useState('')
  const [code, setCode] = useState('')
  const me = useKite((s) => s.me)
  return (
    <Section title={`Tài khoản${me?.username ? ` — ${me.username}` : ''}`}>
      <Stack gap="xs">
        <PasswordInput label={t('settings.account.current')} value={current} onChange={(e) => setCurrent(e.currentTarget.value)} autoComplete="current-password" required />
        <PasswordInput label={t('settings.account.new')} value={next} onChange={(e) => setNext(e.currentTarget.value)} autoComplete="new-password" required />
        <PasswordInput
          label={t('settings.account.again')}
          value={again}
          onChange={(e) => setAgain(e.currentTarget.value)}
          error={again && again !== next ? t('settings.account.mismatch') : undefined}
          autoComplete="new-password"
          required
        />
        <TextInput label={t('settings.account.code')} value={code} onChange={(e) => setCode(e.currentTarget.value)} inputMode="numeric" maxLength={6} required />
        <Group>
          <Button
            disabled={!current || next.length < 12 || next !== again || code.length !== 6}
            onClick={async () => {
              const res = await attempt(() => changePassword({ current, next, code }), t('settings.account.changed'))
              if (res) {
                setCurrent('')
                setNext('')
                setAgain('')
                setCode('')
              }
            }}
          >
            {t('settings.account.change')}
          </Button>
        </Group>
        <Text size="xs" c="dimmed">
          {t('settings.account.note')}
        </Text>
      </Stack>
      <TwoFactor />
      <Sessions />
    </Section>
  )
}

// Các nơi đang đăng nhập (đưa lại 30/11, quyết định 5b): danh sách lấy từ
// GET /api/auth/me (store.me.sessions); nút đăng xuất nơi khác gọi
// POST /api/auth/logout-others, giữ nguyên phiên đang dùng.
function Sessions() {
  const t = useT()
  const me = useKite((s) => s.me)
  // BE list_sessions (poc/kaggle_worker/web/db.py) trả {id, created_at,
  // last_seen, ip, agent}; type Me.sessions trong api.ts ghi user_agent —
  // đọc cả hai tên, không sửa type dùng chung.
  const sessions = (me?.sessions ?? []) as Array<{ ip?: string; agent?: string; user_agent?: string; last_seen?: number }>
  return (
    <Stack gap="xs" mt="md">
      <Group justify="space-between">
        <Title order={6}>{t('settings.sessions.title')}</Title>
        <ConfirmButton
          size="xs"
          variant="light"
          color="red"
          label={t('settings.sessions.logout-others')}
          title={t('settings.sessions.logout-others-title')}
          confirmLabel={t('settings.sessions.logout')}
          onConfirm={async () => {
            await attempt(() => logoutOthers(), t('settings.sessions.logged-out'))
            loadMe()
          }}
        />
      </Group>
      {sessions.length ? (
        <Table>
          <Table.Tbody>
            {sessions.map((s, i) => (
              <Table.Tr key={i}>
                <Table.Td>
                  <Text size="sm">{s.ip}</Text>
                  <Text size="xs" c="dimmed" lineClamp={1}>
                    {s.agent ?? s.user_agent}
                  </Text>
                </Table.Td>
                <Table.Td>
                  <Text size="xs" c="dimmed">
                    {ago(s.last_seen)}
                  </Text>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      ) : (
        <Empty>{t('settings.sessions.empty')}</Empty>
      )}
    </Stack>
  )
}

function TwoFactor() {
  const t = useT()
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [pending, setPending] = useState<{ secret: string; uri: string } | null>(null)
  const [confirmCode, setConfirmCode] = useState('')
  // Mã khôi phục mới, BE chỉ trả đúng 1 lần: xác nhận TOTP lần đầu trả 8 mã,
  // tái sinh mã (nút dưới) trả 10 mã (khác biệt cố tình — xem Settings.api.ts).
  // UI hiển thị đúng số API trả về, không hard-code số lượng; tắt khối này
  // là mất luôn, phải tái sinh hoặc đổi 2FA lần nữa mới có bộ mới.
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null)
  return (
    <Stack gap="xs" mt="md">
      <Title order={6}>{t('settings.totp.title')}</Title>
      {recoveryCodes ? (
        <Alert color="yellow" title={t('settings.totp.recovery-title')}>
          <Text size="sm" mb="xs">
            {t('settings.totp.recovery-note')}
          </Text>
          <Stack gap={4}>
            {recoveryCodes.map((c) => (
              <Code key={c}>{c}</Code>
            ))}
          </Stack>
          <Group mt="sm">
            <CopyButton value={recoveryCodes.join('\n')}>
              {({ copied, copy }) => (
                <Button size="compact-xs" variant="light" onClick={copy}>
                  {copied ? t('settings.totp.copied') : t('settings.totp.recovery-copy-all')}
                </Button>
              )}
            </CopyButton>
            <Button size="compact-xs" variant="default" onClick={() => setRecoveryCodes(null)}>
              {t('settings.totp.recovery-saved')}
            </Button>
          </Group>
        </Alert>
      ) : null}
      {!pending ? (
        <Stack gap="xs">
          <PasswordInput label={t('settings.totp.password')} value={password} onChange={(e) => setPassword(e.currentTarget.value)} required />
          <TextInput label={t('settings.totp.current-code')} value={code} onChange={(e) => setCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
          <Group>
            <Button
              variant="light"
              disabled={!password || code.length !== 6}
              onClick={async () => {
                const res = await attempt(() => totpBegin({ password, code }))
                if (res) {
                  setPending(res)
                  setPassword('')
                  setCode('')
                }
              }}
            >
              {t('settings.totp.create')}
            </Button>
            <Button
              variant="default"
              disabled={!password || code.length !== 6}
              onClick={async () => {
                const res = await attempt(() => regenerateRecoveryCodes({ password, code }))
                if (res) {
                  notifyOk(`Đã tái sinh ${res.count} mã khôi phục mới — mã cũ hết hiệu lực`)
                  setRecoveryCodes(res.recovery_codes)
                  setPassword('')
                  setCode('')
                }
              }}
            >
              Tái sinh mã khôi phục
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            {t('settings.totp.note-prefix')} <Code>kite web admin --reset</Code>. Tái sinh mã cần nhập lại mật khẩu + mã 2FA hiện tại; bộ mới thay thế mã cũ ngay (số mã hiện đúng theo API trả về).
          </Text>
        </Stack>
      ) : (
        <Stack gap="xs">
          <Text size="sm">{t('settings.totp.add')}</Text>
          <Group gap="xs">
            <Code style={{ fontSize: 14 }}>{pending.secret}</Code>
            <CopyButton value={pending.secret}>
              {({ copied, copy }) => (
                <Button size="compact-xs" variant="light" onClick={copy}>
                  {copied ? t('settings.totp.copied') : t('settings.totp.copy')}
                </Button>
              )}
            </CopyButton>
          </Group>
          <TextInput label={t('settings.totp.new-code')} value={confirmCode} onChange={(e) => setConfirmCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
          <Group>
            <Button
              disabled={confirmCode.length !== 6}
              onClick={async () => {
                const res = await attempt(() => totpConfirm(confirmCode), t('settings.totp.confirmed'))
                if (res) {
                  setRecoveryCodes(Array.isArray(res.recovery_codes) ? res.recovery_codes : [])
                  setPending(null)
                  setConfirmCode('')
                }
              }}
            >
              {t('settings.totp.confirm')}
            </Button>
            <Button variant="default" onClick={() => setPending(null)}>
              {t('common.cancel')}
            </Button>
          </Group>
        </Stack>
      )}
      <Group justify="space-between" mt="xs">
        <Text size="sm">Tắt 2FA</Text>
        <Button size="xs" variant="default" disabled>
          Tắt 2FA
        </Button>
      </Group>
      <Text size="xs" c="dimmed">
        BE chưa có endpoint tắt 2FA (chỉ có đổi app 2FA ở trên); muốn tắt thì sửa trên máy Kite. Contract: POST /api/auth/totp/disable — xem Settings.api.ts.
      </Text>
    </Stack>
  )
}

// ---------------------------------------------------------------- (2) Thông báo
const METRICS: AlertMetric[] = ['cost_day_pct', 'cost_month_pct', 'kaggle_quota_pct', 'runpod_month_usd']
const METRIC_KEYS: Record<AlertMetric, DictKey> = {
  cost_day_pct: 'monitor.alerts.metric.cost-day-pct',
  cost_month_pct: 'monitor.alerts.metric.cost-month-pct',
  kaggle_quota_pct: 'monitor.alerts.metric.kaggle-quota-pct',
  runpod_month_usd: 'monitor.alerts.metric.runpod-month-usd',
}

function formatRuleValue(metric: string, value: number): string {
  return metric === 'runpod_month_usd' ? usd(value) : `${value.toFixed(1)}%`
}

function Notifications() {
  const t = useT()
  const settings = useLoad(() => getSettings(), [])
  const alerts = useLoad(() => listAlertRules(), [])
  const monitor = useLoad(() => getMonitor(), [])
  const notifyCfg = useLoad(() => getNotifications(), [])
  const [workerId, setWorkerId] = useState('')
  const [metric, setMetric] = useState<AlertMetric>('cost_day_pct')
  const [threshold, setThreshold] = useState<number | ''>('')
  const [checking, setChecking] = useState(false)
  const [nearCapPct, setNearCapPct] = useState<number | ''>('')
  const [ntfyUrl, setNtfyUrl] = useState('')
  useEffect(() => {
    if (notifyCfg.data) setNearCapPct(notifyCfg.data.near_cap_pct)
  }, [notifyCfg.data?.near_cap_pct])
  const workers = monitor.data?.workers ?? []
  const rules = alerts.data?.rules ?? []
  const workerLabel = (id: string) => workers.find((w) => w.id === id)?.label || id
  const metricLabel = (m: string) => (METRIC_KEYS[m as AlertMetric] ? t(METRIC_KEYS[m as AlertMetric]) : m)
  return (
    <Section title="Thông báo">
      {!settings.data ? (
        <Loading error={settings.error} />
      ) : (
        <Group justify="space-between">
          <Group gap="xs">
            <Text size="sm">{t('settings.machine.ntfy')}</Text>
            {settings.data.ntfy ? (
              <Badge color="teal" variant="light">
                {t('settings.machine.ntfy-on')}
              </Badge>
            ) : (
              <Badge color="gray" variant="light">
                {t('settings.machine.ntfy-off')}
              </Badge>
            )}
          </Group>
          <Button
            size="xs"
            variant="light"
            disabled={!settings.data.ntfy}
            onClick={() => attempt(() => testNtfy(), t('settings.machine.ntfy-sent'))}
          >
            {t('settings.machine.ntfy-test')}
          </Button>
        </Group>
      )}
      {settings.data && !settings.data.ntfy ? (
        <Stack gap="xs" mt="xs">
          <TextInput
            label="Topic ntfy (URL)"
            placeholder="https://ntfy.sh/kite-..."
            value={ntfyUrl}
            onChange={(e) => setNtfyUrl(e.currentTarget.value)}
            required
          />
          <Group>
            <Button
              size="xs"
              disabled={!ntfyUrl.trim()}
              onClick={async () => {
                const res = await attempt(
                  () =>
                    updateNotifications({
                      enabled: true,
                      url: ntfyUrl.trim(),
                      near_cap_pct: nearCapPct === '' ? undefined : Number(nearCapPct),
                    }),
                  'Đã bật ntfy',
                )
                if (res) {
                  setNtfyUrl('')
                  settings.reload()
                  notifyCfg.reload()
                }
              }}
            >
              Bật ntfy
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            URL topic được ghi vào secret file trên máy Kite, không bao giờ hiện lại trên web; tắt rồi bật lại không cần gõ lại.
          </Text>
        </Stack>
      ) : null}
      {notifyCfg.data ? (
        <Stack gap="xs" mt="md">
          <NumberInput
            label="Ngưỡng cảnh báo sớm (% trần relay)"
            description="Khi chi tiêu chạm ngưỡng này thì gửi cảnh báo; mặc định 80%."
            value={nearCapPct}
            onChange={(v) => setNearCapPct(typeof v === 'number' ? v : '')}
            min={0}
            max={100}
          />
          <Group>
            <Button
              size="xs"
              disabled={nearCapPct === '' || Number(nearCapPct) < 0 || Number(nearCapPct) > 100 || Number(nearCapPct) === notifyCfg.data.near_cap_pct}
              onClick={async () => {
                const res = await attempt(
                  () => updateNotifications({ enabled: notifyCfg.data?.enabled ?? false, near_cap_pct: Number(nearCapPct) }),
                  'Đã lưu ngưỡng cảnh báo',
                )
                if (res) notifyCfg.reload()
              }}
            >
              Lưu ngưỡng
            </Button>
            {notifyCfg.data.enabled ? (
              <Button
                size="xs"
                variant="default"
                onClick={async () => {
                  const res = await attempt(() => updateNotifications({ enabled: false }), 'Đã tắt ntfy')
                  if (res) {
                    settings.reload()
                    notifyCfg.reload()
                  }
                }}
              >
                Tắt ntfy
              </Button>
            ) : null}
          </Group>
        </Stack>
      ) : null}
      <Title order={6} mt="md">
        Ngưỡng cảnh báo
      </Title>
      <Text size="xs" c="dimmed">
        Cảnh báo mặc định 80% trần relay đã có sẵn; đặt trùng 80% sẽ nhận 2 tin. Ngưỡng trên áp dụng cho mọi worker relay.
      </Text>
      {alerts.loading ? (
        <Loading />
      ) : rules.length ? (
        <Table mt="xs">
          <Table.Tbody>
            {rules.map((r: AlertRule) => (
              <Table.Tr key={r.id}>
                <Table.Td>
                  <Text size="sm">{workerLabel(r.worker_id)}</Text>
                  <Text size="xs" c="dimmed">
                    {metricLabel(r.metric)} ≥ {formatRuleValue(r.metric, r.threshold)}
                  </Text>
                </Table.Td>
                <Table.Td style={{ textAlign: 'right' }}>
                  <Button
                    size="compact-xs"
                    variant="subtle"
                    color="red"
                    onClick={async () => {
                      const done = await attempt(() => deleteAlertRule(r.id), t('monitor.alerts.deleted'))
                      if (done !== undefined) alerts.reload()
                    }}
                  >
                    {t('monitor.alerts.delete')}
                  </Button>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      ) : (
        <Empty>{t('monitor.alerts.rules-empty')}</Empty>
      )}
      <Stack gap="xs" mt="xs">
        <Select
          label={t('monitor.alerts.worker')}
          placeholder={workers.length ? undefined : t('monitor.alerts.workers-empty')}
          data={workers.map((w) => ({ value: w.id, label: w.label || w.id }))}
          value={workerId || null}
          onChange={(v) => setWorkerId(v ?? '')}
        />
        <Select
          label={t('monitor.alerts.metric')}
          data={METRICS.map((m) => ({ value: m, label: metricLabel(m) }))}
          value={metric}
          onChange={(v) => setMetric((v as AlertMetric) ?? 'cost_day_pct')}
        />
        <NumberInput
          label={t('monitor.alerts.threshold')}
          description={t('monitor.alerts.threshold-hint')}
          value={threshold}
          onChange={(v) => setThreshold(typeof v === 'number' ? v : '')}
          min={0}
        />
        <Group>
          <Button
            disabled={!workerId || threshold === '' || threshold < 0}
            onClick={async () => {
              const res = await attempt(
                () => createAlertRule({ worker_id: workerId, metric, threshold: Number(threshold) }),
                t('monitor.alerts.saved'),
              )
              if (res) {
                setThreshold('')
                alerts.reload()
              }
            }}
          >
            {t('monitor.alerts.save')}
          </Button>
          <Button
            variant="default"
            loading={checking}
            onClick={async () => {
              setChecking(true)
              try {
                const res = await checkAlerts()
                notifyOk(res.fired.length ? t('monitor.alerts.checked-fired', { n: res.fired.length }) : t('monitor.alerts.checked-none'))
                alerts.reload()
              } catch (error) {
                notifyError(error)
              } finally {
                setChecking(false)
              }
            }}
          >
            {checking ? t('monitor.alerts.checking') : t('monitor.alerts.check-now')}
          </Button>
        </Group>
      </Stack>
    </Section>
  )
}

// ---------------------------------------------------------------- (3) Hệ thống
function System() {
  const t = useT()
  const settings = useLoad(() => getSettings(), [])
  const s = settings.data
  const [conflict, setConflict] = useState<{ services: string[]; message: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const restart = async (services: string[], force: boolean) => {
    setBusy(true)
    try {
      const res = await restartServices(services, force)
      if (res.ok === false) {
        notifyError(res.error ?? t('settings.restart.failed'))
        return
      }
      setConflict(null)
      notifyOk(res.queued ? t('settings.restart.requested') : t('settings.restart.done'))
    } catch (error) {
      if (!force && isConflict(error)) {
        setConflict({ services, message: error.message })
        return
      }
      notifyError(error)
    } finally {
      setBusy(false)
    }
  }
  return (
    <Section title="Hệ thống">
      {!s ? (
        <Loading error={settings.error} />
      ) : (
        <KeyValue
          rows={[
            [t('settings.machine.version'), [s.version?.commit || '?', s.version?.subject].filter(Boolean).join(' · ')],
            [t('settings.machine.date'), fmtTime(s.version?.date)],
            [t('settings.machine.gateway'), `${s.gateway.host}:${s.gateway.port}`],
            [t('settings.machine.worker-address'), s.gateway.public_url ?? t('settings.machine.worker-address-unset')],
            [t('settings.machine.state-dir'), <Code key="d">{s.state_dir}</Code>],
            [
              t('settings.machine.web-codes'),
              s.confirm_codes_on_web ? t('settings.machine.web-codes-on') : t('settings.machine.web-codes-off'),
            ],
          ]}
        />
      )}
      <Title order={6} mt="md">
        {t('settings.restart.title')}
      </Title>
      <Text size="sm" c="dimmed" mb="xs">
        {t('settings.restart.note')}
      </Text>
      {conflict ? (
        <Alert color="yellow" title="Đang có task chạy" mb="xs">
          <Text size="sm" mb="xs">
            {conflict.message}
          </Text>
          <ConfirmButton
            size="xs"
            color="red"
            label={`Khởi động lại ${conflict.services.join(', ')} bất chấp`}
            title={`Khởi động lại ${conflict.services.join(', ')} bất chấp?`}
            message="Task đang chạy sẽ bị cắt ngang."
            confirmLabel="Khởi động lại bất chấp"
            onConfirm={() => restart(conflict.services, true)}
          />
        </Alert>
      ) : null}
      <Group>
        <ConfirmButton
          label="Khởi động lại gateway"
          title="Khởi động lại gateway?"
          message="Gateway dừng rồi chạy lại; worker đang chạy task sẽ mất kết nối tới gateway trong lúc khởi động lại."
          confirmLabel="Khởi động lại"
          loading={busy}
          onConfirm={() => restart(['kite-gateway'], false)}
        />
        <ConfirmButton
          label="Khởi động lại kite-workflow-worker"
          title="Khởi động lại kite-workflow-worker?"
          message="Dịch vụ workflow dừng rồi chạy lại; task đang chạy phải chờ worker quay lại. Không làm được khi có task đang chạy."
          confirmLabel="Khởi động lại"
          loading={busy}
          onConfirm={() => restart(['kite-workflow-worker'], false)}
        />
      </Group>
      <Title order={6} mt="md">
        Sao lưu cấu hình
      </Title>
      <Group>
        <Button
          variant="light"
          onClick={async () => {
            const res = await attempt(() => downloadConfigBackup())
            if (res) notifyOk(`Đã tải file sao lưu cấu hình (JSON, đã lược secret) — gồm ${res.workers} worker`)
          }}
        >
          Tải file JSON
        </Button>
      </Group>
      <Text size="xs" c="dimmed" mt="xs">
        File là toàn bộ config.yaml đã lược secret (GET /api/settings/backup); không gồm khóa bí mật.
      </Text>
      <Update />
      <Cleanup />
    </Section>
  )
}

// Cập nhật Kite (đưa lại 30/11, quyết định 5b): GET /api/system/update xem
// trước có gì mới, POST /api/system/update để chạy. Hành vi giữ như trang cũ:
// deploy compose thì kite-stack kéo image mới (poll trạng thái mỗi 5s);
// deploy thường thì kéo code + chạy test, lỗi thì quay về bản cũ.
function Update() {
  const t = useT()
  const plan = useLoad(() => getUpdatePlan(), [])
  const [result, setResult] = useState<Record<string, any> | null>(null)
  const p = plan.data
  return (
    <>
      <Group justify="space-between" mt="md">
        <Title order={6}>{t('settings.update.title')}</Title>
        <Button size="xs" variant="subtle" onClick={plan.reload}>
          {t('settings.update.check')}
        </Button>
      </Group>
      {!p ? (
        <Loading error={plan.error} />
      ) : p.deploy === 'compose' ? (
        <StackUpdate plan={p} reload={plan.reload} onResult={setResult} />
      ) : p.error ? (
        <Alert color="red">{p.error_code === 'no_upstream' ? t('settings.update.no-upstream') : p.error}</Alert>
      ) : p.behind ? (
        <Stack gap="xs">
          <Text size="sm">{t('settings.update.behind', { count: p.behind })}</Text>
          <Code block>{(p.commits ?? []).join('\n')}</Code>
          {p.dirty?.length ? <Alert color="yellow">{t('settings.update.dirty', { files: p.dirty.join(', ') })}</Alert> : null}
          <Group>
            <ConfirmButton
              label={t('settings.update.button')}
              title={t('settings.update.title-confirm')}
              message={t('settings.update.message')}
              confirmLabel={t('settings.update.button')}
              onConfirm={async () => {
                const res = await attempt(() => runUpdate())
                if (res) {
                  setResult(res)
                  plan.reload()
                }
              }}
            />
          </Group>
        </Stack>
      ) : (
        <Text size="sm" c="dimmed">
          {t('settings.update.up-to-date', { head: p.head ?? '?' })}
        </Text>
      )}
      {result?.queued ? (
        <Alert color="blue" mt="sm">
          {t('settings.update.queued')}
        </Alert>
      ) : result ? (
        <Stack gap="xs" mt="sm">
          <Alert color={result.updated ? 'teal' : 'red'}>
            {result.updated
              ? t('settings.update.updated', { tests: result.tests })
              : result.error_code === 'no_upstream'
                ? t('settings.update.no-upstream')
                : (result.error ?? result.note ?? JSON.stringify(result))}
            {result.ui_error ? <Text size="sm" c="red">{t('settings.update.ui-error', { error: result.ui_error })}</Text> : null}
            {result.updated ? <Text size="sm">{t('settings.update.reload')}</Text> : null}
          </Alert>
          <JsonView data={result} maxHeight={200} />
        </Stack>
      ) : null}
    </>
  )
}

const STACK_STATE: Record<string, DictKey> = {
  idle: 'settings.update.state.idle',
  checking: 'settings.update.state.checking',
  updating: 'settings.update.state.updating',
  rolling_back: 'settings.update.state.rolling-back',
  restarting: 'settings.update.state.restarting',
}
const STACK_RESULT: Record<string, DictKey> = {
  updated: 'settings.update.result.updated',
  up_to_date: 'settings.update.result.up-to-date',
  busy: 'settings.update.result.busy',
  rolled_back: 'settings.update.result.rolled-back',
  failed: 'settings.update.result.failed',
  restarted: 'settings.update.result.restarted',
}

/** Deploy Compose: kite-stack trên máy kéo image, kiểm tra rồi chạy, lỗi thì giữ bản cũ. */
function StackUpdate({
  plan,
  reload,
  onResult,
}: {
  plan: UpdatePlan
  reload: () => void
  onResult: (r: Record<string, any>) => void
}) {
  const t = useT()
  const st = plan.stack ?? {}
  const last = (st.last ?? {}) as Record<string, any>
  const working = st.state && st.state !== 'idle' && st.state !== 'unknown'
  useEffect(() => {
    if (!working) return
    const id = window.setInterval(reload, 5000)
    return () => window.clearInterval(id)
  }, [working, reload])
  return (
    <Stack gap="xs">
      {plan.error ? <Alert color="yellow">{plan.error}</Alert> : null}
      <Text size="sm">
        {t('settings.update.running')} <Code>{plan.head || '?'}</Code>
        {st.current?.created ? ` (build ${fmtTime(st.current.created)})` : ''}
        {plan.behind ? (
          <>
            {' '}
            · {t('settings.update.has-new')} <Code>{plan.target}</Code>
          </>
        ) : null}
      </Text>
      <Text size="sm" c="dimmed">
        {t('settings.update.auto-note', { state: st.auto === false ? t('settings.update.auto-off') : t('settings.update.auto-on') })}
        {st.state ? ` · ${STACK_STATE[st.state] ? t(STACK_STATE[st.state]) : st.state}` : ''}
      </Text>
      {last.result ? (
        <Alert color={last.result === 'rolled_back' || last.result === 'failed' ? 'red' : 'gray'}>
          {t('settings.update.last', { time: fmtTime(last.at), result: STACK_RESULT[last.result] ? t(STACK_RESULT[last.result]) : last.result })}
          {last.message ? ` — ${last.message}` : ''}
        </Alert>
      ) : null}
      <Group>
        <ConfirmButton
          label={t('settings.update.update-now')}
          title={t('settings.update.title-confirm')}
          message={t('settings.update.stack-message')}
          confirmLabel={t('settings.update.button')}
          onConfirm={async () => {
            const res = await attempt(() => runUpdate())
            if (res) {
              onResult(res)
              reload()
            }
          }}
        />
      </Group>
    </Stack>
  )
}

// Dọn ổ đĩa (đưa lại 30/11, quyết định 5b): GET /api/system/cleanup?days=
// xem trước sẽ xóa gì, POST /api/system/cleanup {days} để xóa thật.
// Kết quả và nhật ký giữ lại; chỉ xóa bản sao repo, thư viện, bản đồ code
// và lần đo cũ hơn số ngày đã chọn.
function Cleanup() {
  const t = useT()
  const [days, setDays] = useState<number>(7)
  const plan = useLoad(() => getCleanupPlan(days), [days])
  return (
    <>
      <Title order={6} mt="md">
        {t('settings.cleanup.title')}
      </Title>
      <Group align="flex-end" gap="xs">
        <NumberInput label={t('settings.cleanup.older')} value={days} onChange={(v) => setDays(Number(v) || 7)} min={1} max={365} w={140} />
        <ConfirmButton
          variant="light"
          color="red"
          label={t('settings.cleanup.button')}
          title={t('settings.cleanup.title-confirm')}
          message={t('settings.cleanup.message')}
          confirmLabel={t('settings.cleanup.button')}
          onConfirm={async () => {
            await attempt(() => runCleanup(days), t('settings.cleanup.done'))
            plan.reload()
          }}
        />
      </Group>
      {plan.data ? (
        <Stack gap={4} mt="sm">
          {plan.data.folders ? (
            <>
              <Text size="sm">{t('settings.cleanup.preview', { folders: plan.data.folders, size: plan.data.size })}</Text>
              {(plan.data.biggest ?? []).map((b: string) => (
                <Text key={b} size="xs" c="dimmed">
                  <Code>{b}</Code>
                </Text>
              ))}
            </>
          ) : (
            <Text size="sm" c="dimmed">
              {t('settings.cleanup.empty')}
            </Text>
          )}
        </Stack>
      ) : (
        <Loading error={plan.error} />
      )}
    </>
  )
}

// ---------------------------------------------------------------- (4) Giới hạn & Chi phí
function Limits() {
  const monitor = useLoad(() => getMonitor(), [])
  const workers = monitor.data?.workers ?? []
  const relayWorkers = workers.filter((w) => w.relay)
  const kaggleWorkers = workers.filter((w) => w.type === 'kaggle')
  return (
    <Section title="Giới hạn & Chi phí">
      {!monitor.data ? (
        <Loading error={monitor.error} />
      ) : (
        <>
          <Text size="sm" c="dimmed">
            Đã chi hôm nay {usd(monitor.data.totals?.today_usd ?? 0)} · tháng này {usd(monitor.data.totals?.month_usd ?? 0)}
          </Text>
          {relayWorkers.length ? (
            <Stack gap="md" mt="sm">
              {relayWorkers.map((w) => (
                <CapsEditor key={w.id} worker={w} />
              ))}
            </Stack>
          ) : (
            <Empty>Chưa có worker relay nào để đặt trần.</Empty>
          )}
          {kaggleWorkers.length ? (
            <>
              <Title order={6} mt="md">
                Quota Kaggle
              </Title>
              <Stack gap="xs" mt="xs">
                {kaggleWorkers.map((w) => (
                  <QuotaEditor key={w.id} worker={w} />
                ))}
              </Stack>
              <Text size="xs" c="dimmed" mt="xs">
                Trần quota tính theo giờ (tối đa 168 giờ/tuần); lưu xong cần khởi động lại gateway để áp dụng.
              </Text>
            </>
          ) : null}
        </>
      )}
    </Section>
  )
}

function QuotaEditor({ worker }: { worker: MonitorWorker }) {
  const limits = useLoad(() => getLimits(), [])
  const row = limits.data?.providers.find((p) => p.id === worker.id)
  const [hours, setHours] = useState<number | ''>('')
  useEffect(() => {
    if (row?.kaggle_quota_hours != null) setHours(row.kaggle_quota_hours)
  }, [row?.kaggle_quota_hours])
  return (
    <Stack gap="xs">
      <Group justify="space-between">
        <Text size="sm">{worker.label || worker.id}</Text>
        <Text size="sm">
          {worker.kaggle?.pct_used != null ? `${worker.kaggle.pct_used.toFixed(1)}%` : '—'}
        </Text>
      </Group>
      <Text size="xs" c="dimmed">
        Đã dùng {Math.round(worker.kaggle?.used_gpu_seconds ?? 0)} giây / {worker.kaggle?.quota_gpu_seconds ?? 0} giây
        {worker.kaggle?.remaining_gpu_seconds != null ? ` · còn ${Math.round(worker.kaggle.remaining_gpu_seconds)} giây` : ''}
      </Text>
      <Group gap="xs" align="flex-end">
        <NumberInput
          label="Trần quota (giờ/tuần)"
          placeholder="Không trần"
          value={hours}
          onChange={(v) => setHours(typeof v === 'number' ? v : '')}
          min={0}
          max={168}
          decimalScale={2}
          w={170}
        />
        <Button
          disabled={hours === '' || Number(hours) <= 0 || Number(hours) > 168 || Number(hours) === row?.kaggle_quota_hours}
          onClick={async () => {
            const res = await attempt(() => updateLimits([{ id: worker.id, kaggle_quota_hours: Number(hours) }]))
            if (res) notifyOk('Đã lưu trần quota Kaggle — cần khởi động lại gateway để áp dụng')
          }}
        >
          Lưu
        </Button>
      </Group>
    </Stack>
  )
}

function CapsEditor({ worker }: { worker: MonitorWorker }) {
  const caps = worker.relay?.caps
  const [daily, setDaily] = useState<number | ''>(caps?.daily_usd ?? '')
  const [monthly, setMonthly] = useState<number | ''>(caps?.monthly_usd ?? '')
  useEffect(() => {
    setDaily(caps?.daily_usd ?? '')
    setMonthly(caps?.monthly_usd ?? '')
  }, [caps?.daily_usd, caps?.monthly_usd])
  const dirty =
    (daily === '' ? null : Number(daily)) !== (caps?.daily_usd ?? null) ||
    (monthly === '' ? null : Number(monthly)) !== (caps?.monthly_usd ?? null)
  return (
    <Stack gap="xs">
      <Group justify="space-between">
        <Text size="sm" fw={600}>
          {worker.label || worker.id}
        </Text>
        <Text size="xs" c="dimmed">
          {usd(worker.spend.today_usd)} hôm nay · {usd(worker.spend.month_usd)} tháng này
          {worker.relay?.cap_pct_day != null ? ` · ${worker.relay.cap_pct_day.toFixed(0)}% trần ngày` : ''}
          {worker.relay?.cap_pct_month != null ? ` · ${worker.relay.cap_pct_month.toFixed(0)}% trần tháng` : ''}
        </Text>
      </Group>
      <Group gap="xs" align="flex-end">
        <NumberInput
          label="Trần ngày (USD)"
          placeholder="Không trần"
          value={daily}
          onChange={(v) => setDaily(typeof v === 'number' ? v : '')}
          min={0}
          decimalScale={2}
          w={170}
        />
        <NumberInput
          label="Trần tháng (USD)"
          placeholder="Không trần"
          value={monthly}
          onChange={(v) => setMonthly(typeof v === 'number' ? v : '')}
          min={0}
          decimalScale={2}
          w={170}
        />
        <Button
          disabled={!dirty || (daily !== '' && Number(daily) < 0) || (monthly !== '' && Number(monthly) < 0)}
          onClick={async () => {
            const res = await attempt(() =>
              saveWorkerCaps(worker.id, {
                daily_cap: daily === '' ? null : Number(daily),
                monthly_cap: monthly === '' ? null : Number(monthly),
              }),
            )
            if (res) notifyOk(res.restart_needed ? 'Đã lưu trần chi tiêu — cần khởi động lại gateway để áp dụng' : 'Đã lưu trần chi tiêu')
          }}
        >
          Lưu
        </Button>
      </Group>
    </Stack>
  )
}
