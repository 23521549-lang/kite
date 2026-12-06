// Form worker trong modal trên trang Worker (demo moi-truong-kite §4):
// tạo mới mở modal "Tạo worker — <hãng>" sau khi chọn hãng ở modal
// "Tạo worker — chọn hãng"; sửa mở modal "Cấu hình — <tên>".
// Form không có lưới hãng, không ô "Địa chỉ API", không dòng giá, không
// description dưới Tên hiển thị / Trần chi tiêu: base_url và giá lấy từ
// preset trong code khi gửi tạo worker. Mẫu form hãng theo demo: hàng đầu
// Tên hiển thị | API key hai cột (hãng API + Meta, tạo lẫn sửa), ghi chú
// API key nằm dưới ô với nút Hiện/Ẩn riêng cạnh ô, trần chi tiêu rộng nửa
// hàng; Kaggle/RunPod giữ cấu trúc riêng. Model là một ô gõ tay duy nhất,
// để trống khi tạo mới, placeholder là model mẫu của hãng. Kaggle tạo mới
// vào thẳng modal 2 bước, trần quota GPU là trường nhập (mặc định 30 giờ).
// Muse (Meta): hộp hướng dẫn đăng nhập Meta bằng mã thiết bị qua sidecar
// CLIProxyAPI trên máy Kite, địa chỉ gateway + key sidecar + model điền sẵn.
import './Workers.css'
import {
  ActionIcon,
  Alert,
  Anchor,
  Button,
  Code,
  Group,
  Modal,
  NumberInput,
  Select,
  Stack,
  Switch,
  Text,
  TextInput,
} from '@mantine/core'
import { useClipboard } from '@mantine/hooks'
import { IconCheck, IconCopy } from '@tabler/icons-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { post } from '../api'
import KaggleScreen from '../components/KaggleScreen'
import { Loading } from '../components/common'
import { useT, type DictKey } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { workerDraftKey } from '../formDraft'
import { useFormDraft } from '../useFormDraft'
import { attempt, notifyError, useLoad } from '../util'
import type { WorkerRow } from './Workers.api'
import type { MetaErrorKind } from './metaLoginLogic'
import { useMetaLogin } from './useMetaLogin'
import {
  capErrorCode,
  editNameErrorCode,
  gatewayErrorCode,
  idleErrorCode,
  kaggleKernelErrorCode,
  modelErrorCode,
  museKeyErrorCode,
  nameErrorCode,
  normalizeCap,
  portErrorCode,
  type CapErrorCode,
  type EditNameErrorCode,
  type GatewayErrorCode,
  type ModelErrorCode,
  type MuseKeyErrorCode,
  type NameErrorCode,
} from './workerFormValidation'
import {
  buildMuseCreateBody,
  buildMuseEditChanges,
  ensureMuseKey,
  runMuseCreateFlow,
  runMuseEditTestFlow,
  runMuseTestFlow,
  type MuseFlowErrorCode,
  type MuseKeyNoteCode,
  type MuseKeyState,
} from './metaPostLoginLogic'
import {
  CLIPROXY_BASE_URL,
  KAGGLE_DATASETS,
  KAGGLE_DEFAULT_GPU_HOURS,
  KAGGLE_DEFAULT_KERNEL,
  KAGGLE_MAIN_MODEL,
  MUSE_MODELS,
  createWorker,
  getGpuQuota,
  getMetaSidecarKey,
  listPresets,
  listWorkers,
  mintKaggleToken,
  parseGpuQuota,
  setAutoClick,
  setWorkerAuto,
  startMetaSidecar,
  startWorker,
  stopWorker,
  testProvider,
  updateWorker,
} from './Workers.api'
import { kaggleMintOutcome, shouldMintKaggleToken } from './kaggleMintLogic'
import { modelVerdict, saveBlockedByTest, shouldClearTestResult, testResultDetail, testResultTone } from './testResultLogic'

type Values = Record<string, any>

/** Tên hiển thị → ID kỹ thuật: chữ thường, đ→d, bỏ dấu, cụm ký tự khác thành một `-`, tối đa 63 ký tự. */
export function slugifyLabel(label: string): string {
  return label
    .toLowerCase()
    .replace(/đ/g, 'd')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[^a-z0-9]+/g, '-')
    .slice(0, 63)
    .replace(/^-+|-+$/g, '')
}

/** Mẫu id kỹ thuật — kiểm tra tên dùng bản sao trong workerFormValidation.ts;
 * hằng số này giữ tại đây vì test phía Python ghim mẫu form khớp mẫu backend. */
export const SLUG_RE = /^[a-z][a-z0-9-]{1,62}$/

/** Nhãn nút hãng theo đúng demo (12 nút, chỉ tên): preset của BE ghi
 * "xAI (Grok)" / "Anthropic (Claude)" / "Meta (Muse)" — demo chỉ ghi
 * "xAI" / "Anthropic" / "Meta". Key là brand slug của preset, không đổi. */
export const DEMO_BRAND_LABELS: Record<string, string> = {
  openai: 'OpenAI',
  deepseek: 'DeepSeek',
  xai: 'xAI',
  groq: 'Groq',
  openrouter: 'OpenRouter',
  together: 'Together AI',
  mistral: 'Mistral AI',
  gemini: 'Google Gemini',
  anthropic: 'Anthropic',
  meta: 'Meta',
  kaggle: 'Kaggle',
  runpod: 'RunPod',
}

/** 12 lựa chọn hãng theo đúng thứ tự demo: preset relay của BE (kể cả Meta —
 * preset type openai nên đã có trong relayPresets) + Kaggle + RunPod. */
export function demoBrandChoices(relayPresets: { brand: string; label: string }[]) {
  return [
    ...relayPresets.map((p) => ({ key: p.brand, label: DEMO_BRAND_LABELS[p.brand] ?? p.label })),
    { key: 'kaggle', label: 'Kaggle' },
    { key: 'runpod', label: 'RunPod' },
  ]
}

/** Nút copy chỉ icon (không chữ), dùng chung cho link dataset, secret, token, mã Meta.
 * className tùy chọn: modal Kaggle dùng nút vuông có viền kiểu demo (.kaggle-copy-btn). */
function CopyButton({
  value,
  label,
  disabled,
  className,
}: {
  value: string
  label: string
  disabled?: boolean
  className?: string
}) {
  const { copy, copied } = useClipboard({ timeout: 1500 })
  return (
    <ActionIcon
      variant="subtle"
      className={className}
      aria-label={label}
      title={label}
      disabled={disabled || !value}
      onClick={() => copy(value)}
    >
      {copied ? <IconCheck size={16} /> : <IconCopy size={16} />}
    </ActionIcon>
  )
}

/** Ô secret kiểu demo (.pw-wrap): giá trị che dạng password, nút chữ
 * "Hiện"/"Ẩn" là nút riêng đứng NGOÀI ô bên phải để xem giá trị. Ghi chú
 * (description) nằm DƯỚI ô như demo (.field .hint) — inputWrapperOrder
 * đưa description xuống sau ô thay vì vị trí mặc định trên ô của Mantine;
 * nút canh theo đỉnh ô (align flex-start + margin-top bằng chiều cao
 * nhãn trong CSS) để ghi chú/lỗi dưới ô không kéo nút lệch khỏi ô. */
function SecretInput({
  label,
  value,
  onChange,
  placeholder,
  required,
  description,
  readOnly,
  error,
}: {
  label: string
  value: string
  onChange: (v: string) => void
  placeholder?: string
  required?: boolean
  description?: string
  readOnly?: boolean
  error?: string | null
}) {
  const t = useT()
  const [visible, setVisible] = useState(false)
  return (
    <Group wrap="nowrap" align="flex-start" gap={8}>
      <TextInput
        label={label}
        description={description}
        inputWrapperOrder={['label', 'input', 'description', 'error']}
        placeholder={placeholder}
        required={required}
        readOnly={readOnly}
        error={error}
        autoComplete="off"
        type={visible ? 'text' : 'password'}
        value={value}
        onChange={(e) => onChange(e.currentTarget.value)}
        style={{ flex: 1 }}
      />
      <Button
        variant="default"
        className="worker-secret-toggle"
        aria-label={t(visible ? 'workers.form.secret-hide-aria' : 'workers.form.secret-show-aria', { label })}
        onClick={() => setVisible((v) => !v)}
      >
        {t(visible ? 'workers.form.secret-hide' : 'workers.form.secret-show')}
      </Button>
    </Group>
  )
}

/**
 * Hộp hướng dẫn đăng nhập Meta (Muse) ở đầu form Meta: mô tả đăng nhập
 * bằng mã thiết bị qua sidecar CLIProxyAPI trên máy Kite. Bấm "Đăng nhập
 * Meta" thì sidecar chạy --meta-login, hộp hiện link + mã (nút copy icon
 * cho cả hai); dòng trạng thái nằm DƯỚI hộp ("Chưa đăng nhập" / "Đã đăng
 * nhập Meta — <email>"). Mở form khi một lượt đăng nhập đang chạy sẵn thì
 * hộp hiện luôn mã của lượt đó. Chưa đăng nhập thì form khóa Thử kết
 * nối/Tạo worker (onLoggedInChange báo trạng thái lên form).
 *
 * Luồng thật (workers_api.py): POST /api/workers/muse/login chạy
 * --meta-login nền (lũy đẳng), GET .../muse/login trả mã khi sidecar in
 * mã (code_ready; máy chủ xoay mã mỗi 60s, một phiên tối đa 300s — hộp
 * đếm ngược từ lúc mã xuất hiện, mã hết hạn thì tự lấy mã mới trong ngân
 * sách thử lại), GET .../muse/health báo đã đăng nhập khi có bằng chứng
 * thật (sidecar liệt kê model Muse hoặc auth-dir có credential Meta) và
 * trả email đọc từ token store khi có. Lần đăng nhập đầu tiên máy chủ tự
 * mint key + ghi config + khởi động sidecar trong chính POST login
 * (contract V3-2) nên hộp không gọi start trước login; bước nào lỗi thì
 * hiện lý do thật của bước đó kèm bước tiếp theo, không bịa mã. Toàn bộ logic polling nằm
 * ở useMetaLogin.ts + metaLoginLogic.ts; hộp này chỉ hiển thị.
 */
/** Khóa i18n của từng nhóm lỗi đăng nhập Meta (metaLoginLogic phân loại
 * theo `kind`; hộp hướng dẫn hiện câu theo ngôn ngữ đang chọn, kèm lý do
 * gốc máy chủ trả về — lý do gốc là chữ của máy chủ nên giữ nguyên). */
const META_ERROR_KEYS: Record<MetaErrorKind, DictKey> = {
  no_config: 'workers.muse.error.no-config',
  no_worker: 'workers.muse.error.no-worker',
  not_installed: 'workers.muse.error.not-installed',
  key_refused: 'workers.muse.error.key-refused',
  sidecar_down: 'workers.muse.error.sidecar-down',
  port_busy: 'workers.muse.error.port-busy',
  route_missing: 'workers.muse.error.route-missing',
  network: 'workers.muse.error.network',
  login_failed: 'workers.muse.error.login-failed',
  unknown: 'workers.muse.error.unknown',
}

function MetaGuideBox({
  onLoggedInChange,
  onLoginStarted,
}: {
  onLoggedInChange?: (loggedIn: boolean) => void
  /** POST login đã thành công (lượt đăng nhập đang chạy: chờ mã/có mã):
   * form lấy lại key sidecar ngay lúc này — lần đăng nhập đầu tiên mint
   * key ở bước bootstrap của login, trước cả khi health xác nhận xong. */
  onLoginStarted?: () => void
}) {
  // Logic polling/nối máy chủ nằm ở useMetaLogin (+ metaLoginLogic): bấm
  // Đăng nhập Meta → health → (khởi động sidecar) → login → poll gộp
  // login+health tới khi đăng nhập xong; mã đếm ngược cửa sổ xoay 60 giây
  // của máy chủ, hết hạn thì tự lấy mã mới trong ngân sách; lỗi hiện lý do
  // thật kèm bước tiếp theo. Component này chỉ hiển thị trạng thái hook trả.
  const t = useT()
  const meta = useMetaLogin(onLoggedInChange)
  const { loggedIn, code, loginUrl: url, email, secondsLeft, error, notice, busy, phase } = meta
  // Lỗi: câu hành động theo ngôn ngữ + lý do gốc máy chủ (nếu có). Nhóm
  // unknown không có câu hành động riêng — hiện lý do gốc, không có thì
  // câu mặc định (đúng cách metaErrorMessage ghép câu ở logic thuần).
  const errorText = error
    ? error.kind === 'unknown'
      ? translateBeError(error.detail) || t('workers.muse.error.unknown')
      : t(META_ERROR_KEYS[error.kind]) +
        (error.detail
          ? ` ${t('workers.muse.error.server-reported', { reason: translateBeError(error.detail) })}`
          : '')
    : null
  // Ghi chú "mã còn hạn" của hook (sameCodeNotice) chỉ có một nguồn —
  // hiện lại theo ngôn ngữ. Không lặp số giây: dòng đếm ngược ngay phía
  // trên đã hiện số giây còn lại, ghi chú chỉ thêm sự thật mới.
  const noticeText = notice
    ? secondsLeft !== null && secondsLeft > 0
      ? t('workers.muse.guide.same-code')
      : t('workers.muse.guide.same-code-issuing')
    : null
  // Đang chờ sidecar xoay mã sau khi bấm Lấy mã mới: khóa nút (bấm nữa
  // cũng chỉ nhận lại mã đang hiện), ghi chú ngay dưới là lý do của khóa.
  const waitingRotation = notice !== null && secondsLeft !== null && secondsLeft > 0
  // Báo form lấy lại key sidecar một lần cho mỗi lượt đăng nhập, ngay khi
  // lượt đó chạy (POST login thành công → waiting_code/code_ready): key
  // của lần đăng nhập đầu tiên được mint ở bootstrap của login nên đã có
  // từ lúc này, không phải chờ health xác nhận đăng nhập xong.
  const loginStartedFiredRef = useRef(false)
  useEffect(() => {
    if (phase === 'waiting_code' || phase === 'code_ready' || phase === 'code_expired') {
      if (!loginStartedFiredRef.current) {
        loginStartedFiredRef.current = true
        onLoginStarted?.()
      }
    } else if (phase === 'idle' || phase === 'error') {
      loginStartedFiredRef.current = false
    }
  }, [phase, onLoginStarted])

  return (
    <Stack gap={4}>
      <div className="muse-guide-box">
        <Text className="muse-guide-title">{t('workers.muse.guide.title')}</Text>
        <ol className="muse-guide-steps">
          <li>{t('workers.muse.guide.step-1')}</li>
          <li>{t('workers.muse.guide.step-2')}</li>
          <li>{t('workers.muse.guide.step-3')}</li>
        </ol>
        {!loggedIn && !code ? (
          <Button
            mt="sm"
            className="worker-btn-primary"
            disabled={busy || phase === 'checking'}
            aria-busy={busy || phase === 'checking'}
            onClick={meta.startLogin}
          >
            {busy || phase === 'checking'
              ? t(phase === 'checking' ? 'workers.muse.guide.checking' : 'workers.muse.guide.logging-in')
              : t(phase === 'error' ? 'workers.muse.guide.retry' : 'workers.muse.guide.login')}
          </Button>
        ) : null}
        {!loggedIn && code ? (
          <Stack gap={6} mt="sm">
            <Group gap="xs" wrap="nowrap">
              <Anchor href={url} target="_blank" rel="noreferrer" size="sm" className="workers-mono muse-guide-link">
                {url}
              </Anchor>
              <CopyButton value={url} label={t('workers.muse.guide.copy-link')} />
            </Group>
            <Group gap="xs" wrap="nowrap">
              <Text size="lg" className="workers-mono muse-guide-code">
                {code}
              </Text>
              <CopyButton value={code} label={t('workers.muse.guide.copy-code')} />
            </Group>
            <Group gap="xs" wrap="nowrap">
              <Text size="xs" c="dimmed" style={{ flex: 1, minWidth: 0 }}>
                {secondsLeft !== null && secondsLeft > 0
                  ? t('workers.muse.guide.code-countdown', { seconds: secondsLeft })
                  : t('workers.muse.guide.code-expired')}
              </Text>
              <Button
                variant="subtle"
                size="xs"
                disabled={busy || waitingRotation}
                aria-busy={busy}
                title={waitingRotation ? (noticeText ?? undefined) : undefined}
                style={{ flexShrink: 0 }}
                onClick={meta.refreshCode}
              >
                {busy ? t('workers.muse.guide.getting-code') : t('workers.muse.guide.new-code')}
              </Button>
            </Group>
          </Stack>
        ) : null}
        {!loggedIn && phase === 'waiting_code' ? (
          <Text size="xs" c="dimmed" mt={6}>
            {t('workers.muse.guide.waiting-code')}
          </Text>
        ) : null}
        {noticeText && !loggedIn ? (
          <Text size="xs" c="dimmed" mt={6}>
            {noticeText}
          </Text>
        ) : null}
        {errorText && !loggedIn ? (
          <Text size="xs" c="red" mt={6}>
            {errorText}
          </Text>
        ) : null}
      </div>
      <Text size="sm" c="dimmed">
        {loggedIn
          ? email
            ? t('workers.muse.guide.signed-in-email', { email })
            : t('workers.muse.guide.signed-in')
          : t('workers.muse.guide.not-signed-in')}
      </Text>
    </Stack>
  )
}

function RestartNote({ onDone }: { onDone: () => void }) {
  const t = useT()
  const [busy, setBusy] = useState(false)
  return (
    <Alert color="blue" title={t('workers.restart.gateway')}>
      <Group>
        <Text size="sm">{t('workers.form.restart-note-body')}</Text>
        <Button
          size="xs"
          disabled={busy}
          aria-busy={busy}
          onClick={async () => {
            setBusy(true)
            // BE trả HTTP 200 kèm ok:false khi restart không làm được — phải
            // hiện lỗi đó, không báo thành công giả.
            const res = await attempt(() => post<{ ok?: boolean; error?: string | null }>('/api/system/restart', { services: ['kite-gateway'] }))
            setBusy(false)
            if (!res) return
            if (res.ok === false) {
              notifyError(res.error ?? t('workers.restart.failed'))
              return
            }
            onDone()
          }}
        >
          {busy ? t('workers.restart.restarting') : t('workers.restart.gateway')}
        </Button>
      </Group>
    </Alert>
  )
}

function TestResult({ test }: { test: Record<string, any> | null }) {
  const t = useT()
  if (!test) return null
  // Tông + chi tiết theo testResultLogic: phán quyết 'unusable' (model
  // đã chứng minh không dùng được) là hộp đỏ với tiêu đề riêng và nút
  // lưu bị khóa; 'inconclusive' (lần thử chưa kết luận được, gồm
  // backend cũ model_ok:false) là cảnh báo vàng như trước; kết quả lỗi
  // không có detail đọc được thì hiện câu dự phòng thay vì hộp đỏ
  // trống. rec là bản đọc an toàn khi máy chủ trả không phải object.
  const tone = testResultTone(test)
  const verdict = modelVerdict(test)
  const detail = testResultDetail(test) ?? (tone === 'fail' ? t('workers.form.test-bad-response') : null)
  const rec: Record<string, any> = test && typeof test === 'object' ? test : {}
  return (
    <Alert
      color={tone === 'ok' ? 'teal' : tone === 'warn' ? 'yellow' : 'red'}
      title={t(
        verdict === 'unusable'
          ? 'workers.form.test-model-unusable'
          : tone === 'ok'
            ? 'workers.form.test-ok'
            : tone === 'warn'
              ? 'workers.form.test-model-warning'
              : 'workers.form.test-fail',
      )}
    >
      {detail}
      {rec.models?.length ? (
        <Text size="xs" mt={4}>
          {t('workers.form.test-models-list', { models: rec.models.slice(0, 20).join(', ') })}
        </Text>
      ) : null}
      {rec.model_tested ? (
        <Text size="xs" mt={4}>
          {t('workers.form.test-model-line', {
            model: rec.model_tested,
            result: t(rec.model_ok ? 'workers.form.test-model-answered' : 'workers.form.test-model-no-answer'),
          })}
          {typeof rec.latency_ms === 'number' ? ` · ${rec.latency_ms} ms` : ''}
          {rec.chat_detail ? ` · ${translateBeError(rec.chat_detail)}` : ''}
        </Text>
      ) : null}
      {rec.usage_reported === false ? (
        <Text size="xs" mt={4} c="orange.7">
          {t('workers.form.test-no-usage')}
        </Text>
      ) : null}
    </Alert>
  )
}

/** Field riêng của Kaggle (dùng chung cho Bước 2 của modal tạo mới và form
 * sửa) theo đúng demo moi-truong-kite: Kernel (nhãn + dòng giải thích,
 * chỉ đọc khi tạo, mặc định han/kite-worker-moi), Kaggle API token (trống
 * khi tạo), Tự tắt sau (phút), Cách bật, Trần quota GPU (giờ / 7 ngày)
 * nhập được. Không có ô model. tokenTest (nút Kiểm tra notebook + kết quả)
 * chèn ngay dưới ô token như demo; form sửa không truyền thì không hiện. */
function KaggleFields({
  values,
  set,
  kernelReadOnly,
  editing,
  tokenTest,
}: {
  values: Values
  set: (k: string) => (v: any) => void
  kernelReadOnly: boolean
  editing: boolean
  tokenTest?: React.ReactNode
}) {
  const t = useT()
  return (
    <>
      {/* Lưới 2 cột kiểu demo (.form-grid): Kernel/token/Kiểm tra chiếm cả
          hàng, Tự tắt + Cách bật một hàng, Trần quota nửa hàng. Dòng giải
          thích Kernel nằm DƯỚI ô như demo (.field .hint), không phải
          description trên ô của Mantine. */}
      <div className="kaggle-field kaggle-field-full">
        <TextInput
          label={t('workers.form.kaggle.kernel-label')}
          placeholder={KAGGLE_DEFAULT_KERNEL}
          value={values.kernel ?? ''}
          readOnly={kernelReadOnly}
          styles={kernelReadOnly ? { input: { opacity: 0.75 } } : undefined}
          onChange={(e) => set('kernel')(e.currentTarget.value)}
          required
        />
        <div className="kaggle-field-hint">{t('workers.form.kaggle.kernel-hint')}</div>
      </div>
      <div className="kaggle-field kaggle-field-full">
        <SecretInput
          label={t('workers.form.field.kaggle-api-token')}
          placeholder={editing ? t('workers.form.kaggle.token-placeholder-edit') : t('workers.form.kaggle.token-placeholder-new')}
          value={values.kaggle_api_token ?? ''}
          onChange={(v) => set('kaggle_api_token')(v)}
          required={!editing}
        />
      </div>
      {tokenTest ? <div className="kaggle-field kaggle-field-full">{tokenTest}</div> : null}
      <div className="kaggle-field">
        <NumberInput
          label={
            <>
              {t('workers.form.field.idle-label-short')} <span className="kaggle-label-small">{t('workers.form.field.idle-unit')}</span>
            </>
          }
          value={values.idle_minutes ?? ''}
          onChange={(v) => set('idle_minutes')(v === '' ? null : v)}
          min={0}
          clampBehavior="none"
          hideControls
        />
      </div>
      <div className="kaggle-field">
        <Select
          label={t('workers.form.kaggle.via-label')}
          data={[
            { value: 'api', label: t('workers.form.kaggle.via-api') },
            { value: 'browser', label: t('workers.form.kaggle.via-browser') },
          ]}
          value={values.via ?? 'browser'}
          onChange={(v) => set('via')(v)}
          allowDeselect={false}
        />
      </div>
      <div className="kaggle-field">
        <NumberInput
          label={
            <>
              {t('workers.form.kaggle.gpu-quota-label')} <span className="kaggle-label-small">{t('workers.form.kaggle.gpu-quota-unit')}</span>
            </>
          }
          value={values.gpu_hours ?? ''}
          onChange={(v) => set('gpu_hours')(v === '' ? null : v)}
          min={0}
          clampBehavior="none"
          decimalScale={1}
          hideControls
        />
      </div>
    </>
  )
}

/**
 * Tạo worker Kaggle 2 bước trong modal trên trang Worker (rộng 1000px,
 * tối đa 95vw). Bước 1 "Cấu hình Kaggle": 2 cột — Dataset + Secrets trái,
 * khung trình duyệt phải (cao 400px); không khóa bước, nút "Tiếp tục"
 * luôn bấm được. Bước 2 là form Kaggle; footer "Quay lại" trái (giữ dữ
 * liệu đã nhập), "Đóng" + "Tạo worker" phải. Tạo xong thì hiện token một
 * lần.
 *
 * Token được cấp TRƯỚC khi tạo worker (POST /api/workers/kaggle/token):
 * mở Bước 1 là form gọi endpoint một lần và hiện token thật trong ô Secrets.
 * Cấp token lỗi thì ô vẫn trống với câu ghi rõ, không bịa token.
 * Lúc bấm "Tạo worker" ở Bước 2, form gửi kèm token đã cấp để backend dùng
 * đúng token đó (dùng 1 lần); tạo lỗi thì token vẫn còn hiệu lực để thử lại.
 */
function KaggleCreateModal({
  step,
  setStep,
  onClose,
  onDone,
  label,
  setLabel,
  nameError,
  formError,
  values,
  set,
  token,
  mintFailed,
  onRetryMint,
  busy,
  saving,
  test,
  saveBlocked,
  onTest,
  onCreate,
  restartNote,
  onRestartDone,
}: {
  step: 1 | 2 | 3
  setStep: (s: 1 | 2) => void
  onClose: () => void
  onDone: () => void
  label: string
  setLabel: (v: string) => void
  nameError: string | null
  formError: string | null
  values: Values
  set: (k: string) => (v: any) => void
  token: string | null
  mintFailed: boolean
  onRetryMint: () => void
  busy: boolean
  saving: boolean
  test: Record<string, any> | null
  saveBlocked: boolean
  onTest: () => void
  onCreate: () => void
  restartNote: boolean
  onRestartDone: () => void
}) {
  const t = useT()
  return (
    <Modal
      opened
      onClose={onClose}
      title={
        step === 1
          ? t('workers.kaggle-create.title-step1')
          : step === 2
            ? t('workers.kaggle-create.title-step2')
            : t('workers.kaggle-create.title-done')
      }
      // Bước 1 rộng 1000px (mini-modal demo); bước 2 là form modal 640px
      // của demo (openModal create), không giữ khung 1000px.
      size={step === 1 ? 1000 : 640}
      centered
      classNames={{
        content: 'worker-kaggle-content',
        header: 'worker-kaggle-header',
        title: 'worker-kaggle-title',
        close: 'worker-kaggle-close',
        overlay: 'worker-kaggle-overlay',
        body: 'worker-kaggle-body',
      }}
      styles={{
        content: { maxWidth: '95vw', maxHeight: '90vh', display: 'flex', flexDirection: 'column' },
        body: { overflowY: 'auto' },
      }}
    >
      {/* Thanh 2 bước chỉ ở bước 1 (mini-modal demo); form bước 2 của demo
          không có thanh bước. */}
      {step === 1 ? (
        <div className="worker-phase-bar worker-phase-bar-plain">
          <ol className="worker-phase-steps">
            <li className="worker-phase-step cur">
              <span className="n">1</span>
              <span>{t('workers.kaggle-create.step-configure')}</span>
            </li>
            <li className="worker-phase-step">
              <span className="n">2</span>
              <span>{t('workers.kaggle-create.step-details')}</span>
            </li>
          </ol>
        </div>
      ) : null}
      {step === 1 ? (
        <Stack>
          <div className="kaggle-step1-grid">
            <Stack gap={14}>
              <div className="kaggle-dataset-frame">
                <Text className="kaggle-dataset-title">Dataset</Text>
                <Stack gap={7} mt={9}>
                  {KAGGLE_DATASETS.map((d) => (
                    <div key={d.slug} className="kaggle-dataset-row">
                      <Stack gap={0} style={{ minWidth: 0, flex: 1 }}>
                        <Text className="kaggle-dataset-name">{d.slug}</Text>
                        <Anchor href={d.url} target="_blank" rel="noreferrer" truncate className="worker-dataset-link">
                          {d.url}
                        </Anchor>
                      </Stack>
                      <CopyButton value={d.url} label={t('workers.kaggle-create.copy-dataset-link', { slug: d.slug })} className="kaggle-copy-btn kaggle-copy-btn-sm" />
                    </div>
                  ))}
                </Stack>
              </div>
              <Stack gap={8}>
                <Text className="kaggle-secrets-label">
                  Kaggle Secrets · <span className="workers-mono">KITE_WORKER_TOKEN</span>
                </Text>
                <Group gap={8} wrap="nowrap">
                  <TextInput
                    value="KITE_WORKER_TOKEN"
                    readOnly
                    spellCheck={false}
                    aria-label={t('workers.kaggle-create.secret-name-aria')}
                    classNames={{ input: 'workers-mono' }}
                    style={{ flex: 1, minWidth: 0 }}
                  />
                  <CopyButton value="KITE_WORKER_TOKEN" label={t('workers.kaggle-create.copy-secret-name')} className="kaggle-copy-btn" />
                </Group>
                <Group gap={8} wrap="nowrap">
                  <TextInput
                    value={token ?? ''}
                    placeholder={mintFailed ? t('workers.kaggle-create.token-mint-failed') : t('workers.kaggle-create.token-minting')}
                    readOnly
                    spellCheck={false}
                    aria-label={t('workers.kaggle-create.token-aria')}
                    classNames={{ input: 'workers-mono' }}
                    style={{ flex: 1, minWidth: 0 }}
                  />
                  <CopyButton value={token ?? ''} label={t('workers.kaggle-create.copy-token')} disabled={!token} className="kaggle-copy-btn" />
                </Group>
                {mintFailed ? (
                  <Group>
                    <Button variant="default" size="xs" className="worker-btn-secondary" onClick={onRetryMint}>
                      {t('workers.kaggle-create.retry-mint')}
                    </Button>
                  </Group>
                ) : null}
              </Stack>
            </Stack>
            <div className="kaggle-browser-frame">
              <KaggleScreen />
            </div>
          </div>
          <Group justify="flex-end" className="kaggle-step1-foot">
            <Button variant="default" className="worker-btn-secondary" onClick={onClose}>
              {t('workers.cancel')}
            </Button>
            <Button className="worker-btn-primary" onClick={() => setStep(2)}>
              {t('workers.kaggle-create.continue')}
            </Button>
          </Group>
        </Stack>
      ) : step === 2 ? (
        <Stack>
          {formError ? <Alert color="red">{formError}</Alert> : null}
          <div className="kaggle-step2-grid">
            <div className="kaggle-field">
              <TextInput
                label={t('workers.form.name-label')}
                required
                autoFocus
                value={label}
                onChange={(e) => {
                  setLabel(e.currentTarget.value)
                }}
                error={nameError}
              />
            </div>
            <KaggleFields
              values={values}
              set={set}
              kernelReadOnly
              editing={false}
              tokenTest={
                <>
                  <Group>
                    <Button variant="default" className="worker-btn-test" disabled={busy} aria-busy={busy} onClick={onTest}>
                      {busy ? t('workers.form.test-notebook-busy') : t('workers.form.test-notebook')}
                    </Button>
                  </Group>
                  <TestResult test={test} />
                </>
              }
            />
          </div>
          {saveBlocked ? (
            <Text size="xs" c="red.7">
              {t('workers.form.test-save-blocked')}
            </Text>
          ) : null}
          <Group justify="space-between" className="kaggle-step2-foot">
            <Button variant="default" className="worker-btn-secondary" onClick={() => setStep(1)}>
              {t('workers.kaggle-create.back')}
            </Button>
            <Group gap="xs">
              <Button variant="default" className="worker-btn-secondary" onClick={onClose}>
                {t('workers.form.close')}
              </Button>
              <Button
                className="worker-btn-primary worker-btn-primary-lg"
                disabled={saving || saveBlocked}
                aria-busy={saving}
                title={saveBlocked ? t('workers.form.test-save-blocked') : undefined}
                onClick={onCreate}
              >
                {saving ? t('workers.form.creating') : t('workers.create')}
              </Button>
            </Group>
          </Group>
        </Stack>
      ) : (
        <Stack>
          <Alert color="teal" title={t('workers.form.added-title', { name: label.trim() })}>
            {t('workers.kaggle-create.done-body')}
          </Alert>
          {token ? (
            <Stack gap={4}>
              <Group gap="xs" wrap="nowrap">
                <Text size="sm" fw={600} style={{ flex: 1 }}>
                  {t('workers.kaggle-create.token-once')}
                </Text>
                <CopyButton value={token} label={t('workers.kaggle-create.copy-worker-token')} />
              </Group>
              <Code block>{token}</Code>
            </Stack>
          ) : null}
          {restartNote ? <RestartNote onDone={onRestartDone} /> : null}
          <Group justify="flex-end">
            <Button className="worker-btn-primary worker-btn-primary-lg" onClick={onDone}>
              {t('workers.form.done')}
            </Button>
          </Group>
        </Stack>
      )}
    </Modal>
  )
}

function buildInitial(w: WorkerRow): Values {
  return {
    model: w.models[0] ?? '',
    cap: w.api?.caps?.monthly_usd ?? w.api?.caps?.daily_usd ?? null,
    price_hour: w.pod?.price_hour ?? null,
    kernel: w.kaggle?.kernel ?? '',
    via: w.kaggle?.via ?? 'browser',
    idle_minutes: w.kaggle?.idle_minutes ?? w.pod?.idle_minutes ?? 30,
  }
}

export default function WorkerForm({
  mode,
  workerId,
  initialBrand,
  onClose,
  onDone,
}: {
  mode: 'new' | 'edit'
  workerId?: string
  /** Hãng đã chọn ở modal "Tạo worker — chọn hãng" (đi qua /workers/new/<hãng>). */
  initialBrand?: string
  /** Đóng modal (về /workers, không lưu). */
  onClose: () => void
  /** Xong việc (đã tạo/lưu): đóng modal + tải lại danh sách worker. */
  onDone: () => void
}) {
  const t = useT()
  // Bản nháp form (fix-draft-language): đổi ngôn ngữ buộc rời trang sang
  // Cài đặt nên form bị unmount; nháp giữ ngoài component (formDraft.ts)
  // theo hãng (tạo mới) / theo worker (cấu hình) để quay lại là còn nguyên.
  // Có nháp thì nháp thắng mặc định theo hãng và giá trị server; nháp chỉ
  // bị xóa khi tạo/lưu thành công, đóng modal không xóa.
  const draftKey = workerDraftKey(mode === 'new' ? 'new' : 'edit', mode === 'new' ? (initialBrand ?? '') : (workerId ?? ''))
  const {
    initial: draftInitial,
    hasDraft,
    save: saveDraft,
    clear: clearDraft,
  } = useFormDraft(draftKey, {
    label: '',
    values: {} as Values,
    capPeriod: 'monthly' as 'monthly' | 'daily',
    kaggleStep: 1 as 1 | 2 | 3,
    kaggleToken: null as string | null,
    runtime: { on: true, auto: true, autoClick: false },
    museAutoKey: null as string | null,
  })
  // Nạp song song ngay khi modal mở: preset về lúc nào thì form hiện lúc đó.
  const presetsLoad = useLoad(listPresets, [])
  const workersLoad = useLoad(listWorkers, [])
  const quotaLoad = useLoad(getGpuQuota, [])
  const worker = workersLoad.data?.workers.find((w) => w.id === workerId)

  const [label, setLabel] = useState(draftInitial.label)
  // Lỗi theo trường giữ mã lỗi (workerFormValidation.ts); chữ hiện qua
  // t() lúc render nên đổi ngôn ngữ giữa chừng thì lỗi đổi theo.
  // formError là lỗi không thuộc một trường nào (kernel/token Kaggle,
  // trường riêng RunPod, chưa đăng nhập Meta lúc gửi).
  const [nameError, setNameError] = useState<NameErrorCode | EditNameErrorCode | null>(null)
  const [modelError, setModelError] = useState<ModelErrorCode | null>(null)
  const [gatewayError, setGatewayError] = useState<GatewayErrorCode | null>(null)
  const [capError, setCapError] = useState<CapErrorCode | null>(null)
  const [apiKeyError, setApiKeyError] = useState<MuseKeyErrorCode | 'anthropic-required' | 'key-unread-test' | 'key-unread-test-retry' | null>(null)
  const [formError, setFormError] = useState<string | null>(null)
  const [values, setValues] = useState<Values>(draftInitial.values)
  const [test, setTest] = useState<Record<string, any> | null>(null)
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [added, setAdded] = useState<Record<string, any> | null>(null)
  const [saved, setSaved] = useState(false)
  const [restartNote, setRestartNote] = useState(false)
  // Có nháp sửa dở thì coi như đã seed: effect seed từ server bên dưới
  // không ghi đè nháp (nháp thắng giá trị server cho tới khi lưu).
  const [initialized, setInitialized] = useState(mode === 'edit' && hasDraft)
  const [capPeriod, setCapPeriod] = useState<'monthly' | 'daily'>(draftInitial.capPeriod)
  const [kaggleStep, setKaggleStep] = useState<1 | 2 | 3>(draftInitial.kaggleStep)
  const [kaggleToken, setKaggleToken] = useState<string | null>(draftInitial.kaggleToken)
  const [kaggleMintFailed, setKaggleMintFailed] = useState(false)
  const [metaLoggedIn, setMetaLoggedIn] = useState(false)
  const [museKeyNote, setMuseKeyNote] = useState<MuseKeyNoteCode | null>(null)
  const [museEditKey, setMuseEditKey] = useState<string | null>(null)
  // Công tắc vận hành của worker đang sửa (đã dời khỏi thẻ — W6): on = nhận
  // việc ngay (chỉ API/Muse), auto = tự bật khi tới chat (Kaggle/RunPod),
  // autoClick = Kite tự bấm Save Version (chỉ Kaggle).
  const [runtime, setRuntime] = useState(draftInitial.runtime)
  // Focus đầu form: modal mở với khung xương Loading nên FocusTrap của
  // Mantine kích hoạt trước khi field render và focus rơi vào nút đóng
  // X; effect dưới đưa focus vào ô Tên hiển thị ngay khi form render
  // thật (một lần mỗi lần mở form).
  const nameInputRef = useRef<HTMLInputElement>(null)
  const nameFocusedRef = useRef(false)
  const initialGpuHours = useRef<number>(KAGGLE_DEFAULT_GPU_HOURS)
  // Key sidecar tự điền vào ô API key của form Meta: ref giữ giá trị Kite
  // tự điền gần nhất để lần đọc key sau phân biệt được key tự điền (được
  // cập nhật khi sidecar xoay key) với key người dùng tự gõ (giữ nguyên).
  // museApiKeyRef soi giá trị ô key hiện tại cho các callback async.
  const museAutoKeyRef = useRef<string | null>(draftInitial.museAutoKey)
  const museApiKeyRef = useRef('')
  museApiKeyRef.current = String(values.api_key ?? '')
  const applyMuseKeyState = (state: MuseKeyState) => {
    museAutoKeyRef.current = state.autoFilled
    setValues((s) => ({ ...s, api_key: state.apiKey }))
    setMuseKeyNote(state.noteCode)
  }
  // Lấy lại key sidecar và điền vào ô API key (dùng khi lượt đăng nhập
  // vừa chạy — POST login thành công đã mint key ở bootstrap — và khi
  // health xác nhận đăng nhập xong; ensureMuseKey luôn đọc thật).
  const refetchMuseKey = useCallback(() => {
    void ensureMuseKey(museApiKeyRef.current, museAutoKeyRef.current, () => getMetaSidecarKey()).then(
      applyMuseKeyState,
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  // Mã lỗi của flow sau đăng nhập (metaPostLoginLogic) → lỗi tại trường
  // tương ứng. Form tạo: chưa đọc được key thì hiện bản "bấm Thử kết nối
  // lại" (key-unread-test-retry); form sửa dùng bản thường ở nhánh riêng.
  const applyMuseFlowError = (code: MuseFlowErrorCode) => {
    if (code === 'model-required') setModelError('required')
    else if (code === 'model-standard') setModelError('muse-standard')
    else if (code === 'gateway-required') setGatewayError('required')
    else if (code === 'gateway-sidecar') setGatewayError('sidecar')
    else if (code === 'key-too-short') setApiKeyError('too-short')
    else setApiKeyError('key-unread-test-retry')
  }

  // Bước 1 mở ra là cấp token Kaggle một lần cho phiên tạo để hiện trong ô
  // Secrets (chỉ hiện một lần, dùng 1 lần lúc tạo ở Bước 2 qua createBody).
  // Cấp token lỗi (kể cả trả về không phải chuỗi token) thì giữ ô trống với
  // câu ghi rõ + nút Cấp lại token, không bịa token; quay lại Bước 1 khi đã
  // có token thì không cấp lại.
  const [kaggleMintNonce, setKaggleMintNonce] = useState(0)
  // Đúng 1 lần mint/phiên tạo kể cả khi StrictMode chạy effect 2 lần:
  // ref này không bị cleanup gỡ, lần chạy thứ hai thấy started=true nên
  // không mint thêm (logic thuần + test: kaggleMintLogic.ts). Chỉ nút
  // Cấp lại token mới gỡ started để mint lại.
  const kaggleMintStarted = useRef(false)
  useEffect(() => {
    if (!shouldMintKaggleToken({
      mode, brand: initialBrand, step: kaggleStep,
      token: kaggleToken, failed: kaggleMintFailed, started: kaggleMintStarted.current,
    })) return
    kaggleMintStarted.current = true
    void mintKaggleToken()
      .then((r) => {
        const outcome = kaggleMintOutcome(r)
        if ('token' in outcome) setKaggleToken(outcome.token)
        else setKaggleMintFailed(true)
      })
      .catch(() => {
        setKaggleMintFailed(true)
      })
  }, [mode, initialBrand, kaggleStep, kaggleToken, kaggleMintFailed, kaggleMintNonce])
  const retryKaggleMint = () => {
    kaggleMintStarted.current = false
    setKaggleMintFailed(false)
    setKaggleMintNonce((n) => n + 1)
  }

  // Hãng đã chọn ở modal chọn hãng: điền giá trị đầu theo hãng đúng một
  // lần, sau khi preset đã tải xong. Model của hãng API để TRỐNG (placeholder
  // là model mẫu của hãng); Meta điền sẵn gateway + model Muse mặc định.
  // Có nháp thì mặc định theo hãng đã được áp ở lần mở trước (nháp chứa
  // cả mặc định đó) — không áp lại để không ghi đè giá trị đã nhập dở.
  const brandApplied = useRef(hasDraft)
  useEffect(() => {
    if (mode !== 'new' || brandApplied.current || !initialBrand || !presetsLoad.data) return
    brandApplied.current = true
    if (initialBrand === 'kaggle') {
      setValues({ via: 'browser', kernel: KAGGLE_DEFAULT_KERNEL, idle_minutes: 30, gpu_hours: KAGGLE_DEFAULT_GPU_HOURS })
    } else if (initialBrand === 'runpod') {
      setValues({ port: 8000, idle_minutes: 30, model: '' })
    } else if (initialBrand === 'meta') {
      setValues((s) => ({ model: 'muse-spark-1.3', gateway: CLIPROXY_BASE_URL, api_key: s.api_key ?? '' }))
    } else {
      setValues({ model: '' })
    }
  }, [mode, initialBrand, presetsLoad.data])

  // Form Meta: điền sẵn key của sidecar (che dạng password) từ route key —
  // máy chưa có key thì để trống và ghi rõ Kite tự sinh key khi bấm Đăng
  // nhập Meta lần đầu. Lần đọc này chạy lúc mở form; key của lần đăng
  // nhập đầu tiên chỉ có SAU khi bấm Đăng nhập Meta (login bootstrap mint
  // key), nên form lấy lại key ngay khi lượt đăng nhập chạy
  // (onLoginStarted) và khi health xác nhận đăng nhập xong (effect dưới).
  useEffect(() => {
    if (mode !== 'new' || initialBrand !== 'meta') return
    let alive = true
    void ensureMuseKey(museApiKeyRef.current, museAutoKeyRef.current, () => getMetaSidecarKey()).then((state) => {
      if (alive) applyMuseKeyState(state)
    })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, initialBrand])

  // Đăng nhập Meta vừa xong (health xác nhận logged_in): lấy lại key
  // sidecar và điền vào ô API key — lúc này key chắc chắn đã được mint ở
  // bước bootstrap của login. Thiếu lần lấy lại này ô key trống và Thử
  // kết nối fail vì thiếu key dù đã đăng nhập (khoảng trống V3-2 ghi).
  useEffect(() => {
    if (mode !== 'new' || initialBrand !== 'meta' || !metaLoggedIn) return
    let alive = true
    void ensureMuseKey(museApiKeyRef.current, museAutoKeyRef.current, () => getMetaSidecarKey()).then((state) => {
      if (alive) applyMuseKeyState(state)
    })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, initialBrand, metaLoggedIn])

  // Form sửa Muse: key sidecar của đúng worker đó hiện read-only (BE không
  // cho sửa key/gateway của worker Muse — key do Kite quản lý qua sidecar).
  useEffect(() => {
    if (mode !== 'edit' || !worker || worker.brand !== 'Meta (Muse)') return
    let alive = true
    void getMetaSidecarKey(worker.id)
      .then((r) => {
        if (alive) setMuseEditKey(r.api_key)
      })
      .catch(() => {
        /* không đọc được key: ô hiện trống với placeholder ghi rõ */
      })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, worker?.id])

  useEffect(() => {
    if (mode !== 'edit' || !worker) return
    const gpuHours =
      worker.kaggle?.gpu_hours ??
      worker.gpu_hours ??
      parseGpuQuota(quotaLoad.data?.[workerId ?? '']?.detail)?.total ??
      KAGGLE_DEFAULT_GPU_HOURS
    // Mốc so sánh trần quota luôn lấy từ server kể cả khi form seed từ
    // nháp: submitEdit so gpu_hours đang nhập với mốc này để biết có đổi.
    initialGpuHours.current = gpuHours
    if (initialized) return
    setLabel(worker.label ?? '')
    setValues({ ...buildInitial(worker), gpu_hours: gpuHours, gateway: worker.api?.base_url ?? CLIPROXY_BASE_URL })
    setRuntime({ on: worker.switch.on, auto: worker.switch.auto, autoClick: worker.kaggle?.auto_click ?? false })
    setCapPeriod(
      worker.api?.caps?.monthly_usd != null ? 'monthly' : worker.api?.caps?.daily_usd != null ? 'daily' : 'monthly',
    )
    setInitialized(true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, worker, initialized])

  // Ghi nháp mỗi lần trường đổi (fix-draft-language). Form sửa chỉ ghi
  // sau khi đã seed (server hoặc nháp) để snapshot trống lúc chờ tải
  // không đè nháp cũ; form tạo chỉ ghi sau khi mặc định theo hãng đã áp
  // (nháp trống ghi sớm sẽ chặn mặc định ở lần mở sau). Màn hình thành
  // công (added/saved/bước 3 Kaggle) không ghi lại nháp vừa xóa.
  useEffect(() => {
    if (mode === 'edit' && !initialized) return
    if (mode === 'new' && !brandApplied.current) return
    if (added || saved || kaggleStep === 3) return
    saveDraft({
      label,
      values,
      capPeriod,
      kaggleStep,
      kaggleToken,
      runtime,
      museAutoKey: museAutoKeyRef.current,
    })
  }, [mode, initialized, added, saved, label, values, capPeriod, kaggleStep, kaggleToken, runtime, saveDraft])

  // Đổi giá trị một trường thì xóa lỗi của chính trường đó (lỗi chỉ hiện
  // lại khi bấm Thử kết nối/Tạo/Cập nhật mà giá trị mới vẫn sai). Sửa
  // trường mà lần thử kết nối vừa rồi đã probe thì kết quả đang hiện
  // hết hiệu lực — xóa ngay, không để kết quả cũ đứng cạnh giá trị mới
  // (testResultLogic.shouldClearTestResult).
  const set = (k: string) => (v: any) => {
    if (k === 'model') setModelError(null)
    else if (k === 'gateway') setGatewayError(null)
    else if (k === 'cap') setCapError(null)
    else if (k === 'api_key') setApiKeyError(null)
    if (shouldClearTestResult(k)) setTest(null)
    setValues((s) => ({ ...s, [k]: v }))
  }

  // Chỉ lấy preset relay (type openai/anthropic); Kaggle, RunPod, Muse là lựa chọn riêng.
  const relayPresets = (presetsLoad.data?.presets ?? []).filter((p) => p.type === 'openai' || p.type === 'anthropic')
  const selection = mode === 'new' ? initialBrand : undefined
  const preset =
    mode === 'new'
      ? selection
        ? relayPresets.find((p) => p.brand === selection)
        : undefined
      : worker
        ? relayPresets.find((p) => p.label === worker.brand)
        : undefined
  const isMeta = mode === 'edit' ? worker?.brand === 'Meta (Muse)' : selection === 'meta'
  const kind: 'api' | 'kaggle' | 'runpod' | 'muse' | null =
    mode === 'edit'
      ? !worker
        ? null
        : worker.type === 'kaggle'
          ? 'kaggle'
          : worker.type === 'runpod' || worker.pod
            ? 'runpod'
            : isMeta
              ? 'muse'
              : 'api'
      : selection === 'kaggle'
        ? 'kaggle'
        : selection === 'runpod'
          ? 'runpod'
          : selection === 'meta'
            ? 'muse'
            : preset
              ? 'api'
              : null
  // Muse chưa đăng nhập Meta thì khóa Thử kết nối/Tạo worker (MetaGuideBox
  // báo trạng thái qua onLoggedInChange); rời hãng Meta thì reset để quay lại
  // phải kiểm lại health, không dùng trạng thái cũ.
  useEffect(() => {
    if (kind !== 'muse') setMetaLoggedIn(false)
  }, [kind])
  const museLocked = kind === 'muse' && !metaLoggedIn
  // Phán quyết 'unusable' của lần thử kết nối đang hiện khóa nút lưu
  // (testResultLogic.saveBlockedByTest): sửa một trường đã probe thì
  // set() xóa kết quả nên khóa tự mở, không cần cờ riêng. Chặn cả ở
  // submitCreate/submitEdit để nút disabled không phải chốt duy nhất.
  const saveBlocked = saveBlockedByTest(test)
  useEffect(() => {
    if (kind && !nameFocusedRef.current && nameInputRef.current) {
      nameFocusedRef.current = true
      nameInputRef.current.focus()
    }
  }, [kind])
  const hasKaggleWorker = (workersLoad.data?.workers ?? []).some((w) => w.type === 'kaggle')

  // Mã lỗi → chữ hiện tại trường (qua t() nên đổi ngôn ngữ là đổi theo).
  const nameErrorText =
    nameError === 'required'
      ? t('workers.form.name-error-required')
      : nameError === 'max'
        ? t('workers.form.name-error-max')
        : nameError === 'slug'
          ? t('workers.form.name-error-slug')
          : null
  const modelErrorText =
    modelError === 'required'
      ? t('workers.form.error.model-required')
      : modelError === 'muse-standard'
        ? t('workers.muse.error.model-standard')
        : null
  const gatewayErrorText =
    gatewayError === 'required'
      ? t('workers.muse.error.gateway-required')
      : gatewayError === 'format'
        ? t('workers.muse.error.gateway-format', { url: CLIPROXY_BASE_URL })
        : gatewayError === 'sidecar'
          ? t('workers.muse.error.gateway-sidecar', { url: CLIPROXY_BASE_URL })
          : null
  const capErrorText = capError ? t('workers.form.error.cap-invalid') : null
  const apiKeyErrorText =
    apiKeyError === 'too-short'
      ? t('workers.muse.key.too-short')
      : apiKeyError === 'control-chars'
        ? t('workers.muse.key.control-chars')
        : apiKeyError === 'anthropic-required'
          ? t('workers.form.error.anthropic-key')
          : apiKeyError === 'key-unread-test'
            ? t('workers.muse.key.unread-test')
            : apiKeyError === 'key-unread-test-retry'
              ? t('workers.muse.key.unread-test-retry')
              : null
  // Ghi chú key sidecar: logic sau đăng nhập trả mã ghi chú
  // (metaPostLoginLogic); hiện theo ngôn ngữ bằng khóa i18n của mã đó.
  const museKeyNoteText = t(
    museKeyNote === 'none'
      ? 'workers.muse.key.none'
      : museKeyNote === 'unread'
        ? 'workers.muse.key.unread'
        : museKeyNote === 'differs'
          ? 'workers.muse.key.differs'
          : 'workers.muse.key.generated',
  )

  const brandLabel = DEMO_BRAND_LABELS[initialBrand ?? ''] ?? preset?.label ?? initialBrand ?? ''
  const title =
    mode === 'new'
      ? t('workers.form.title-create', { brand: brandLabel })
      : // Worker không có label (label null — vd kaggle-han tạo không kèm
        // label) thì tiêu đề dùng id, không để trống.
        t('workers.form.title-configure', { name: worker?.label || workerId || 'worker' })

  const formModal = (body: React.ReactNode) => (
    <Modal
      opened
      onClose={onClose}
      title={title}
      size={560}
      centered
      classNames={{
        content: 'worker-modal-content',
        header: 'worker-modal-header',
        title: 'worker-modal-title',
        close: 'worker-modal-close',
        overlay: 'worker-modal-overlay',
        body: 'worker-modal-body',
      }}
      styles={{
        content: { maxWidth: '95vw', maxHeight: '92vh', display: 'flex', flexDirection: 'column' },
        body: { overflowY: 'auto' },
      }}
    >
      {body}
    </Modal>
  )

  if (!presetsLoad.data) return formModal(<Loading error={presetsLoad.error} variant="form" rows={4} onRetry={presetsLoad.reload} />)
  if (mode === 'edit' && !workersLoad.data) return formModal(<Loading error={workersLoad.error} variant="form" rows={4} onRetry={workersLoad.reload} />)
  if (mode === 'edit' && !worker) {
    return formModal(
      <Stack>
        <Alert color="red" title={t('workers.form.not-found')}>
          {t('workers.form.not-found-body')}
        </Alert>
        <Group justify="flex-end">
          <Button variant="default" className="worker-btn-secondary" onClick={onClose}>
            {t('workers.form.close')}
          </Button>
        </Group>
      </Stack>,
    )
  }
  if (mode === 'edit' && !initialized) return formModal(<Loading variant="form" rows={4} />)
  if (mode === 'new' && !kind) {
    return formModal(
      <Stack>
        <Alert color="red" title={t('workers.form.brand-not-found')}>
          {t('workers.form.brand-not-found-body')}
        </Alert>
        <Group justify="flex-end">
          <Button variant="default" className="worker-btn-secondary" onClick={onClose}>
            {t('workers.form.close')}
          </Button>
        </Group>
      </Stack>,
    )
  }

  const validate = (): string | null => {
    // Kiểm tra theo trường trước (workerFormValidation.ts): mọi trường sai
    // đều hiện lỗi ngay tại trường đó và chặn gửi — Thử kết nối dùng chung
    // validate() này nên gateway/model/trần sai cũng không probe được.
    const slug = slugifyLabel(label.trim())
    const nameCode = nameErrorCode(label, slug)
    setNameError(nameCode)
    const modelCode =
      kind === 'api' || kind === 'runpod' || kind === 'muse' ? modelErrorCode(values.model, kind === 'muse', MUSE_MODELS) : null
    setModelError(modelCode)
    // Gateway Muse phải là đúng địa chỉ sidecar: chặn ở đây để cả Thử kết
    // nối lẫn Tạo worker đều không probe/gửi nhầm địa chỉ (BE từ chối địa
    // chỉ khác lúc tạo, nhưng lúc thử kết nối BE probe đúng địa chỉ được
    // gửi nên FE phải tự chặn).
    const gatewayCode = kind === 'muse' ? gatewayErrorCode(values.gateway, CLIPROXY_BASE_URL) : null
    setGatewayError(gatewayCode)
    const keyCode =
      kind === 'muse'
        ? museKeyErrorCode(values.api_key)
        : kind === 'api' && preset?.type === 'anthropic' && !String(values.api_key ?? '').trim()
          ? 'anthropic-required'
          : null
    setApiKeyError(keyCode)
    const capCode = kind === 'api' || kind === 'runpod' || kind === 'muse' ? capErrorCode(values.cap) : null
    setCapError(capCode)
    if (nameCode || modelCode || gatewayCode || keyCode || capCode) {
      // Lỗi ở trường đã probe (model/gateway/key) thì kết quả thử kết
      // nối cũ không còn đúng với giá trị đang hiện — xóa cùng lúc với
      // lỗi, không để hộp thành công cũ đứng cạnh lỗi trường mới.
      if (modelCode || gatewayCode || keyCode) setTest(null)
      setFormError(null)
      return null
    }
    if (kind === 'kaggle') {
      const kernelCode = kaggleKernelErrorCode(values.kernel)
      if (kernelCode) {
        setFormError(t(kernelCode === 'format' ? 'workers.form.error.kaggle-kernel-format' : 'workers.form.error.kaggle-kernel'))
        return null
      }
      if (!String(values.kaggle_api_token ?? '').trim()) {
        setFormError(t('workers.form.error.kaggle-token'))
        return null
      }
      if (capErrorCode(values.gpu_hours)) {
        setFormError(t('workers.form.error.gpu-quota-negative'))
        return null
      }
      if (idleErrorCode(values.idle_minutes ?? 30)) {
        setFormError(t('workers.form.error.idle-range'))
        return null
      }
    }
    if (kind === 'runpod') {
      if (!String(values.runpod_api_key ?? '').trim()) {
        setFormError(t('workers.form.error.runpod-key'))
        return null
      }
      if (!String(values.pod_id ?? '').trim()) {
        setFormError(t('workers.form.error.runpod-pod-id'))
        return null
      }
      if (!String(values.api_key ?? '').trim()) {
        setFormError(t('workers.form.error.runpod-model-key'))
        return null
      }
      if (portErrorCode(values.port ?? 8000)) {
        setFormError(t('workers.form.error.port-range'))
        return null
      }
      if (capErrorCode(values.price_hour)) {
        setFormError(t('workers.form.error.price-negative'))
        return null
      }
      if (idleErrorCode(values.idle_minutes ?? 30)) {
        setFormError(t('workers.form.error.idle-range'))
        return null
      }
    }
    setFormError(null)
    return slug
  }

  const createBody = (slug: string): Record<string, unknown> => {
    const out: Record<string, unknown> = { label: label.trim(), id: slug }
    if (kind === 'kaggle') {
      out.type = 'kaggle'
      out.kernel = values.kernel
      out.kaggle_api_token = values.kaggle_api_token
      out.via = values.via ?? 'browser'
      out.idle_minutes = values.idle_minutes ?? 30
      out.gpu_hours = typeof values.gpu_hours === 'number' ? values.gpu_hours : KAGGLE_DEFAULT_GPU_HOURS
      // Token đã cấp ở Bước 1 (nếu có): backend dùng đúng token đó để tạo worker.
      // Không có token đã cấp thì backend tự sinh token mới như trước.
      if (kaggleToken) out.worker_token = kaggleToken
      // Chỉ gửi model mặc định khi chắc chưa có worker Kaggle mẫu để chép:
      // đã có mẫu thì backend tự chép model của mẫu, gửi kèm sẽ ghi đè mất.
      if (workersLoad.data && !hasKaggleWorker) out.models = [KAGGLE_MAIN_MODEL]
      return out
    }
    if (kind === 'muse') {
      // Địa chỉ gateway + key trong form đi kèm: backend nhận key đó làm key
      // của worker và từ chối địa chỉ khác địa chỉ sidecar (worker Muse gắn
      // với sidecar CLIProxyAPI trên máy này). Body dựng ở
      // metaPostLoginLogic để khóa bằng test logic (key/base/model/trần).
      return buildMuseCreateBody({
        label: label.trim(),
        slug,
        model: String(values.model ?? ''),
        gateway: String(values.gateway ?? CLIPROXY_BASE_URL),
        apiKey: String(values.api_key ?? ''),
        cap: normalizeCap(values.cap),
      })
    }
    if (kind === 'runpod') {
      out.type = 'runpod'
      out.models = [String(values.model).trim()]
      out.runpod_api_key = values.runpod_api_key
      out.pod_id = values.pod_id
      out.port = values.port ?? 8000
      if (values.api_key) out.api_key = values.api_key
      if (values.price_hour !== undefined && values.price_hour !== null && values.price_hour !== '')
        out.price_hour = values.price_hour
      out.idle_minutes = values.idle_minutes ?? 30
    } else {
      out.type = preset?.type ?? 'openai'
      out.models = [String(values.model).trim()]
      if (preset) out.base_url = preset.base_url
      if (values.api_key) out.api_key = values.api_key
      // Giá lấy từ preset của đúng model đã gõ (không hiện trong form);
      // giá 0 = chủ chưa điền.
      const m = preset?.models.find((x) => x.id === String(values.model).trim())
      out.price_in = m?.price_in ?? 0
      out.price_out = m?.price_out ?? 0
      if (m?.price_cached !== undefined) out.price_cached = m.price_cached
    }
    const capNum = normalizeCap(values.cap)
    if (capNum !== null) out.monthly_cap = capNum
    return out
  }

  const submitCreate = async (fromModal: boolean) => {
    if (saveBlocked) return
    const slug = validate()
    if (!slug || !kind) return
    if (kind === 'muse' && !metaLoggedIn) {
      setFormError(t('workers.muse.login-required'))
      return
    }
    setSaving(true)
    try {
      if (kind === 'muse') {
        // Chuỗi sau đăng nhập (metaPostLoginLogic): lấy lại key sidecar →
        // tạo worker kèm key đó → POST sidecar/start căn config về key
        // của worker vừa tạo. Start lỗi thì worker vẫn đã tạo — hiện
        // cảnh báo căn khóa ở màn hình hoàn tất thay vì báo thành công
        // trơn (gateway restart lúc đó có thể bị sidecar từ chối 401).
        // Kiểm gateway đã nằm trong validate() dùng chung với Thử kết nối.
        const flow = await runMuseCreateFlow(
          {
            fetchKey: () => getMetaSidecarKey(),
            create: createWorker,
            startSidecar: (workerId) => startMetaSidecar(workerId),
          },
          {
            label: label.trim(),
            slug,
            model: String(values.model ?? ''),
            gateway: String(values.gateway ?? CLIPROXY_BASE_URL),
            apiKey: String(values.api_key ?? ''),
            autoFilled: museAutoKeyRef.current,
            cap: normalizeCap(values.cap),
            sidecarBaseUrl: CLIPROXY_BASE_URL,
            allowedModels: MUSE_MODELS,
            startFailedText: t('workers.muse.start-failed'),
          },
        )
        applyMuseKeyState(flow.keyState)
        clearDraft()
        setAdded(
          flow.startError ? { ...flow.res, warning: t('workers.muse.start-warning', { error: flow.startError }) } : flow.res,
        )
        setRestartNote(true)
        return
      }
      const res = await createWorker(createBody(slug))
      clearDraft()
      if (fromModal) {
        // Backend dùng đúng token đã cấp ở Bước 1 và trả lại chính token đó;
        // response thiếu token thì giữ token Bước 1 đã hiện, không xóa mất.
        setKaggleToken(typeof res?.worker_token === 'string' ? res.worker_token : kaggleToken)
        setRestartNote(true)
        setKaggleStep(3)
      } else {
        setAdded(res)
        setRestartNote(true)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setSaving(false)
    }
  }

  const submitEdit = async () => {
    if (!worker || !kind) return
    if (saveBlocked) return
    const name = label.trim()
    // Kiểm tra theo trường như form tạo: tên trống (khi worker đang có
    // tên), model trống/không phải bản Standard (Muse), trần chi âm/chữ
    // đều chặn tại trường đó, không gửi PATCH.
    const nameCode = editNameErrorCode(label, worker.label)
    setNameError(nameCode)
    const modelCode = kind !== 'kaggle' ? modelErrorCode(values.model, kind === 'muse', MUSE_MODELS) : null
    setModelError(modelCode)
    const capCode = kind === 'api' || kind === 'runpod' || kind === 'muse' ? capErrorCode(values.cap) : null
    setCapError(capCode)
    if (nameCode || modelCode || capCode) {
      if (modelCode) setTest(null)
      return
    }
    // Số của Kaggle/RunPod cũng chặn tại form như form tạo: kernel trống/
    // sai dạng, quota GPU âm, giá/giờ âm, tự tắt ngoài 5–720 — không để
    // backend từ chối bằng thông báo cấu hình, và không để ô số kẹp âm
    // về 0 rồi lưu im lặng (quota 0 / giá 0).
    if (kind === 'kaggle' && worker.kaggle) {
      const kernelCode = kaggleKernelErrorCode(values.kernel)
      if (kernelCode) {
        setFormError(t(kernelCode === 'format' ? 'workers.form.error.kaggle-kernel-format' : 'workers.form.error.kaggle-kernel'))
        return
      }
      if (capErrorCode(values.gpu_hours)) {
        setFormError(t('workers.form.error.gpu-quota-negative'))
        return
      }
      if (idleErrorCode(values.idle_minutes)) {
        setFormError(t('workers.form.error.idle-range'))
        return
      }
    }
    if (kind === 'runpod') {
      if (capErrorCode(values.price_hour)) {
        setFormError(t('workers.form.error.price-negative'))
        return
      }
      if (idleErrorCode(values.idle_minutes)) {
        setFormError(t('workers.form.error.idle-range'))
        return
      }
    }
    setFormError(null)
    const changes: Values = {}
    if (kind === 'muse') {
      // Worker Muse: chỉ sửa tên/model/trần — key và gateway do Kite quản
      // lý qua sidecar, không gửi api_key/base_url (BE từ chối hai trường
      // đó cho worker Muse; không gửi = key giữ nguyên). Luật dựng thay
      // đổi nằm ở metaPostLoginLogic, khóa bằng test.
      const built = buildMuseEditChanges({
        label: name,
        currentLabel: worker.label ?? '',
        model: String(values.model ?? ''),
        currentModel: worker.models[0] ?? '',
        cap: normalizeCap(values.cap),
        initialCap:
          capPeriod === 'monthly' ? (worker.api?.caps?.monthly_usd ?? null) : (worker.api?.caps?.daily_usd ?? null),
        capPeriod,
        allowedModels: MUSE_MODELS,
      })
      if ('errorCode' in built) {
        // Lỗi duy nhất buildMuseEditChanges trả là model không phải bản
        // Standard — kiểm tra theo trường ở trên đã chặn trước, nhánh này
        // chỉ còn là lưới an toàn: hiện tại trường model.
        setModelError(modelErrorCode(values.model, true, MUSE_MODELS) ?? 'muse-standard')
        return
      }
      Object.assign(changes, built.changes)
    } else {
      if (name !== (worker.label ?? '')) changes.label = name
      if (kind !== 'kaggle') {
        const model = String(values.model ?? '').trim()
        if (model && model !== (worker.models[0] ?? '')) changes.models = [model]
      }
    }
    if (kind === 'api' && !isMeta && values.api_key) changes.api_key = values.api_key
    if (kind === 'runpod') {
      if (values.runpod_api_key) changes.runpod_api_key = values.runpod_api_key
      if (values.api_key) changes.api_key = values.api_key
      const ph = values.price_hour ?? null
      if (ph !== (worker.pod?.price_hour ?? null)) changes.price_hour = ph
      if ((values.idle_minutes ?? 30) !== (worker.pod?.idle_minutes ?? 30)) changes.idle_minutes = values.idle_minutes
    }
    if (kind === 'kaggle' && worker.kaggle) {
      if (values.kaggle_api_token) changes.kaggle_api_token = values.kaggle_api_token
      if (values.kernel !== worker.kaggle.kernel) changes.kernel = values.kernel
      if (values.via !== worker.kaggle.via) changes.via = values.via
      if ((values.idle_minutes ?? 30) !== (worker.kaggle.idle_minutes ?? 30)) changes.idle_minutes = values.idle_minutes
      if (typeof values.gpu_hours === 'number' && values.gpu_hours !== initialGpuHours.current)
        changes.gpu_hours = values.gpu_hours
    }
    if (kind === 'api' || kind === 'runpod') {
      const capKey = capPeriod === 'monthly' ? 'monthly_cap' : 'daily_cap'
      const initialCap =
        capPeriod === 'monthly' ? (worker.api?.caps?.monthly_usd ?? null) : (worker.api?.caps?.daily_usd ?? null)
      const capVal = normalizeCap(values.cap)
      if (capVal !== initialCap) changes[capKey] = capVal
    }
    if (!Object.keys(changes).length) {
      // Không có gì để lưu: nháp trùng giá trị server, xóa để lần mở sau
      // seed tươi từ server.
      clearDraft()
      onClose()
      return
    }
    setSaving(true)
    try {
      const res = await updateWorker(worker.id, changes)
      if (res) {
        clearDraft()
        setSaved(true)
        setRestartNote(true)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setSaving(false)
    }
  }

  /** "Bật / tắt" (enabled trong cấu hình) của Kaggle/RunPod ở form sửa:
   * thẻ demo sống chỉ có công tắc vận hành nên enabled dời vào đây để
   * không mất khả năng tắt/bật cấu hình. PATCH như công tắc thẻ cũ: có
   * hiệu lực ngay, gateway nhận sau khi khởi động lại (thẻ hiện khối
   * "chưa áp dụng"). */
  const toggleEnabled = async (next: boolean) => {
    if (!worker) return
    await attempt(() => updateWorker(worker.id, { enabled: next }), t('workers.saved'))
    void workersLoad.reload()
  }

  /** Công tắc vận hành: ở form sửa (thẻ Kaggle/RunPod cũng có "Tự bật khi
   * tới chat" + "Kite tự bấm" theo demo sống — cùng một trạng thái phía
   * gateway).
   * Đổi là có hiệu lực ngay, không qua nút Cập nhật: auto → POST /auto,
   * autoClick → POST /auto-click, on → POST /start|/stop (chỉ API/Muse;
   * Kaggle/RunPod bật/tắt ngay đã có mục "Bật ngay"/"Dừng" trong menu ⋯ của
   * thẻ). Lỗi thì trả công tắc về trạng thái cũ. Bật "Kite tự bấm" thì hỏi
   * xác nhận như trang trình duyệt Kaggle (browser.py): Điều khoản Kaggle
   * cấm thao tác tự động ngoài API, bật là chủ chịu rủi ro tài khoản. */
  const toggleRuntime = async (key: 'on' | 'auto' | 'autoClick', next: boolean) => {
    if (!worker) return
    if (
      key === 'autoClick' &&
      next &&
      !window.confirm(t('workers.form.switch-autoclick-confirm'))
    ) {
      return
    }
    setRuntime((s) => ({ ...s, [key]: next }))
    const res = await attempt(() =>
      key === 'on'
        ? next
          ? startWorker(worker.id)
          : stopWorker(worker.id)
        : key === 'auto'
          ? setWorkerAuto(worker.id, next)
          : setAutoClick(worker.id, next),
    )
    if (res === undefined) {
      setRuntime((s) => ({ ...s, [key]: !next }))
    }
    void workersLoad.reload()
  }

  /** Body thử kết nối ở form sửa (trừ Muse — runTest xử lý Muse bằng
   * runMuseEditTestFlow với key riêng của worker): secret để trống nghĩa
   * là giữ key cũ nên không gửi key (backend probe không key và trả kết
   * quả thật); riêng Kaggle cần token gõ lại vì backend hỏi Kaggle bằng
   * chính token đó. */
  const editTestBody = (): Record<string, unknown> | null => {
    if (!worker || !kind) return null
    const model = String(values.model ?? '').trim()
    if (kind === 'kaggle') {
      if (!String(values.kaggle_api_token ?? '').trim()) {
        setFormError(t('workers.form.error.kaggle-token-test'))
        return null
      }
      return { type: 'kaggle', kernel: values.kernel, kaggle_api_token: values.kaggle_api_token }
    }
    if (kind === 'runpod') {
      return {
        type: 'runpod',
        runpod_api_key: values.runpod_api_key ?? '',
        pod_id: worker.pod?.id ?? '',
        models: model ? [model] : [],
      }
    }
    if (!model) {
      setModelError('required')
      return null
    }
    setModelError(null)
    return {
      type: worker.type === 'anthropic' ? 'anthropic' : 'openai',
      base_url: worker.api?.base_url,
      api_key: values.api_key || undefined,
      models: [model],
    }
  }

  /** Nút kiểm theo loại: gọi đúng đường test_connection của backend với
   * địa chỉ + key + model đang có trong form. */
  const runTest = async () => {
    if (!kind) return
    if (museLocked) {
      // Nút đã bị khóa khi chưa đăng nhập Meta; chốt chặn này giữ đúng lý
      // do đó nếu runTest được gọi bằng đường khác (nút disabled không
      // tự giải thích được) — không gọi BE khi chưa đăng nhập.
      setTest({
        ok: false,
        detail: t('workers.muse.login-required-test'),
      })
      return
    }
    setBusy(true)
    try {
      if (mode === 'new') {
        const slug = validate()
        if (!slug) return
        if (kind === 'muse') {
          // Thử kết nối Muse: lấy lại key sidecar rồi thử đúng base
          // 8317 + key đó (metaPostLoginLogic). Lần lấy key này đóng
          // khoảng đua nút vừa mở khóa theo logged_in mà key chưa về.
          const flow = await runMuseTestFlow(
            { fetchKey: () => getMetaSidecarKey(), test: testProvider },
            {
              model: String(values.model ?? ''),
              gateway: String(values.gateway ?? CLIPROXY_BASE_URL),
              apiKey: String(values.api_key ?? ''),
              autoFilled: museAutoKeyRef.current,
              sidecarBaseUrl: CLIPROXY_BASE_URL,
              allowedModels: MUSE_MODELS,
            },
          )
          if (flow.keyState) applyMuseKeyState(flow.keyState)
          if (!flow.ok) {
            // Model/gateway/key ngắn đã chặn ở validate() theo trường;
            // lỗi còn lại của flow là chưa đọc được key sidecar (hoặc
            // key vừa đọc lại không dùng được) — hiện tại trường tương
            // ứng theo mã lỗi của flow, không khớp chuỗi câu chữ.
            setTest(null)
            applyMuseFlowError(flow.errorCode)
            return
          }
          setApiKeyError(null)
          setFormError(null)
          setTest(flow.result)
          return
        }
        setTest(await testProvider(createBody(slug)))
      } else if (kind === 'muse' && worker) {
        // Thử kết nối khi sửa Muse: key riêng của worker (read-only),
        // chưa đọc được thì flow đọc lại một lần rồi mới thử. Model sai
        // chặn tại trường model trước khi gọi flow.
        const editModelCode = modelErrorCode(values.model, true, MUSE_MODELS)
        setModelError(editModelCode)
        if (editModelCode) {
          setTest(null)
          return
        }
        const flow = await runMuseEditTestFlow(
          { fetchWorkerKey: () => getMetaSidecarKey(worker.id), test: testProvider },
          {
            model: String(values.model ?? ''),
            editKey: museEditKey,
            sidecarBaseUrl: CLIPROXY_BASE_URL,
            allowedModels: MUSE_MODELS,
          },
        )
        if (flow.editKey) setMuseEditKey(flow.editKey)
        if (!flow.ok) {
          setTest(null)
          setApiKeyError('key-unread-test')
          return
        }
        setApiKeyError(null)
        setFormError(null)
        setTest(flow.result)
      } else {
        const body = editTestBody()
        if (!body) {
          setTest(null)
          return
        }
        setFormError(null)
        setTest(await testProvider(body))
      }
    } catch (e) {
      // Lần thử này hỏng ở tầng mạng/máy chủ: kết quả của lần thử trước
      // không còn là bằng chứng cho giá trị hiện tại — xóa, lỗi thật
      // hiện qua toast.
      setTest(null)
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  const testLabel = kind === 'runpod' ? t('workers.form.test-pod') : kind === 'kaggle' ? t('workers.form.test-notebook') : t('workers.form.test-connection')
  const busyTestLabel = kind === 'runpod' ? t('workers.form.test-pod-busy') : kind === 'kaggle' ? t('workers.form.test-notebook-busy') : t('workers.form.test-busy')

  if (mode === 'new' && kind === 'kaggle') {
    return (
      <KaggleCreateModal
        step={kaggleStep}
        setStep={(s) => setKaggleStep(s)}
        onClose={onClose}
        onDone={onDone}
        label={label}
        setLabel={(v) => {
          setLabel(v)
          setNameError(null)
        }}
        nameError={nameErrorText}
        formError={formError}
        values={values}
        set={set}
        token={kaggleToken}
        mintFailed={kaggleMintFailed}
        onRetryMint={retryKaggleMint}
        busy={busy}
        saving={saving}
        test={test}
        saveBlocked={saveBlocked}
        onTest={() => void runTest()}
        onCreate={() => void submitCreate(true)}
        restartNote={restartNote}
        onRestartDone={() => setRestartNote(false)}
      />
    )
  }

  if (added) {
    return formModal(
      <Stack>
        <Alert color="teal" title={t('workers.form.added-title', { name: label.trim() })}>
          {added.next ? translateBeError(added.next) : t('workers.form.added-next')}
        </Alert>
        {typeof added.worker_token === 'string' ? (
          <Stack gap={4}>
            <Text size="sm" fw={600}>
              {t('workers.form.added-token-once')}
            </Text>
            <Code block>{added.worker_token}</Code>
          </Stack>
        ) : null}
        {added.warning ? <Alert color="yellow">{translateBeError(added.warning)}</Alert> : null}
        {restartNote ? <RestartNote onDone={() => setRestartNote(false)} /> : null}
        <Group justify="flex-end">
          <Button className="worker-btn-primary worker-btn-primary-lg" onClick={onDone}>
            {t('workers.form.done')}
          </Button>
        </Group>
      </Stack>,
    )
  }

  if (saved) {
    return formModal(
      <Stack>
        <Alert color="teal" title={t('workers.form.saved-title')}>
          {t('workers.form.saved-body')}
        </Alert>
        {restartNote ? <RestartNote onDone={() => setRestartNote(false)} /> : null}
        <Group justify="flex-end">
          <Button className="worker-btn-primary worker-btn-primary-lg" onClick={onDone}>
            {t('workers.form.done')}
          </Button>
        </Group>
      </Stack>,
    )
  }

  const modelPlaceholder =
    kind === 'muse' ? 'muse-spark-1.3' : kind === 'runpod' ? t('workers.form.runpod-model-placeholder') : (preset?.models[0]?.id ?? '')

  const testRow = (
    <>
      <Group>
        <Button
          variant="default"
          className="worker-btn-test"
          disabled={busy || museLocked}
          aria-busy={busy}
          title={museLocked ? t('workers.muse.locked-test') : undefined}
          onClick={() => void runTest()}
        >
          {busy ? busyTestLabel : testLabel}
        </Button>
      </Group>
      {museLocked ? (
        <Text size="xs" c="dimmed">
          {t('workers.muse.locked-test')}
        </Text>
      ) : null}
      <TestResult test={test} />
    </>
  )

  // Hàng đầu form hãng API/Meta theo demo (.form-grid): Tên hiển thị |
  // API key cạnh nhau ở cả form tạo lẫn form sửa. Kaggle/RunPod giữ cấu
  // trúc riêng: tên chiếm cả hàng như trước. Anthropic không có ô Địa chỉ
  // API hiển thị nên hàng đầu vẫn là Tên | API key.
  const nameField = (
    // Không maxLength: giới hạn 100 ký tự do validation tại trường
    // báo (nameErrorCode/editNameErrorCode) — maxLength của trình
    // duyệt cắt lặng tên dán vào quá 100 ký tự và worker được tạo
    // với tên đã bị cắt mà không ai biết.
    <TextInput
      label={t('workers.form.name-label')}
      placeholder={mode === 'new' ? t('workers.form.name-placeholder-brand', { brand: brandLabel }) : undefined}
      required
      ref={nameInputRef}
      data-autofocus
      value={label}
      onChange={(e) => {
        setLabel(e.currentTarget.value)
        setNameError(null)
      }}
      error={nameErrorText}
    />
  )
  const apiKeyField =
    kind === 'api' ? (
      <SecretInput
        label={t('workers.form.field.api-key')}
        placeholder={mode === 'edit' ? t('workers.form.secret-keep') : undefined}
        required={mode === 'new' && preset?.type === 'anthropic'}
        value={values.api_key ?? ''}
        error={apiKeyErrorText}
        onChange={(v) => {
          set('api_key')(v)
          setApiKeyError(null)
        }}
      />
    ) : kind === 'muse' ? (
      mode === 'new' ? (
        <SecretInput
          label={t('workers.form.field.api-key')}
          description={museKeyNoteText}
          value={values.api_key ?? ''}
          error={apiKeyErrorText}
          onChange={(v) => {
            set('api_key')(v)
            setApiKeyError(null)
          }}
        />
      ) : (
        <SecretInput
          label={t('workers.form.field.api-key')}
          description={t('workers.muse.key.generated')}
          placeholder={t('workers.muse.key.unread-placeholder')}
          readOnly
          value={museEditKey ?? ''}
          error={apiKeyErrorText}
          onChange={() => {}}
        />
      )
    ) : null

  return formModal(
    <Stack>
      {formError ? <Alert color="red">{formError}</Alert> : null}

      {kind === 'muse' ? <MetaGuideBox onLoggedInChange={setMetaLoggedIn} onLoginStarted={refetchMuseKey} /> : null}

      {kind === 'api' || kind === 'muse' ? (
        <div className="worker-form-grid">
          {nameField}
          {apiKeyField}
        </div>
      ) : (
        nameField
      )}

      {kind === 'kaggle' && mode === 'edit' && !worker?.kaggle ? (
        <Text size="sm" c="dimmed">
          {t('workers.form.kaggle.no-notebook')}
        </Text>
      ) : kind === 'kaggle' ? (
        <>
          <KaggleFields values={values} set={set} kernelReadOnly={false} editing />
          {testRow}
        </>
      ) : null}

      {kind === 'api' ? (
        <>
          <TextInput
            label={t('workers.form.model-label')}
            placeholder={modelPlaceholder}
            required
            value={values.model ?? ''}
            error={modelErrorText}
            onChange={(e) => {
              set('model')(e.currentTarget.value)
              setModelError(null)
            }}
          />
          {testRow}
        </>
      ) : null}

      {kind === 'muse' ? (
        <>
          <TextInput
            label={t('workers.form.gateway-label')}
            value={mode === 'new' ? (values.gateway ?? CLIPROXY_BASE_URL) : CLIPROXY_BASE_URL}
            readOnly={mode === 'edit'}
            error={gatewayErrorText}
            onChange={(e) => {
              set('gateway')(e.currentTarget.value)
              setGatewayError(null)
            }}
            required
          />
          <TextInput
            label={t('workers.form.model-label')}
            placeholder={modelPlaceholder}
            required
            value={values.model ?? ''}
            error={modelErrorText}
            onChange={(e) => {
              set('model')(e.currentTarget.value)
              setModelError(null)
            }}
          />
          {testRow}
        </>
      ) : null}

      {kind === 'runpod' ? (
        <>
          <SecretInput
            label="RunPod API key"
            placeholder={mode === 'edit' ? t('workers.form.secret-keep') : undefined}
            required={mode === 'new'}
            value={values.runpod_api_key ?? ''}
            onChange={(v) => set('runpod_api_key')(v)}
          />
          <TextInput
            label="Pod ID"
            required={mode === 'new'}
            value={values.pod_id ?? (mode === 'edit' ? (worker?.pod?.id ?? '') : '')}
            readOnly={mode === 'edit'}
            onChange={(e) => set('pod_id')(e.currentTarget.value)}
          />
          <NumberInput
            label={t('workers.form.field.port-label')}
            value={mode === 'edit' ? (worker?.pod?.port ?? '') : (values.port ?? '')}
            readOnly={mode === 'edit'}
            onChange={(v) => set('port')(v === '' ? null : v)}
            min={0}
            clampBehavior="none"
          />
          <SecretInput
            label={t('workers.form.field.pod-model-key')}
            placeholder={mode === 'edit' ? t('workers.form.secret-keep') : undefined}
            required={mode === 'new'}
            value={values.api_key ?? ''}
            onChange={(v) => set('api_key')(v)}
          />
          <NumberInput
            label={t('workers.form.field.price-hour-label')}
            value={values.price_hour ?? ''}
            onChange={(v) => set('price_hour')(v === '' ? null : v)}
            min={0}
            clampBehavior="none"
            decimalScale={4}
          />
          <NumberInput
            label={t('workers.form.field.idle-label')}
            value={values.idle_minutes ?? ''}
            onChange={(v) => set('idle_minutes')(v === '' ? null : v)}
            min={0}
            clampBehavior="none"
          />
          <TextInput
            label={t('workers.form.model-label')}
            placeholder={modelPlaceholder}
            required
            value={values.model ?? ''}
            error={modelErrorText}
            onChange={(e) => {
              set('model')(e.currentTarget.value)
              setModelError(null)
            }}
          />
          {testRow}
        </>
      ) : null}

      {kind === 'api' || kind === 'runpod' || kind === 'muse' ? (
        // clampBehavior="none": số âm gõ vào phải ở lại để lỗi hiện tại
        // trường — mặc định Mantine kẹp về 0 lúc rời ô, biến trần âm
        // thành trần 0 (chặn mọi chi tiêu) mà không báo gì. Ô trần rộng
        // nửa hàng như demo (một cột .form-grid), spinner số giữ nguyên.
        <div className="worker-cap-field">
          <NumberInput
            label={t('workers.form.cap-label')}
            value={values.cap ?? ''}
            error={capErrorText}
            onChange={(v) => {
              set('cap')(v === '' ? null : v)
              setCapError(null)
            }}
            min={0}
            clampBehavior="none"
            decimalScale={2}
          />
        </div>
      ) : null}

      {mode === 'edit' ? (
        <Stack gap="xs">
          <Text fw={600} size="sm">
            {t('workers.form.switches-title')}
          </Text>
          {kind === 'api' || kind === 'muse' ? (
            <Switch
              label={t('workers.form.switch-on-label')}
              description={t('workers.form.switch-on-desc')}
              checked={runtime.on}
              aria-label={t('workers.form.switch-on-aria')}
              onChange={(e) => void toggleRuntime('on', e.currentTarget.checked)}
            />
          ) : null}
          {kind === 'kaggle' || kind === 'runpod' ? (
            <Switch
              label={t('workers.form.switch-enabled-label')}
              description={t('workers.form.switch-enabled-desc')}
              checked={worker?.enabled ?? false}
              aria-label={t('workers.form.switch-enabled-aria')}
              onChange={(e) => void toggleEnabled(e.currentTarget.checked)}
            />
          ) : null}
          {kind === 'kaggle' || kind === 'runpod' ? (
            <Switch
              label={t('workers.form.switch-auto-label')}
              description={t(kind === 'kaggle' ? 'workers.form.switch-auto-desc-kaggle' : 'workers.form.switch-auto-desc-runpod')}
              checked={runtime.auto}
              aria-label={t('workers.form.switch-auto-aria')}
              onChange={(e) => void toggleRuntime('auto', e.currentTarget.checked)}
            />
          ) : null}
          {kind === 'kaggle' ? (
            <Switch
              label={t('workers.form.switch-autoclick-label')}
              description={t('workers.form.switch-autoclick-desc')}
              checked={runtime.autoClick}
              aria-label={t('workers.form.switch-autoclick-aria')}
              onChange={(e) => void toggleRuntime('autoClick', e.currentTarget.checked)}
            />
          ) : null}
        </Stack>
      ) : null}

      {museLocked ? (
        <Text size="xs" c="dimmed">
          {t('workers.muse.locked-create')}
        </Text>
      ) : null}
      {saveBlocked ? (
        <Text size="xs" c="red.7">
          {t('workers.form.test-save-blocked')}
        </Text>
      ) : null}

      <Group justify="flex-end">
        <Button variant="default" className="worker-btn-secondary" onClick={onClose}>
          {t('workers.form.close')}
        </Button>
        {mode === 'new' ? (
          <Button
            className="worker-btn-primary worker-btn-primary-lg"
            disabled={saving || museLocked || saveBlocked}
            aria-busy={saving}
            title={museLocked ? t('workers.muse.locked-create') : saveBlocked ? t('workers.form.test-save-blocked') : undefined}
            onClick={() => void submitCreate(false)}
          >
            {saving ? t('workers.form.creating') : t('workers.create')}
          </Button>
        ) : (
          <Button
            className="worker-btn-primary worker-btn-primary-lg"
            disabled={saving || saveBlocked}
            aria-busy={saving}
            title={saveBlocked ? t('workers.form.test-save-blocked') : undefined}
            onClick={() => void submitEdit()}
          >
            {saving ? t('workers.form.updating') : t('workers.form.update')}
          </Button>
        )}
      </Group>
    </Stack>,
  )
}
