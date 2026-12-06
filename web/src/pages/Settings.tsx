// Trang Cài đặt — các khung theo spec demo đã duyệt (lưới 2 cột, trái Tài khoản +
// Giao diện + Hệ thống, phải Thông báo + Giới hạn & Chi phí):
//   (0) Giao diện — ngôn ngữ VI/EN + sáng/tối, chuyển từ panel trái vào đây
//       (Điểm 4, 03/12/2026); dùng đúng cơ chế i18n + color scheme Mantine
//       và khóa lưu trữ hiện có nên lựa chọn cũ của người dùng không mất.
//   (1) Tài khoản — đổi mật khẩu (3 ô + ô mã 2FA bắt buộc theo BE), TOTP 2FA
//       (đã bật: toggle + "Tạo bộ mới" như demo + "Đổi app xác thực" — nhập
//       lại mật khẩu + mã hiện tại (reauth của totpBegin) -> khóa mới ->
//       xác nhận bằng mã app mới; hủy gọi totpCancel xóa khóa chờ ở BE nên
//       app cũ giữ nguyên hiệu lực; tải lại trang giữa lúc chờ xác nhận thì
//       khối chờ hiện lại nhờ totp_rotation_pending của GET security —
//       không hiện lại khóa/otpauth (khóa chỉ hiện 1 lần lúc begin, muốn
//       xem lại thì hủy + begin lại qua reauth); chưa bật: luồng setup
//       đầy đủ, cùng khối chờ sau reload nếu setup đang dở),
//       các nơi đang đăng nhập + đăng xuất nơi khác (đưa lại 30/11, quyết định 5b)
//   (2) Thông báo — ntfy (máy chủ + topic) + 3 toggle dùng chung công tắc ntfy
//       (BE NotifyConfig không có bật/tắt riêng từng loại) + Lưu thông báo;
//       quản lý quy tắc cảnh báo giữ lại bên dưới (tính năng thật)
//   (3) Hệ thống — bảng demo (phiên bản git thật, gateway: trạng thái + cổng
//       thật; cơ sở dữ liệu: BE chưa có dữ liệu nên hiện "—", không bịa số),
//       khởi động lại gateway + kite-workflow-worker (đưa lại 30/11),
//       sao lưu cấu hình (tải file JSON), cập nhật Kite + dọn ổ đĩa (đưa lại 30/11)
//   (4) Giới hạn & Chi phí — khối toàn hệ (quyết P0-5 phương án (a) 30/11:
//       4 ô đặt chung + 2 thanh tiến độ + Lưu giới hạn) ở trên, editor theo
//       worker giữ nguyên ở dưới (không bỏ chức năng cũ)
// Mọi nút lưu đều toast xác nhận. Không có thanh cuộn riêng trong trang.
// Trạng thái tải lần đầu của mỗi thẻ là skeleton đúng hình dạng thẻ (Vòng 3,
// Việc 4) thay vòng quay; Giao diện + form mật khẩu không fetch nên hiện ngay.
// API xem web/src/pages/Settings.api.ts: endpoint thật + 1 contract BE chưa có
// (tắt 2FA — bị chặn bởi app.py, xem Settings.api.ts). Mã khôi phục: thống
// nhất 10 mã cả xác nhận TOTP lần đầu lẫn tái sinh (quyết Thuận 02/12); UI
// hiển thị đúng số API trả về, không hard-code số lượng.
// Chuỗi mới viết thẳng tiếng Việt trong file này (không sửa file i18n dùng
// chung — lane khác cùng worktree; wave 2 gom chuỗi vào i18n sau); chuỗi cũ
// dùng lại key i18n sẵn có.
import './Settings.css'
import {
  Alert,
  Box,
  Button,
  Card,
  Code,
  CopyButton,
  Divider,
  Group,
  NumberInput,
  PasswordInput,
  Progress,
  SegmentedControl,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Table,
  Text,
  TextInput,
  Title,
  useMantineColorScheme,
} from '@mantine/core'
import { memo, useEffect, useRef, useState, type CSSProperties, type Dispatch, type ReactNode, type SetStateAction } from 'react'
import { ConfirmButton, Empty, JsonView, Loading, Page } from '../components/common'
import { loadMe, useKite } from '../store'
import { ago, attempt, fmtTime, notifyError, notifyOk, useLoad, usd } from '../util'
import { getLanguage, useLanguage, useT, type DictKey } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { settingsDraftKey } from '../formDraft'
import { useFormDraft } from '../useFormDraft'
import {
  checkAlerts,
  createAlertRule,
  deleteAlertRule,
  downloadConfigBackup,
  getCleanupPlan,
  getLimits,
  getMonitor,
  getNotifications,
  getSecurity,
  getSettings,
  getUpdatePlan,
  getWorkersStatus,
  isConflict,
  listAlertRules,
  logoutOthers,
  regenerateRecoveryCodes,
  restartServices,
  runCleanup,
  runUpdate,
  saveWorkerCaps,
  totpBegin,
  totpCancel,
  totpConfirm,
  changePassword,
  updateLimits,
  updateNotifications,
  updateSystemLimits,
  type AlertMetric,
  type AlertRule,
  type MonitorData,
  type MonitorWorker,
  type UpdatePlan,
} from './Settings.api'

// Panel theo demo: nền card #1a1a21, viền #2a2a34; nút chính/toggle dùng
// accent demo #6c6ce5 (sửa theme toàn cục thuộc phạm vi khác — xem gap G6).
const PANEL_BG = '#1a1a21'
const PANEL_BORDER = '#2a2a34'
const ACCENT = '#6c6ce5'

/** Tiền demo (D-24): "$98,27" — $ + 2 chữ số thập phân; dấu thập phân theo ngôn ngữ. */
function money(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return `$${value.toLocaleString(getLanguage() === 'en' ? 'en-US' : 'vi-VN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

/** Trần tròn kiểu demo: "$150" (bỏ phần thập phân 00 thừa). */
function moneyCap(value: number | null | undefined): string {
  return money(value).replace(/[.,]00$/, '')
}

function Section({ title, sub, children }: { title: string; sub?: string; children: ReactNode }) {
  return (
    <Card withBorder bg={PANEL_BG} style={{ borderColor: PANEL_BORDER, borderRadius: 10, padding: '16px 18px' }}>
      <Title order={5} className="settings-section-title" mb={sub ? 2 : 'xs'}>
        {title}
      </Title>
      {sub ? (
        <Text size="sm" c="dimmed" mb="xs">
          {sub}
        </Text>
      ) : null}
      {children}
    </Card>
  )
}

type LoadState<T> = {
  data: T | undefined
  error: string | null
  loading: boolean
  reload: () => Promise<void>
  setData: Dispatch<SetStateAction<T | undefined>>
}
type LimitsData = Awaited<ReturnType<typeof getLimits>>

// ---------------------------------------------------------------- skeleton
// Trạng thái tải của từng thẻ (Vòng 3, Việc 4): thanh mờ shimmer thuần CSS
// đúng hình dạng nội dung thật thay vòng quay — cùng kỹ thuật với
// Chat/App (container role="status" + aria-label "Đang tải…", thanh trang
// trí aria-hidden; CSS ở Settings.css, tắt shimmer khi giảm chuyển động).
// Skeleton chỉ hiện ở lần nạp đầu (chưa có dữ liệu, chưa lỗi); lỗi vẫn hiện
// Alert như cũ, nạp lại giữ nội dung cũ thay vì nhấp nháy skeleton.
function SkelField({ labelWidth = '42%', desc = false }: { labelWidth?: string; desc?: boolean }) {
  return (
    <div className="settings-skel-fieldgroup" aria-hidden="true">
      <span className="settings-skel settings-skel-line" style={{ width: labelWidth }} />
      {desc ? <span className="settings-skel settings-skel-line-sm" style={{ width: '72%' }} /> : null}
      <span className="settings-skel settings-skel-field" />
    </div>
  )
}

function SkelLines({ widths, style }: { widths: string[]; style?: CSSProperties }) {
  const t = useT()
  return (
    <div className="settings-skel-col" role="status" aria-label={t('common.loading')} style={style}>
      {widths.map((w, i) => (
        <span key={i} className="settings-skel settings-skel-line" style={{ width: w }} aria-hidden="true" />
      ))}
    </div>
  )
}

/** Khối 2FA trong thẻ Tài khoản: hàng TOTP + toggle, ghi chú, hàng đổi app,
 * hàng mã khôi phục — đúng bố cục trạng thái đã bật (trạng thái của chủ máy). */
function TwoFactorSkeleton() {
  const t = useT()
  return (
    <div className="settings-skel-col" role="status" aria-label={t('common.loading')}>
      <div className="settings-skel-row settings-skel-row-top" aria-hidden="true">
        <div className="settings-skel-grow">
          <span className="settings-skel settings-skel-line" style={{ width: '52%' }} />
          <span className="settings-skel settings-skel-line-sm" style={{ width: '82%' }} />
          <span className="settings-skel settings-skel-line-sm" style={{ width: '64%' }} />
        </div>
        <span className="settings-skel settings-skel-switch" />
      </div>
      <span className="settings-skel settings-skel-line-sm" style={{ width: '88%' }} aria-hidden="true" />
      {[0, 1].map((i) => (
        <div key={i} className="settings-skel-row settings-skel-row-top" aria-hidden="true">
          <div className="settings-skel-grow">
            <span className="settings-skel settings-skel-line" style={{ width: i === 0 ? '46%' : '34%' }} />
            <span className="settings-skel settings-skel-line-sm" style={{ width: '78%' }} />
          </div>
          <span className="settings-skel settings-skel-btn" />
        </div>
      ))}
    </div>
  )
}

/** Phần cấu hình ntfy của thẻ Thông báo: 3 hàng toggle, ghi chú, ô ngưỡng
 * cảnh báo sớm, nút Lưu — ô máy chủ/topic là ô gõ tay nên giữ nguyên. */
function NotifyConfigSkeleton() {
  const t = useT()
  return (
    <div className="settings-skel-col" role="status" aria-label={t('common.loading')}>
      {['38%', '34%', '52%'].map((w) => (
        <div key={w} className="settings-skel-row" aria-hidden="true">
          <span className="settings-skel settings-skel-line" style={{ width: w }} />
          <span className="settings-skel settings-skel-switch" />
        </div>
      ))}
      <span className="settings-skel settings-skel-line-sm" style={{ width: '86%' }} aria-hidden="true" />
      <SkelField labelWidth="48%" desc />
      <div className="settings-skel-end" aria-hidden="true">
        <span className="settings-skel settings-skel-btn-primary" />
      </div>
    </div>
  )
}

/** Danh sách quy tắc cảnh báo: 2 hàng (worker + ngưỡng, nút xóa). */
function AlertRulesSkeleton() {
  const t = useT()
  return (
    <div role="status" aria-label={t('common.loading')}>
      {[0, 1].map((i) => (
        <div key={i} className="settings-skel-rulerow" aria-hidden="true">
          <div className="settings-skel-grow">
            <span className="settings-skel settings-skel-line" style={{ width: i === 0 ? '44%' : '38%' }} />
            <span className="settings-skel settings-skel-line-sm" style={{ width: '62%' }} />
          </div>
          <span className="settings-skel settings-skel-btn-sm" />
        </div>
      ))}
    </div>
  )
}

/** Bảng Hệ thống: hộp viền 3 hàng Phiên bản / Gateway / Cơ sở dữ liệu. */
function SystemTableSkeleton() {
  const t = useT()
  return (
    <div className="settings-skel-table" role="status" aria-label={t('common.loading')}>
      {[
        ['32%', '52%'],
        ['24%', '44%'],
        ['30%', '12%'],
      ].map(([label, value], i) => (
        <div key={i} className="settings-skel-tablerow" aria-hidden="true">
          <span className="settings-skel settings-skel-line" style={{ width: label }} />
          <span className="settings-skel settings-skel-line" style={{ width: value }} />
        </div>
      ))}
    </div>
  )
}

/** Khối giới hạn toàn hệ: lưới 4 ô + 2 thanh tiến độ + nút Lưu. */
function GlobalLimitsSkeleton() {
  const t = useT()
  return (
    <div className="settings-skel-col" role="status" aria-label={t('common.loading')}>
      <div className="settings-skel-grid2">
        <SkelField labelWidth="62%" />
        <SkelField labelWidth="66%" />
        <SkelField labelWidth="70%" />
        <SkelField labelWidth="74%" />
      </div>
      <div className="settings-skel-col" style={{ gap: 6 }} aria-hidden="true">
        <span className="settings-skel settings-skel-line" style={{ width: '58%' }} />
        <span className="settings-skel settings-skel-progress" />
        <span className="settings-skel settings-skel-line" style={{ width: '64%' }} />
        <span className="settings-skel settings-skel-progress" />
      </div>
      <div className="settings-skel-end" aria-hidden="true">
        <span className="settings-skel settings-skel-btn-primary" />
      </div>
    </div>
  )
}

/** Phần theo worker của thẻ Giới hạn & Chi phí: dòng tổng chi + 2 editor
 * trần (tên worker + mức chi, 2 ô trần + nút Lưu). */
function LimitsBodySkeleton() {
  const t = useT()
  return (
    <div className="settings-skel-col" role="status" aria-label={t('common.loading')}>
      <span className="settings-skel settings-skel-line" style={{ width: '68%' }} aria-hidden="true" />
      {[0, 1].map((i) => (
        <div key={i} className="settings-skel-col" aria-hidden="true">
          <div className="settings-skel-row">
            <span className="settings-skel settings-skel-line" style={{ width: '30%' }} />
            <span className="settings-skel settings-skel-line-sm" style={{ width: '42%' }} />
          </div>
          <div style={{ display: 'flex', gap: 10, alignItems: 'flex-end' }}>
            <div style={{ width: 170 }}>
              <SkelField labelWidth="72%" />
            </div>
            <div style={{ width: 170 }}>
              <SkelField labelWidth="76%" />
            </div>
            <span className="settings-skel settings-skel-btn-primary" style={{ width: 84 }} />
          </div>
        </div>
      ))}
    </div>
  )
}

export default function Settings() {
  const t = useT()
  // monitor + limits nạp một lần ở gốc trang rồi chia sẻ cho các section
  // (Việc 8, lane perf-fe): trước đây Notifications và Limits cùng gọi
  // /api/monitor, GlobalLimits và từng QuotaEditor cùng gọi
  // /api/settings/limits — 11 request lúc mở trang, nay còn 7.
  const monitor = useLoad(() => getMonitor(), [])
  const limits = useLoad(() => getLimits(), [])
  return (
    <Page title={t('settings.title')}>
      <div className="settings-page">
        <SimpleGrid cols={{ base: 1, lg: 2 }}>
          <Stack>
            <Account />
            <Appearance />
            <System />
          </Stack>
          <Stack>
            <Notifications monitor={monitor} />
            <Limits monitor={monitor} limits={limits} />
          </Stack>
        </SimpleGrid>
      </div>
    </Page>
  )
}

/** Nạp lười một khối nặng (Việc 8, lane perf-fe): chỉ bắt đầu fetch khi
 * khối sắp vào khung nhìn (IntersectionObserver, rootMargin 600px) hoặc
 * khi người dùng bấm nút của khối. Trước khi bắt đầu, khối chỉ hiện tiêu
 * đề + nút bấm (không fetch, không vòng quay) nên lần hiện đầu của trang
 * không bị kéo bởi endpoint chậm như /api/system/update. */
function useDeferredStart() {
  const [started, setStarted] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (started) return
    const el = ref.current
    let io: IntersectionObserver | null = null
    if (el && typeof IntersectionObserver !== 'undefined') {
      io = new IntersectionObserver(
        (entries) => {
          if (entries.some((e) => e.isIntersecting)) setStarted(true)
        },
        { rootMargin: '600px' },
      )
      io.observe(el)
    } else {
      // Không có IntersectionObserver (môi trường lạ): nạp ngay để không kẹt.
      setStarted(true)
    }
    return () => {
      io?.disconnect()
    }
  }, [started])
  return { started, ref, start: () => setStarted(true) }
}

// ---------------------------------------------------------------- (0) Giao diện
// Điểm 4 (03/12/2026): VI/EN + sáng/tối chuyển từ panel trái vào Cài đặt.
// Ngôn ngữ dùng useLanguage (lưu localStorage 'kite-language' như cũ), sáng/
// tối dùng color scheme Mantine (Mantine tự lưu lựa chọn như cũ) — đổi ở đây
// áp ngay toàn app, không mất lựa chọn đã lưu trước đó.
const Appearance = memo(function Appearance() {
  const t = useT()
  const { language, setLanguage } = useLanguage()
  const { colorScheme, setColorScheme } = useMantineColorScheme()
  return (
    <div className="settings-appearance">
      <Section title={t('settings.appearance.title')}>
        <Stack gap="xs">
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">{t('header.language')}</Text>
            <SegmentedControl
              size="xs"
              data={[
                { value: 'vi', label: 'VI' },
                { value: 'en', label: 'EN' },
              ]}
              value={language}
              onChange={(v) => setLanguage(v === 'en' ? 'en' : 'vi')}
              aria-label={t('header.language')}
            />
          </Group>
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">{t('header.toggle-theme')}</Text>
            <SegmentedControl
              size="xs"
              data={[
                { value: 'light', label: t('settings.appearance.light') },
                { value: 'dark', label: t('settings.appearance.dark') },
              ]}
              value={colorScheme === 'light' ? 'light' : 'dark'}
              onChange={(v) => setColorScheme(v === 'light' ? 'light' : 'dark')}
              aria-label={t('header.toggle-theme')}
            />
          </Group>
        </Stack>
      </Section>
    </div>
  )
})

// ---------------------------------------------------------------- (1) Tài khoản
const Account = memo(function Account() {
  const t = useT()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [again, setAgain] = useState('')
  const [code, setCode] = useState('')
  const me = useKite((s) => s.me)
  return (
    // Điểm 4 (03/12/2026): chỉ hiện đúng username từ /api/auth/me — Me không
    // có trường role nên không ghi thêm "chủ máy".
    <Section title={t('settings.account.title-plain')} sub={me?.username ? me.username : undefined}>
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
        <TextInput
          label={t('settings.account.code')}
          description={t('settings.account.code-desc')}
          value={code}
          onChange={(e) => setCode(e.currentTarget.value)}
          inputMode="numeric"
          maxLength={6}
          required
        />
        <Group justify="flex-end">
          <Button
            color={ACCENT}
            className="settings-btn-primary"
            disabled={!current || next.length < 12 || next !== again || code.length !== 6}
            title={!current || next.length < 12 || next !== again || code.length !== 6 ? t('settings.password.change-reason') : undefined}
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
})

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
          busyLabel={t('settings.sessions.logging-out')}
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
  // Mã khôi phục mới, BE chỉ trả đúng 1 lần: thống nhất 10 mã cả xác nhận
  // TOTP lần đầu lẫn tái sinh (nút dưới) — quyết Thuận 02/12, xem Settings.api.ts.
  // UI hiển thị đúng số API trả về, không hard-code số lượng; tắt khối này
  // là mất luôn, phải tái sinh hoặc đổi 2FA lần nữa mới có bộ mới.
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null)
  // Tái sinh mã / đổi 2FA đá mọi phiên khác (BE trả other_sessions_closed):
  // hiện thông báo ngắn khi có phiên bị đá, để chủ biết phiên cũ đã chết
  // chứ không chỉ mã cũ hết hiệu lực.
  const [otherSessionsClosed, setOtherSessionsClosed] = useState(0)
  // Trạng thái thật từ GET /api/settings/security: đã bật thì trình bày dạng
  // toggle + "Tạo bộ mới" như demo; chưa bật thì giữ luồng setup đầy đủ.
  // Toggle chỉ hiển thị (disabled): BE chưa có endpoint tắt 2FA, demo cũng
  // không có tác vụ tắt — xem Settings.api.ts (MISSING_BACKEND).
  const security = useLoad(() => getSecurity(), [])
  const [showRegen, setShowRegen] = useState(false)
  // Đổi app xác thực khi TOTP đang bật: mở form reauth (mật khẩu + mã hiện
  // tại, đúng cơ chế totpBegin/check_second_factor của BE — không đường
  // vòng), begin xong chuyển sang khối pending dùng chung với setup lần đầu.
  const [showRotate, setShowRotate] = useState(false)
  // Chống bấm đúp begin/confirm/cancel: hai begin song song ghi đè khóa chờ
  // của nhau, khóa hiện trên màn hình có thể không còn là khóa BE đang giữ.
  const [busy, setBusy] = useState(false)
  const enabled = security.data?.totp_enabled === true
  const codesLeft = security.data?.recovery_codes_left
  // Khóa chờ còn ở BE nhưng trang vừa tải lại (state local mất): BE chỉ trả
  // bool totp_rotation_pending, khóa không hiện lại (chỉ hiện 1 lần ở
  // begin) — khối chờ khôi phục chỉ có ô nhập mã app mới + xác nhận/hủy.
  // Khối khóa local (vừa begin trong phiên trang này) luôn thắng khối này.
  const serverPending = !pending && security.data?.totp_rotation_pending === true
  const confirmPending = async () => {
    setBusy(true)
    try {
      const res = await attempt(() => totpConfirm(confirmCode), t('settings.totp.confirmed'))
      if (res) {
        // [] rỗng coi như không có mã: không hiện khối "chỉ hiện lần này" trống.
        setRecoveryCodes(Array.isArray(res.recovery_codes) && res.recovery_codes.length ? res.recovery_codes : null)
        setOtherSessionsClosed(res.other_sessions_closed ?? 0)
        setPending(null)
        setConfirmCode('')
        // D-13: số "Còn N mã" phải tươi ngay, không đợi tải lại trang.
        security.reload()
        // Phiên khác đã bị đá: danh sách phiên phải tươi theo.
        loadMe()
      }
    } finally {
      setBusy(false)
    }
  }
  const cancelPending = async () => {
    // Hủy thật ở BE: xóa khóa chờ (totp_pending) để khóa vừa hiện không
    // còn xác nhận được nữa; khóa cũ chưa từng bị đụng tới nên app cũ vẫn
    // đăng nhập được như cũ. security.reload() để khối chờ sau reload
    // biến mất theo trạng thái BE, không theo state local.
    setBusy(true)
    try {
      await attempt(() => totpCancel(), enabled ? t('settings.totp.rotate-cancelled') : undefined)
      setPending(null)
      setConfirmCode('')
      security.reload()
    } finally {
      setBusy(false)
    }
  }
  // Ô mã app mới + xác nhận/hủy dùng chung cho khối khóa vừa begin (có
  // hiện khóa) và khối chờ khôi phục sau reload (không hiện khóa).
  const pendingActions = (
    <>
      <TextInput label={t('settings.totp.new-code')} value={confirmCode} onChange={(e) => setConfirmCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
      <Group>
        <Button disabled={busy || confirmCode.length !== 6} title={!busy && confirmCode.length !== 6 ? t('settings.confirm.code-reason') : undefined} aria-busy={busy} onClick={confirmPending}>
          {busy ? t('settings.totp.confirming') : t('settings.totp.confirm')}
        </Button>
        <Button variant="default" disabled={busy} onClick={cancelPending}>
          {t('common.cancel')}
        </Button>
      </Group>
    </>
  )
  return (
    <Stack gap="xs" mt="md">
      {recoveryCodes ? (
        <Box>
          <Text size="sm" fw={600}>
            {t('settings.totp.recovery-title')}
          </Text>
          <Text size="sm" c="dimmed" mb="xs">
            {t('settings.totp.recovery-note')}
          </Text>
          {otherSessionsClosed > 0 ? (
            <Text size="sm" mb="xs">
              {t('settings.totp.other-sessions-closed')}
            </Text>
          ) : null}
          <SimpleGrid cols={2} spacing="xs" className="settings-recovery-codes">
            {recoveryCodes.map((c) => (
              <Code key={c} className="settings-recovery-code">
                {c}
              </Code>
            ))}
          </SimpleGrid>
          <Group mt="sm">
            <CopyButton value={recoveryCodes.join('\n')}>
              {({ copied, copy }) => (
                <Button size="compact-xs" variant="light" onClick={copy}>
                  {copied ? t('settings.totp.copied') : t('settings.totp.recovery-copy-all')}
                </Button>
              )}
            </CopyButton>
            <Button
              size="compact-xs"
              variant="default"
              onClick={() => {
                setRecoveryCodes(null)
                setOtherSessionsClosed(0)
              }}
            >
              {t('settings.totp.recovery-saved')}
            </Button>
          </Group>
        </Box>
      ) : null}
      {pending ? (
        <Stack gap="xs">
          <Text size="sm">{t('settings.totp.add')}</Text>
          <Group gap="xs">
            <Code className="settings-totp-secret" style={{ fontSize: 14, wordBreak: 'break-all' }}>
              {pending.secret}
            </Code>
            <CopyButton value={pending.secret}>
              {({ copied, copy }) => (
                <Button size="compact-xs" variant="light" onClick={copy}>
                  {copied ? t('settings.totp.copied') : t('settings.totp.copy')}
                </Button>
              )}
            </CopyButton>
            <Button component="a" href={pending.uri} size="compact-xs" variant="light">
              {t('settings.totp.open-app')}
            </Button>
          </Group>
          {enabled ? (
            <Text size="xs" c="dimmed">
              {t('settings.totp.rotate-pending-note')}
            </Text>
          ) : null}
          {pendingActions}
        </Stack>
      ) : !security.data && !security.error ? (
        <TwoFactorSkeleton />
      ) : security.error && !security.data ? (
        <Loading error={security.error} onRetry={security.reload} />
      ) : enabled ? (
        <Stack gap="xs">
          <Group justify="space-between" align="flex-start" wrap="nowrap">
            <Stack gap={2} style={{ flex: 1 }}>
              <Text size="sm" fw={600}>
                {t('settings.totp.heading')}
              </Text>
              <Text size="xs" c="dimmed">
                {t('settings.totp.enabled-sub')}
              </Text>
            </Stack>
            <Switch checked disabled color={ACCENT} aria-label={t('settings.totp.enabled-aria')} />
          </Group>
          <Text size="xs" c="dimmed">
            {t('settings.totp.disable-note')}
          </Text>
          {serverPending ? (
            <Stack gap="xs" className="settings-totp-rotation-pending">
              <Text size="sm" fw={600}>
                {t('settings.totp.rotation-pending')}
              </Text>
              <Text size="xs" c="dimmed">
                {t('settings.totp.rotation-pending-key-note')}
              </Text>
              {pendingActions}
            </Stack>
          ) : (
            <>
          <Group justify="space-between" align="flex-start" wrap="nowrap">
            <Stack gap={2} style={{ flex: 1 }}>
              <Text size="sm" fw={600}>
                {t('settings.totp.rotate-title')}
              </Text>
              <Text size="xs" c="dimmed">
                {t('settings.totp.rotate-desc')}
              </Text>
            </Stack>
            <Button
              variant="default"
              className="settings-btn-secondary"
              onClick={() => {
                setShowRotate(true)
                setShowRegen(false)
                setPassword('')
                setCode('')
              }}
            >
              {t('settings.totp.rotate')}
            </Button>
          </Group>
          {showRotate ? (
            <Stack gap="xs">
              <PasswordInput label={t('settings.totp.password')} value={password} onChange={(e) => setPassword(e.currentTarget.value)} required />
              <TextInput label={t('settings.totp.current-code')} value={code} onChange={(e) => setCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
              <Group>
                <Button
                  color={ACCENT}
                  className="settings-btn-primary"
                  disabled={busy || !password || code.length !== 6}
                  title={!busy && (!password || code.length !== 6) ? t('settings.confirm.reason') : undefined}
                  aria-busy={busy}
                  onClick={async () => {
                    setBusy(true)
                    try {
                      const res = await attempt(() => totpBegin({ password, code }))
                      if (res) {
                        setPending(res)
                        setPassword('')
                        setCode('')
                        setShowRotate(false)
                      }
                    } finally {
                      setBusy(false)
                    }
                  }}
                >
                  {busy ? t('settings.totp.creating') : t('settings.totp.create')}
                </Button>
                <Button
                  variant="default"
                  disabled={busy}
                  onClick={() => {
                    setShowRotate(false)
                    setPassword('')
                    setCode('')
                  }}
                >
                  {t('common.cancel')}
                </Button>
              </Group>
              <Text size="xs" c="dimmed">
                {t('settings.totp.rotate-reauth-note')}
              </Text>
            </Stack>
          ) : null}
            </>
          )}
          <Group justify="space-between" align="flex-start" wrap="nowrap">
            <Stack gap={2} style={{ flex: 1 }}>
              <Text size="sm" fw={600}>
                {t('settings.totp.recovery-heading')}
              </Text>
              <Text size="xs" c="dimmed">
                {t('settings.totp.recovery-left', { n: codesLeft ?? '—' })}
              </Text>
            </Stack>
            <Button
              variant="default"
              className="settings-btn-secondary"
              onClick={() => {
                setShowRegen(true)
                setShowRotate(false)
              }}
            >
              {t('settings.totp.recovery-new-set')}
            </Button>
          </Group>
          {showRegen ? (
            <Stack gap="xs">
              <PasswordInput label={t('settings.totp.password')} value={password} onChange={(e) => setPassword(e.currentTarget.value)} required />
              <TextInput label={t('settings.totp.current-code')} value={code} onChange={(e) => setCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
              <Group>
                <Button
                  color={ACCENT}
                  className="settings-btn-primary"
                  disabled={!password || code.length !== 6}
                  title={!password || code.length !== 6 ? t('settings.confirm.reason') : undefined}
                  onClick={async () => {
                    const res = await attempt(() => regenerateRecoveryCodes({ password, code }))
                    if (res) {
                      notifyOk(t('settings.totp.regenerated', { n: res.count }))
                      setRecoveryCodes(res.recovery_codes)
                      setOtherSessionsClosed(res.other_sessions_closed ?? 0)
                      setPassword('')
                      setCode('')
                      setShowRegen(false)
                      // D-13: số "Còn N mã" phải tươi ngay, không đợi tải lại trang.
                      security.reload()
                      // Phiên khác đã bị đá: danh sách phiên phải tươi theo.
                      loadMe()
                    }
                  }}
                >
                  {t('settings.totp.regen-button')}
                </Button>
                <Button variant="default" onClick={() => setShowRegen(false)}>
                  {t('common.cancel')}
                </Button>
              </Group>
              <Text size="xs" c="dimmed">
                {t('settings.totp.regen-note')}
              </Text>
            </Stack>
          ) : null}
        </Stack>
      ) : (
        <Stack gap="xs">
          {serverPending ? (
            <Stack gap="xs" className="settings-totp-rotation-pending">
              <Text size="sm" fw={600}>
                {t('settings.totp.setup-pending')}
              </Text>
              <Text size="xs" c="dimmed">
                {t('settings.totp.setup-pending-key-note')}
              </Text>
              {pendingActions}
            </Stack>
          ) : (
            <>
          <Title order={6}>{t('settings.totp.title')}</Title>
          <PasswordInput label={t('settings.totp.password')} value={password} onChange={(e) => setPassword(e.currentTarget.value)} required />
          <TextInput label={t('settings.totp.current-code')} value={code} onChange={(e) => setCode(e.currentTarget.value)} maxLength={6} inputMode="numeric" required />
          <Group>
            <Button
              variant="light"
              disabled={!password || code.length !== 6}
                  title={!password || code.length !== 6 ? t('settings.confirm.reason') : undefined}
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
              color={ACCENT}
              className="settings-btn-primary"
              disabled={!password || code.length !== 6}
                  title={!password || code.length !== 6 ? t('settings.confirm.reason') : undefined}
              onClick={async () => {
                const res = await attempt(() => regenerateRecoveryCodes({ password, code }))
                if (res) {
                  notifyOk(t('settings.totp.regenerated', { n: res.count }))
                  setRecoveryCodes(res.recovery_codes)
                  setOtherSessionsClosed(res.other_sessions_closed ?? 0)
                  setPassword('')
                  setCode('')
                  // D-13: số "Còn N mã" phải tươi ngay, không đợi tải lại trang.
                  security.reload()
                  // Phiên khác đã bị đá: danh sách phiên phải tươi theo.
                  loadMe()
                }
              }}
            >
              {t('settings.totp.regen-button')}
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            {t('settings.totp.regen-note')}
          </Text>
            </>
          )}
          <Group justify="space-between" mt="xs">
            <Text size="sm">{t('settings.totp.disable-button')}</Text>
            <Button size="xs" variant="default" disabled title={t('settings.totp.disable-reason')}>
              {t('settings.totp.disable-button')}
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            {t('settings.totp.disable-reason')}
          </Text>
        </Stack>
      )}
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

const Notifications = memo(function Notifications({ monitor }: { monitor: LoadState<MonitorData> }) {
  const t = useT()
  const alerts = useLoad(() => listAlertRules(), [])
  const notifyCfg = useLoad(() => getNotifications(), [])
  // Bản nháp form (fix-draft-language): rời trang Cài đặt rồi quay lại là
  // còn nguyên giá trị đã nhập dở; lưu thành công mới xóa nháp. Nháp
  // thắng cấu hình server cho tới khi lưu (effect seed bên dưới).
  const notifyDraft = useFormDraft(settingsDraftKey('notify'), {
    server: '',
    topic: '',
    enabled: null as boolean | null,
    nearCapPct: '' as number | '',
  })
  const alertDraft = useFormDraft(settingsDraftKey('alert-rule'), {
    workerId: '',
    metric: 'cost_day_pct' as AlertMetric,
    threshold: '' as number | '',
  })
  const [workerId, setWorkerId] = useState(alertDraft.initial.workerId)
  const [metric, setMetric] = useState<AlertMetric>(alertDraft.initial.metric)
  const [threshold, setThreshold] = useState<number | ''>(alertDraft.initial.threshold)
  const [checking, setChecking] = useState(false)
  // 3 toggle demo dùng chung một công tắc ntfy của máy chủ: NotifyConfig chỉ
  // có enabled + near_cap_pct, không có bật/tắt riêng từng loại — bật/tắt
  // một toggle là bật/tắt cả ba (xem ghi chú dưới các toggle).
  const [server, setServer] = useState(notifyDraft.initial.server)
  const [topic, setTopic] = useState(notifyDraft.initial.topic)
  const [enabled, setEnabled] = useState<boolean | null>(notifyDraft.initial.enabled)
  const [nearCapPct, setNearCapPct] = useState<number | ''>(notifyDraft.initial.nearCapPct)
  const notifySeeded = useRef(notifyDraft.hasDraft)
  const saveNotifyDraft = notifyDraft.save
  const saveAlertDraft = alertDraft.save
  useEffect(() => {
    if (notifySeeded.current) return
    if (notifyCfg.data) {
      notifySeeded.current = true
      setNearCapPct(notifyCfg.data.near_cap_pct)
      setEnabled(notifyCfg.data.enabled)
    } else if (notifyCfg.error) {
      // Tải lỗi: không seed được từ server nhưng vẫn ghi nháp phần đã gõ.
      notifySeeded.current = true
    }
  }, [notifyCfg.data, notifyCfg.error])
  useEffect(() => {
    if (notifySeeded.current) saveNotifyDraft({ server, topic, enabled, nearCapPct })
  }, [server, topic, enabled, nearCapPct, saveNotifyDraft])
  useEffect(() => {
    saveAlertDraft({ workerId, metric, threshold })
  }, [workerId, metric, threshold, saveAlertDraft])
  const workers = monitor.data?.workers ?? []
  const rules = alerts.data?.rules ?? []
  const workerLabel = (id: string) => workers.find((w) => w.id === id)?.label || id
  const metricLabel = (m: string) => (METRIC_KEYS[m as AlertMetric] ? t(METRIC_KEYS[m as AlertMetric]) : m)
  const saved = notifyCfg.data
  // Lần nạp đầu chưa có cấu hình: skeleton thay 3 toggle + ô ngưỡng + nút
  // Lưu (toggle đang tắt giả vì enabled còn null); lỗi giữ Alert + form tắt.
  const notifyLoading = !notifyCfg.data && !notifyCfg.error
  const urlTouched = server.trim() !== '' || topic.trim() !== ''
  const dirty =
    saved !== undefined &&
    enabled !== null &&
    (enabled !== saved.enabled || Number(nearCapPct) !== saved.near_cap_pct || urlTouched)
  const save = async () => {
    if (!saved || enabled === null) return
    const s = server.trim()
    const tp = topic.trim()
    if ((s === '') !== (tp === '')) {
      notifyError(new Error(t('settings.ntfy.fill-both')))
      return
    }
    const url = s && tp ? `${s.replace(/\/+$/, '')}/${tp.replace(/^\/+/, '')}` : undefined
    const res = await attempt(
      () =>
        updateNotifications({
          enabled,
          url,
          near_cap_pct: nearCapPct === '' ? undefined : Number(nearCapPct),
        }),
      t('settings.ntfy.saved'),
    )
    if (res) {
      notifyDraft.clear()
      setServer('')
      setTopic('')
      notifyCfg.reload()
    }
  }
  return (
    <Section title={t('settings.ntfy.title')} sub={t('settings.ntfy.sub')}>
      <Stack gap="xs">
        {notifyCfg.error ? (
          <Alert color="red" title={t('settings.ntfy.load-error')}>
            {notifyCfg.error}
            <div style={{ marginTop: 8 }}>
              <Button size="xs" variant="default" onClick={notifyCfg.reload}>
                {t('common.retry')}
              </Button>
            </div>
          </Alert>
        ) : null}
        <TextInput label={t('settings.ntfy.server')} placeholder="https://ntfy.sh" value={server} onChange={(e) => setServer(e.currentTarget.value)} />
        <TextInput label="Topic" placeholder="kite-..." value={topic} onChange={(e) => setTopic(e.currentTarget.value)} />
        <Text size="xs" c="dimmed">
          {t('settings.ntfy.topic-storage-note')}
        </Text>
        {notifyLoading ? (
          <NotifyConfigSkeleton />
        ) : (
          <>
            {[t('settings.ntfy.event-task'), t('settings.ntfy.event-approval'), t('settings.ntfy.event-cost')].map((label) => (
              <Group key={label} justify="space-between" wrap="nowrap">
                <Text size="sm">{label}</Text>
                <Switch
                  checked={enabled ?? false}
                  disabled={enabled === null}
                  color={ACCENT}
                  onChange={(e) => setEnabled(e.currentTarget.checked)}
                  aria-label={label}
                />
              </Group>
            ))}
            <Text size="xs" c="dimmed">
              {t('settings.ntfy.shared-switch')}
            </Text>
            <NumberInput
              label={t('settings.ntfy.threshold')}
              description={enabled === true ? t('settings.ntfy.threshold-desc-on') : t('settings.ntfy.threshold-desc-off')}
              value={nearCapPct}
              onChange={(v) => setNearCapPct(typeof v === 'number' ? v : '')}
              min={0}
              max={100}
              hideControls
              required
              disabled={enabled !== true}
            />
            <Group justify="flex-end">
              <Button color={ACCENT} className="settings-btn-primary" disabled={!dirty || nearCapPct === ''} title={!dirty ? t('settings.save.no-changes') : nearCapPct === '' ? t('settings.ntfy.threshold-reason') : undefined} onClick={save}>
                {t('settings.ntfy.save')}
              </Button>
            </Group>
          </>
        )}
      </Stack>
      <Divider my="md" />
      <Title order={6}>{t('settings.alerts.title')}</Title>
      <Text size="xs" c="dimmed">
        {t('settings.alerts.default-note')}
      </Text>
      {!alerts.data && !alerts.error ? (
        <AlertRulesSkeleton />
      ) : alerts.error && !alerts.data ? (
        <Loading error={alerts.error} onRetry={alerts.reload} />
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
          // Monitor chưa nạp xong thì chưa kết luận "chưa có worker".
          placeholder={workers.length || !monitor.data ? undefined : t('monitor.alerts.workers-empty')}
          data={workers.map((w) => ({ value: w.id, label: w.label || w.id }))}
          value={workerId || null}
          onChange={(v) => setWorkerId(v ?? '')}
          required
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
          hideControls
          required
        />
        <Group>
          <Button
            color={ACCENT}
            className="settings-btn-primary"
            disabled={!workerId || threshold === '' || threshold < 0}
            title={!workerId || threshold === '' || threshold < 0 ? t('monitor.alerts.save-reason') : undefined}
            onClick={async () => {
              const res = await attempt(
                () => createAlertRule({ worker_id: workerId, metric, threshold: Number(threshold) }),
                t('monitor.alerts.saved'),
              )
              if (res) {
                alertDraft.clear()
                setThreshold('')
                alerts.reload()
              }
            }}
          >
            {t('monitor.alerts.save')}
          </Button>
          <Button
            variant="default"
            disabled={checking}
            aria-busy={checking}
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
})

// ---------------------------------------------------------------- (3) Hệ thống
const System = memo(function System() {
  const t = useT()
  const settings = useLoad(() => getSettings(), [])
  const workers = useLoad(() => getWorkersStatus(), [])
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
  // Bảng demo: phiên bản thật từ BE là commit git (không có số phát hành
  // 1.4.2 hay kênh stable trong BE); gateway: trạng thái thật từ
  // GET /api/workers + cổng thật từ config (mặc định deploy 8787 — 8317
  // trong demo là cổng sidecar CLIProxyAPI, không phải cổng gateway);
  // cơ sở dữ liệu: BE chưa có endpoint cho phiên bản Postgres/giờ sao lưu
  // nên hiện "—", không bịa số.
  const versionText = s?.version
    ? [s.version.commit?.slice(0, 7), s.version.subject].filter(Boolean).join(' · ')
    : ''
  const gatewayPort = s?.gateway?.port
  const gatewayText =
    gatewayPort == null
      ? '—'
      : workers.data?.gateway_up === true
        ? t('settings.system.gateway-running', { port: gatewayPort })
        : workers.data?.gateway_up === false
          ? t('settings.system.gateway-stopped', { port: gatewayPort })
          : t('settings.system.gateway-port', { port: gatewayPort })
  return (
    <Section title={t('settings.system.title')} sub={t('settings.system.sub')}>
      {!s ? (
        settings.error ? (
          <Loading error={settings.error} onRetry={settings.reload} />
        ) : (
          <SystemTableSkeleton />
        )
      ) : (
        <Box style={{ border: `1px solid ${PANEL_BORDER}`, borderRadius: 10, overflow: 'hidden' }}>
          <Table>
            <Table.Tbody>
              <Table.Tr>
                <Table.Td>
                  <Text size="sm" c="dimmed">
                    {t('settings.system.version')}
                  </Text>
                </Table.Td>
                <Table.Td style={{ textAlign: 'right' }}>
                  <Text size="sm" fw={600} lineClamp={1}>
                    {versionText || '—'}
                  </Text>
                </Table.Td>
              </Table.Tr>
              <Table.Tr>
                <Table.Td>
                  <Text size="sm" c="dimmed">
                    Gateway
                  </Text>
                </Table.Td>
                <Table.Td style={{ textAlign: 'right' }}>
                  {!workers.data && !workers.error ? (
                    // Trạng thái gateway chưa về: thanh mờ thay chữ "Cổng …"
                    // thiếu trạng thái chạy/dừng.
                    <span className="settings-skel settings-skel-line" style={{ width: 150, marginLeft: 'auto' }} aria-hidden="true" />
                  ) : (
                    <Text size="sm" fw={600}>
                      {gatewayText}
                    </Text>
                  )}
                </Table.Td>
              </Table.Tr>
              <Table.Tr>
                <Table.Td>
                  <Text size="sm" c="dimmed">
                    {t('settings.system.database')}
                  </Text>
                </Table.Td>
                <Table.Td style={{ textAlign: 'right' }}>
                  <Text size="sm" fw={600}>
                    —
                  </Text>
                </Table.Td>
              </Table.Tr>
            </Table.Tbody>
          </Table>
        </Box>
      )}
      {conflict ? (
        <Alert color="yellow" title={t('settings.restart.tasks-running')} mb="xs">
          <Text size="sm" mb="xs">
            {translateBeError(conflict.message)}
          </Text>
          <ConfirmButton
            size="xs"
            color="red"
            label={busy ? t('settings.restart.restarting') : t('settings.restart.force-label', { services: conflict.services.join(', ') })}
            title={t('settings.restart.force-title', { services: conflict.services.join(', ') })}
            message={t('settings.restart.force-message')}
            confirmLabel={t('settings.restart.force-confirm')}
            busyLabel={t('settings.restart.restarting')}
            loading={busy}
            onConfirm={() => restart(conflict.services, true)}
          />
        </Alert>
      ) : null}
      <Group mt="md">
        <ConfirmButton
          variant="default"
          className="settings-btn-secondary"
          label={busy ? t('settings.restart.restarting') : t('settings.restart.gateway-button')}
          title={t('settings.restart.gateway-title')}
          message={t('settings.restart.gateway-message')}
          confirmLabel={t('settings.restart.confirm')}
          busyLabel={t('settings.restart.restarting')}
          loading={busy}
          onConfirm={() => restart(['kite-gateway'], false)}
        />
        <Button
          variant="default"
          className="settings-btn-secondary"
          onClick={async () => {
            const res = await attempt(() => downloadConfigBackup())
            if (res) notifyOk(t('settings.backup.done', { n: res.workers }))
          }}
        >
          {t('settings.backup.button')}
        </Button>
        <ConfirmButton
          variant="default"
          className="settings-btn-secondary"
          label={busy ? t('settings.restart.restarting') : t('settings.restart.workflow-button')}
          title={t('settings.restart.workflow-title')}
          message={t('settings.restart.workflow-message')}
          confirmLabel={t('settings.restart.confirm')}
          busyLabel={t('settings.restart.restarting')}
          loading={busy}
          onConfirm={() => restart(['kite-workflow-worker'], false)}
        />
      </Group>
      <Text size="xs" c="dimmed" mt="xs">
        {t('settings.backup.file-note')}
      </Text>
      <Update />
      <Cleanup />
    </Section>
  )
})

// Cập nhật Kite (đưa lại 30/11, quyết định 5b): GET /api/system/update xem
// trước có gì mới, POST /api/system/update để chạy. Hành vi giữ như trang cũ:
// deploy compose thì kite-stack kéo image mới (poll trạng thái mỗi 5s);
// deploy thường thì kéo code + chạy test, lỗi thì quay về bản cũ.
function Update() {
  const t = useT()
  // Nạp lười: /api/system/update là endpoint chậm nhất của trang — chỉ gọi
  // khi khối sắp vào khung nhìn hoặc khi bấm Kiểm tra (perf-fe). Lần nạp
  // đầu dùng cache BE (600s); bấm Kiểm tra ép fetch mới (?refresh=1).
  const { started, ref, start } = useDeferredStart()
  const [refreshTick, setRefreshTick] = useState(0)
  const plan = useLoad(
    () => (started ? getUpdatePlan(refreshTick > 0) : Promise.resolve(null)),
    [started, refreshTick],
  )
  const [result, setResult] = useState<Record<string, any> | null>(null)
  const p = plan.data
  return (
    <div ref={ref}>
      <Group justify="space-between" mt="md">
        <Title order={6}>{t('settings.update.title')}</Title>
        <Button
          size="xs"
          variant="subtle"
          onClick={() => {
            setRefreshTick((v) => v + 1)
            if (!started) start()
          }}
        >
          {t('settings.update.check')}
        </Button>
      </Group>
      {!started ? null : !p ? (
        plan.error ? (
          <Loading error={plan.error} onRetry={plan.reload} />
        ) : (
          <SkelLines widths={['72%', '46%']} style={{ marginTop: 10 }} />
        )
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
              color={ACCENT}
              className="settings-btn-primary"
              label={t('settings.update.button')}
              title={t('settings.update.title-confirm')}
              message={t('settings.update.message')}
              confirmLabel={t('settings.update.button')}
              busyLabel={t('settings.update.updating')}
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
    </div>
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
          {last.message ? ` — ${translateBeError(last.message)}` : ''}
        </Alert>
      ) : null}
      <Group>
        <ConfirmButton
          color={ACCENT}
          className="settings-btn-primary"
          label={t('settings.update.update-now')}
          title={t('settings.update.title-confirm')}
          message={t('settings.update.stack-message')}
          confirmLabel={t('settings.update.button')}
          busyLabel={t('settings.update.updating')}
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
  // Bản nháp số ngày dọn dở (fix-draft-language).
  const cleanupDraft = useFormDraft(settingsDraftKey('cleanup'), { days: 7 })
  const [days, setDays] = useState<number>(cleanupDraft.initial.days)
  const saveCleanupDraft = cleanupDraft.save
  useEffect(() => {
    saveCleanupDraft({ days })
  }, [days, saveCleanupDraft])
  // Nạp lười như khối Cập nhật: xem trước dọn ổ đĩa chỉ gọi khi khối sắp
  // vào khung nhìn / sau 800ms; ô số ngày + nút Dọn hiện ngay (perf-fe).
  const { started, ref } = useDeferredStart()
  const plan = useLoad(() => (started ? getCleanupPlan(days) : Promise.resolve(null)), [days, started])
  return (
    <div ref={ref}>
      <Title order={6} mt="md">
        {t('settings.cleanup.title')}
      </Title>
      <Group align="flex-end" gap="xs">
        <NumberInput label={t('settings.cleanup.older')} value={days} onChange={(v) => setDays(Number(v) || 7)} min={1} max={365} hideControls w={140} />
        <ConfirmButton
          variant="light"
          color="red"
          label={t('settings.cleanup.button')}
          title={t('settings.cleanup.title-confirm')}
          message={t('settings.cleanup.message')}
          confirmLabel={t('settings.cleanup.button')}
          busyLabel={t('settings.cleanup.cleaning')}
          onConfirm={async () => {
            await attempt(() => runCleanup(days), t('settings.cleanup.done'))
            plan.reload()
          }}
        />
      </Group>
      {!started ? null : plan.data ? (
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
      ) : plan.error ? (
        <Loading error={plan.error} onRetry={plan.reload} />
      ) : (
        <SkelLines widths={['66%', '42%']} style={{ marginTop: 12 }} />
      )}
    </div>
  )
}

// ---------------------------------------------------------------- (4) Giới hạn & Chi phí
// Khối giới hạn toàn hệ (demo 10.9, quyết P0-5 phương án (a) 30/11): 4 ô đọc/
// ghi thẳng khối `system` của GET/PUT /api/settings/limits (lưu riêng trong
// settings-limits.json, merge theo trường; null = xóa trần, warn về 80%).
// Ô "Cảnh báo khi đạt" là `system.warn_pct` — độc lập với `near_cap_pct` của
// Thông báo (ngưỡng % trần relay theo worker), không tự đồng bộ. Ô trống =
// xóa trần đã lưu (khi lưu).
function GlobalLimits({ limits }: { limits: LoadState<LimitsData> }) {
  const t = useT()
  // Khối giới hạn toàn hệ của demo (gap 10.9 / P0-5(a)) — đọc/ghi thẳng khối
  // `system` của GET/PUT /api/settings/limits (lưu trong settings-limits.json,
  // merge theo trường; null = xóa trần). Không còn gán trần chung qua từng
  // worker relay/Kaggle như bản tạm trước — BE đã có API thật cho việc này.
  // Thanh tiến độ lấy từ `progress` cùng endpoint (chi tháng từ SpendLedger,
  // giờ Kaggle từ journal gateway 7 ngày qua). Gateway CHƯA áp dụng trần toàn
  // hệ — trần theo worker bên dưới vẫn là trần đang bắt buộc.
  // `limits` nạp một lần ở gốc trang Settings rồi chia sẻ (perf-fe).
  // Bản nháp form (fix-draft-language): có nháp thì nháp thắng giá trị
  // server (filled khởi tạo theo nháp); lưu thành công mới xóa.
  const limitsDraft = useFormDraft(settingsDraftKey('limits'), {
    daily: '' as number | '',
    monthly: '' as number | '',
    quota: '' as number | '',
    warnPct: '' as number | '',
  })
  const [daily, setDaily] = useState<number | ''>(limitsDraft.initial.daily)
  const [monthly, setMonthly] = useState<number | ''>(limitsDraft.initial.monthly)
  const [quota, setQuota] = useState<number | ''>(limitsDraft.initial.quota)
  const [warnPct, setWarnPct] = useState<number | ''>(limitsDraft.initial.warnPct)
  const system = limits.data?.system
  const progress = limits.data?.progress
  const loading = limits.loading
  // Lần nạp đầu: skeleton thay 4 ô + thanh tiến độ (tránh hiện "$0,00 ·
  // chưa đặt trần" giả trước khi dữ liệu về); lỗi giữ Alert + ô tắt.
  const limitsLoading = !limits.data && !limits.error
  const filled = useRef(limitsDraft.hasDraft)
  const saveLimitsDraft = limitsDraft.save
  useEffect(() => {
    if (filled.current || loading) return
    if (!system) {
      // Tải lỗi: không seed được từ server nhưng vẫn ghi nháp phần đã gõ.
      if (limits.error) filled.current = true
      return
    }
    filled.current = true
    setDaily(system.daily_usd ?? '')
    setMonthly(system.monthly_usd ?? '')
    setQuota(system.kaggle_quota_hours ?? '')
    setWarnPct(system.warn_pct)
  }, [loading, system, limits.error])
  useEffect(() => {
    if (filled.current) saveLimitsDraft({ daily, monthly, quota, warnPct })
  }, [daily, monthly, quota, warnPct, saveLimitsDraft])
  const capValue = (field: number | ''): number | null => (field === '' ? null : Number(field))
  const dirty =
    system !== undefined &&
    (capValue(daily) !== (system?.daily_usd ?? null) ||
      capValue(monthly) !== (system?.monthly_usd ?? null) ||
      capValue(quota) !== (system?.kaggle_quota_hours ?? null) ||
      (warnPct !== '' && Number(warnPct) !== system?.warn_pct))
  const invalid =
    (daily !== '' && Number(daily) < 0) ||
    (monthly !== '' && Number(monthly) < 0) ||
    (quota !== '' && (Number(quota) <= 0 || Number(quota) > 168)) ||
    (warnPct !== '' && (Number(warnPct) < 0 || Number(warnPct) > 100))
  const monthSpend = progress?.spend_month_usd ?? 0
  const monthCap = progress?.monthly_cap_usd ?? null
  const kaggleUsedHours = progress?.kaggle_used_hours ?? 0
  const quotaCap = progress?.kaggle_quota_hours ?? null
  const fmtHours = (h: number) => String(Math.round(h * 10) / 10)
  const saveGlobal = async () => {
    if (!system) return
    const patch: { daily_usd?: number | null; monthly_usd?: number | null; kaggle_quota_hours?: number | null; warn_pct?: number } = {}
    const capPatch = (field: number | '', saved: number | null): number | null | undefined =>
      field === '' ? (saved === null ? undefined : null) : Number(field) === saved ? undefined : Number(field)
    const d = capPatch(daily, system.daily_usd)
    if (d !== undefined) patch.daily_usd = d
    const m = capPatch(monthly, system.monthly_usd)
    if (m !== undefined) patch.monthly_usd = m
    const q = capPatch(quota, system.kaggle_quota_hours)
    if (q !== undefined) patch.kaggle_quota_hours = q
    if (warnPct !== '' && Number(warnPct) !== system.warn_pct) patch.warn_pct = Number(warnPct)
    if (!Object.keys(patch).length) return
    const res = await attempt(() => updateSystemLimits(patch), t('settings.limits.saved-system'))
    if (res) {
      limitsDraft.clear()
      setDaily(res.system.daily_usd ?? '')
      setMonthly(res.system.monthly_usd ?? '')
      setQuota(res.system.kaggle_quota_hours ?? '')
      setWarnPct(res.system.warn_pct)
      limits.reload()
    }
  }
  return (
    <>
      {limits.error ? (
        <Alert color="red" title={t('settings.limits.load-error')}>
          {limits.error}
          <div style={{ marginTop: 8 }}>
            <Button size="xs" variant="default" onClick={limits.reload}>
              {t('common.retry')}
            </Button>
          </div>
        </Alert>
      ) : null}
      {limitsLoading ? (
        <GlobalLimitsSkeleton />
      ) : (
        <>
          <SimpleGrid cols={2} spacing="xs">
            <NumberInput
              label={t('settings.limits.daily')}
              placeholder={t('settings.limits.unset')}
              value={daily}
              onChange={(v) => setDaily(typeof v === 'number' ? v : '')}
              min={0}
              decimalScale={2}
              hideControls
              disabled={loading || limits.error != null}
            />
            <NumberInput
              label={t('settings.limits.monthly')}
              placeholder={t('settings.limits.unset')}
              value={monthly}
              onChange={(v) => setMonthly(typeof v === 'number' ? v : '')}
              min={0}
              decimalScale={2}
              hideControls
              disabled={loading || limits.error != null}
            />
            <NumberInput
              label={t('settings.limits.quota')}
              placeholder={t('settings.limits.unset')}
              value={quota}
              onChange={(v) => setQuota(typeof v === 'number' ? v : '')}
              min={0}
              max={168}
              decimalScale={2}
              hideControls
              disabled={loading || limits.error != null}
            />
            <NumberInput
              label={t('settings.limits.warn')}
              placeholder="80"
              value={warnPct}
              onChange={(v) => setWarnPct(typeof v === 'number' ? v : '')}
              min={0}
              max={100}
              hideControls
              disabled={loading || limits.error != null}
            />
          </SimpleGrid>
          <Stack gap={4} mt="sm">
            <Text size="sm">
              {t('settings.limits.month-spend-label')} <b>{money(monthSpend)}</b>
              {monthCap ? ` / ${moneyCap(monthCap)}` : t('settings.limits.no-cap-suffix')}
            </Text>
            {monthCap ? <Progress value={progress?.spend_month_pct ?? 0} color={ACCENT} size={10} /> : null}
            <Text size="sm">
              {t('settings.limits.kaggle-week-label')} <b>{fmtHours(kaggleUsedHours)}</b>
              {quotaCap ? t('settings.limits.quota-cap-suffix', { cap: fmtHours(quotaCap) }) : t('settings.limits.no-cap-suffix')}
            </Text>
            {quotaCap ? <Progress value={progress?.kaggle_pct_used ?? 0} color={ACCENT} size={10} /> : null}
            {progress?.at_warn ? (
              <Text size="sm" c="red">
                {t('settings.limits.at-warn', { pct: progress.warn_pct })}
              </Text>
            ) : null}
          </Stack>
          <Group justify="flex-end" mt="sm">
            <Button color={ACCENT} className="settings-btn-primary" disabled={loading || !dirty || invalid} title={!dirty ? t('settings.save.no-changes') : invalid ? t('settings.save.invalid') : undefined} onClick={saveGlobal}>
              {t('settings.limits.save')}
            </Button>
          </Group>
        </>
      )}
      <Text size="xs" c="dimmed" mt="xs">
        {t('settings.limits.system-note')}
      </Text>
      {system?.corrupt ? (
        <Text size="xs" c="red" mt="xs">
          {t('settings.limits.corrupt')}
        </Text>
      ) : null}
      <Divider my="md" />
    </>
  )
}

const Limits = memo(function Limits({ monitor, limits }: { monitor: LoadState<MonitorData>; limits: LoadState<LimitsData> }) {
  const t = useT()
  const workers = monitor.data?.workers ?? []
  const relayWorkers = workers.filter((w) => w.relay)
  const kaggleWorkers = workers.filter((w) => w.type === 'kaggle')
  return (
    <Section title={t('settings.limits.title')} sub={t('settings.limits.sub')}>
      <GlobalLimits limits={limits} />
      {!monitor.data ? (
        monitor.error ? (
          <Loading error={monitor.error} onRetry={monitor.reload} />
        ) : (
          <LimitsBodySkeleton />
        )
      ) : (
        <>
          <Text size="sm" c="dimmed">
            {t('settings.limits.spent-line', { today: usd(monitor.data.totals?.today_usd ?? 0), month: usd(monitor.data.totals?.month_usd ?? 0) })}
          </Text>
          {relayWorkers.length ? (
            <Stack gap="md" mt="sm">
              {relayWorkers.map((w) => (
                <CapsEditor key={w.id} worker={w} />
              ))}
            </Stack>
          ) : (
            <Empty>{t('settings.limits.no-relay')}</Empty>
          )}
          {kaggleWorkers.length ? (
            <>
              <Title order={6} mt="md">
                Quota Kaggle
              </Title>
              <Stack gap="xs" mt="xs">
                {kaggleWorkers.map((w) => (
                  <QuotaEditor key={w.id} worker={w} limits={limits} />
                ))}
              </Stack>
              <Text size="xs" c="dimmed" mt="xs">
                {t('settings.limits.quota-note')}
              </Text>
            </>
          ) : null}
        </>
      )}
    </Section>
  )
})

function QuotaEditor({ worker, limits }: { worker: MonitorWorker; limits: LoadState<LimitsData> }) {
  const t = useT()
  const row = limits.data?.providers.find((p) => p.id === worker.id)
  // Bản nháp trần quota đang sửa dở (fix-draft-language).
  const quotaDraft = useFormDraft(settingsDraftKey('quota', worker.id), { hours: '' as number | '' })
  const [hours, setHours] = useState<number | ''>(quotaDraft.initial.hours)
  const saveQuotaDraft = quotaDraft.save
  useEffect(() => {
    saveQuotaDraft({ hours })
  }, [hours, saveQuotaDraft])
  // limits nay dùng chung cả trang: lần nạp lại limits (vd sau khi lưu
  // giới hạn toàn hệ) không được ghi đè số giờ đang gõ dở ở đây — chỉ đồng
  // bộ khi ô đang trống hoặc đang khớp giá trị đã lưu trước đó.
  const lastRowValue = useRef<number | null | undefined>(undefined)
  useEffect(() => {
    const value = row?.kaggle_quota_hours
    if (value != null && (hours === '' || Number(hours) === lastRowValue.current)) setHours(value)
    lastRowValue.current = value
  }, [row?.kaggle_quota_hours, hours])
  return (
    <Stack gap="xs">
      <Group justify="space-between">
        <Text size="sm">{worker.label || worker.id}</Text>
        <Text size="sm">
          {worker.kaggle?.pct_used != null ? `${worker.kaggle.pct_used.toFixed(1)}%` : '—'}
        </Text>
      </Group>
      <Text size="xs" c="dimmed">
        {t('settings.quota.used', { used: Math.round(worker.kaggle?.used_gpu_seconds ?? 0), total: worker.kaggle?.quota_gpu_seconds ?? 0 })}
        {worker.kaggle?.remaining_gpu_seconds != null ? t('settings.quota.remaining', { n: Math.round(worker.kaggle.remaining_gpu_seconds) }) : ''}
      </Text>
      <Group gap="xs" align="flex-end">
        <NumberInput
          label={t('settings.quota.cap-label')}
          placeholder={t('settings.limits.no-cap')}
          value={hours}
          onChange={(v) => setHours(typeof v === 'number' ? v : '')}
          min={0}
          max={168}
          decimalScale={2}
          hideControls
          w={170}
        />
        <Button
          color={ACCENT}
          className="settings-btn-primary"
          disabled={hours === '' || Number(hours) <= 0 || Number(hours) > 168 || Number(hours) === row?.kaggle_quota_hours}
          title={hours === '' || Number(hours) <= 0 || Number(hours) > 168 || Number(hours) === row?.kaggle_quota_hours ? t('settings.quota.save-reason') : undefined}
          onClick={async () => {
            const res = await attempt(() => updateLimits([{ id: worker.id, kaggle_quota_hours: Number(hours) }]))
            if (res) {
              quotaDraft.clear()
              notifyOk(t('settings.quota.saved'))
            }
          }}
        >
          {t('settings.save')}
        </Button>
      </Group>
    </Stack>
  )
}

function CapsEditor({ worker }: { worker: MonitorWorker }) {
  const t = useT()
  const caps = worker.relay?.caps
  // Bản nháp trần đang sửa dở (fix-draft-language): nháp thắng caps
  // server; đồng bộ từ server chỉ khi ô chưa bị sửa dở (đang khớp mốc
  // server lần trước), lưu thành công mới xóa nháp.
  const capsDraft = useFormDraft(settingsDraftKey('caps', worker.id), {
    daily: (caps?.daily_usd ?? '') as number | '',
    monthly: (caps?.monthly_usd ?? '') as number | '',
  })
  const [daily, setDaily] = useState<number | ''>(capsDraft.initial.daily)
  const [monthly, setMonthly] = useState<number | ''>(capsDraft.initial.monthly)
  const lastCaps = useRef<{ daily: number | null; monthly: number | null }>({
    daily: caps?.daily_usd ?? null,
    monthly: caps?.monthly_usd ?? null,
  })
  const saveCapsDraft = capsDraft.save
  useEffect(() => {
    const nextDaily = caps?.daily_usd ?? null
    const nextMonthly = caps?.monthly_usd ?? null
    if ((daily === '' ? null : Number(daily)) === lastCaps.current.daily) setDaily(nextDaily ?? '')
    if ((monthly === '' ? null : Number(monthly)) === lastCaps.current.monthly) setMonthly(nextMonthly ?? '')
    lastCaps.current = { daily: nextDaily, monthly: nextMonthly }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caps?.daily_usd, caps?.monthly_usd])
  useEffect(() => {
    saveCapsDraft({ daily, monthly })
  }, [daily, monthly, saveCapsDraft])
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
          {t('settings.caps.spent', { today: usd(worker.spend.today_usd), month: usd(worker.spend.month_usd) })}
          {worker.relay?.cap_pct_day != null ? t('settings.caps.pct-day', { pct: worker.relay.cap_pct_day.toFixed(0) }) : ''}
          {worker.relay?.cap_pct_month != null ? t('settings.caps.pct-month', { pct: worker.relay.cap_pct_month.toFixed(0) }) : ''}
        </Text>
      </Group>
      <Group gap="xs" align="flex-end">
        <NumberInput
          label={t('settings.caps.daily')}
          placeholder={t('settings.limits.no-cap')}
          value={daily}
          onChange={(v) => setDaily(typeof v === 'number' ? v : '')}
          min={0}
          decimalScale={2}
          hideControls
          w={170}
        />
        <NumberInput
          label={t('settings.caps.monthly')}
          placeholder={t('settings.limits.no-cap')}
          value={monthly}
          onChange={(v) => setMonthly(typeof v === 'number' ? v : '')}
          min={0}
          decimalScale={2}
          hideControls
          w={170}
        />
        <Button
          color={ACCENT}
          className="settings-btn-primary"
          disabled={!dirty || (daily !== '' && Number(daily) < 0) || (monthly !== '' && Number(monthly) < 0)}
          title={!dirty ? t('settings.save.no-changes') : (daily !== '' && Number(daily) < 0) || (monthly !== '' && Number(monthly) < 0) ? t('settings.save.invalid') : undefined}
          onClick={async () => {
            const res = await attempt(() =>
              saveWorkerCaps(worker.id, {
                daily_cap: daily === '' ? null : Number(daily),
                monthly_cap: monthly === '' ? null : Number(monthly),
              }),
            )
            if (res) {
              capsDraft.clear()
              notifyOk(res.restart_needed ? t('settings.caps.saved-restart') : t('settings.caps.saved'))
            }
          }}
        >
          {t('settings.save')}
        </Button>
      </Group>
    </Stack>
  )
}
