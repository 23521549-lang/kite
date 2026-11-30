// Trang cấu hình worker: tạo mới (chọn 1 trong 12 hãng → form phẳng theo hãng)
// hoặc sửa worker đã có. Form tạo và form sửa DÙNG CHUNG một form phẳng:
// không tiêu đề "Chủ nhập tay"/"Preset điền sẵn", không ô concurrency,
// không ô nhập giá (giá chỉ đọc theo đơn vị) — trừ RunPod: giá/giờ là ô nhập.
// Đúng một trần theo loại: API/RunPod = Trần chi tiêu USD (tháng, không có
// thì ngày), Kaggle = Trần quota GPU giờ (chỉ đọc, quota tuần của Kaggle).
// Model = một ô text gõ tay (API/RunPod); Kaggle không có ô model.
// ID kỹ thuật tự sinh từ tên hiển thị lúc tạo, không đổi, không hiện trong
// giao diện.
import './Workers.css'
import {
  ActionIcon,
  Alert,
  Anchor,
  Button,
  Card,
  Code,
  Group,
  Modal,
  NumberInput,
  PasswordInput,
  Select,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
} from '@mantine/core'
import { useClipboard } from '@mantine/hooks'
import { IconCheck, IconCopy } from '@tabler/icons-react'
import { useEffect, useState } from 'react'
import { post } from '../api'
import KaggleScreen from '../components/KaggleScreen'
import { Loading, Page } from '../components/common'
import { useT } from '../i18n'
import { go } from '../router'
import { attempt, notifyError, useLoad } from '../util'
import type { WorkerRow } from './Workers.api'
import {
  KAGGLE_DATASETS,
  KAGGLE_DEFAULT_GPU_HOURS,
  KAGGLE_DEFAULT_KERNEL,
  KAGGLE_MAIN_MODEL,
  META_DEVICE_URL,
  MUSE_MODELS,
  createWorker,
  fmtUsd,
  getGpuQuota,
  getMetaHealth,
  getMetaLoginState,
  listPresets,
  listWorkers,
  mintKaggleToken,
  parseGpuQuota,
  startMetaLogin,
  testProvider,
  updateWorker,
} from './Workers.api'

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

const SLUG_RE = /^[a-z][a-z0-9-]{1,62}$/

/** Nút copy chỉ icon (không chữ), dùng chung cho link dataset, secret, token, mã Meta. */
function CopyButton({ value, label, disabled }: { value: string; label: string; disabled?: boolean }) {
  const { copy, copied } = useClipboard({ timeout: 1500 })
  return (
    <ActionIcon
      variant="subtle"
      aria-label={label}
      title={label}
      disabled={disabled || !value}
      onClick={() => copy(value)}
    >
      {copied ? <IconCheck size={16} /> : <IconCopy size={16} />}
    </ActionIcon>
  )
}

/**
 * Đăng nhập Meta (Muse): form KHÔNG có ô base_url/api_key nhập tay. Khung
 * device-code hiện sẵn khi mở form: link + mã, nút copy chỉ icon, không nút
 * "Đăng nhập Meta", không ô email/mã Gmail. Dòng trạng thái ở DƯỚI khung, tự
 * cập nhật khi đăng nhập xong. Base URL/key/giá 0 do backend gán trong code
 * lúc tạo worker (type "muse", _build_muse_provider), không hiển thị.
 *
 * Luồng thật (workers_api.py): form tự chạy POST /api/workers/muse/login khi
 * mở (lũy đẳng — đang chạy thì không chạy lại), rồi poll GET .../muse/login
 * lấy mã (mã đổi theo vòng đời của sidecar, ~60s) và GET .../muse/health
 * để biết đã đăng nhập chưa. Health trả thêm email của tài khoản Meta (đọc
 * từ token store của sidecar, null khi token store không có email) nên dòng
 * trạng thái ghi "Đã đăng nhập Meta — <email>" khi có email.
 * Route đã mount trong app.py (register_muse_routes); khi route lỗi thì khung
 * hiện lý do thật, không bịa mã.
 */
function MetaDeviceBox() {
  const [code, setCode] = useState<string | null>(null)
  const [url, setUrl] = useState<string>(META_DEVICE_URL)
  const [loggedIn, setLoggedIn] = useState(false)
  const [email, setEmail] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  useEffect(() => {
    let alive = true
    const pollLogin = async () => {
      try {
        const s = await getMetaLoginState()
        if (!alive) return
        if (s.user_code) setCode(s.user_code)
        if (s.login_url) setUrl(s.login_url)
        if (s.state === 'failed' && s.detail) setNote(s.detail)
        if (s.state === 'done') return
        window.setTimeout(pollLogin, 15_000)
      } catch {
        /* route lỗi: dừng poll, giữ trạng thái hiện tại */
      }
    }
    const pollHealth = async () => {
      try {
        const h = await getMetaHealth()
        if (!alive) return
        setLoggedIn(h.logged_in)
        if (h.email) setEmail(h.email)
        if (!h.logged_in) window.setTimeout(pollHealth, 30_000)
      } catch {
        /* route lỗi: dừng poll */
      }
    }
    const boot = async () => {
      try {
        const [s, h] = await Promise.all([getMetaLoginState(), getMetaHealth()])
        if (!alive) return
        setLoggedIn(h.logged_in)
        if (h.email) setEmail(h.email)
        if (s.user_code) setCode(s.user_code)
        if (s.login_url) setUrl(s.login_url)
        if (h.logged_in) return
        if (s.state === 'done') {
          // Login xong nhưng health chưa báo đăng nhập (sidecar chưa chạy?):
          // chỉ poll health, không chạy lại --meta-login.
          void pollHealth()
          return
        }
        if (s.state === 'waiting' || s.state === 'code_ready') {
          // Đang chạy thì không chạy lại: chỉ poll.
          void pollLogin()
          void pollHealth()
          return
        }
        // Chưa đăng nhập và chưa có mã: tự chạy --meta-login (không nút bấm).
        try {
          await startMetaLogin()
        } catch (e) {
          if (!alive) return
          setNote(e instanceof Error ? e.message : String(e))
          return
        }
        if (!alive) return
        void pollLogin()
        void pollHealth()
      } catch {
        if (!alive) return
        setNote('Chưa nối được đăng nhập Meta (máy chủ chưa trả lời).')
      }
    }
    void boot()
    return () => {
      alive = false
    }
  }, [])
  return (
    <Stack gap={4}>
      <Card withBorder padding="sm">
        <Group justify="space-between" wrap="nowrap" gap="xs">
          <Text size="sm" fw={600}>
            Đăng nhập Meta
          </Text>
          <Anchor href={url} target="_blank" rel="noreferrer" size="sm" className="workers-mono">
            {url}
          </Anchor>
        </Group>
        <Group gap="xs" mt="xs" wrap="nowrap">
          <Text size="lg" className="workers-mono" style={{ letterSpacing: 2 }}>
            {loggedIn ? 'Đã đăng nhập' : (code ?? 'Chưa có mã')}
          </Text>
          <CopyButton value={code ?? ''} label="Sao chép mã đăng nhập Meta" disabled={!code || loggedIn} />
        </Group>
        {note && !loggedIn ? (
          <Text size="xs" c="dimmed" mt={4}>
            {note}
          </Text>
        ) : null}
      </Card>
      <Text size="sm" c="dimmed">
        {loggedIn ? (email ? `Đã đăng nhập Meta — ${email}` : 'Đã đăng nhập Meta') : 'Chưa đăng nhập'}
      </Text>
    </Stack>
  )
}

function RestartNote({ onDone }: { onDone: () => void }) {
  const [busy, setBusy] = useState(false)
  return (
    <Alert color="blue" title="Khởi động lại gateway">
      <Group>
        <Text size="sm">Worker mới chỉ có hiệu lực sau khi gateway khởi động lại.</Text>
        <Button
          size="xs"
          loading={busy}
          onClick={async () => {
            setBusy(true)
            const res = await attempt(() => post('/api/system/restart', { services: ['kite-gateway'] }), 'Đã yêu cầu khởi động lại gateway')
            setBusy(false)
            if (res) onDone()
          }}
        >
          Khởi động lại gateway
        </Button>
      </Group>
    </Alert>
  )
}

function TestResult({ test }: { test: Record<string, any> | null }) {
  if (!test) return null
  return (
    <Alert color={test.ok ? 'teal' : 'red'} title={test.ok ? 'Kết nối được' : 'Không kết nối được'}>
      {test.detail}
      {test.models?.length ? (
        <Text size="xs" mt={4}>
          Model: {test.models.slice(0, 20).join(', ')}
        </Text>
      ) : null}
      {test.model_tested ? (
        <Text size="xs" mt={4}>
          Model {test.model_tested}: {test.model_ok ? 'trả lời được' : 'không trả lời được'}
          {typeof test.latency_ms === 'number' ? ` · ${test.latency_ms} ms` : ''}
          {test.chat_detail ? ` · ${test.chat_detail}` : ''}
        </Text>
      ) : null}
      {test.usage_reported === false ? (
        <Text size="xs" mt={4} c="orange.7">
          API không báo token usage — Kite chỉ ước chi phí các lần gọi sau.
        </Text>
      ) : null}
    </Alert>
  )
}

/** Field riêng của Kaggle (dùng chung cho Bước 2 của modal tạo mới và form sửa):
 * Kernel, Kaggle API token, Tự tắt sau, Cách bật, Trần quota GPU giờ (chỉ đọc).
 * Không có ô model. */
function KaggleFields({
  values,
  set,
  kernelReadOnly,
  quotaTotalHours,
  editing,
}: {
  values: Values
  set: (k: string) => (v: any) => void
  kernelReadOnly: boolean
  quotaTotalHours: number
  editing: boolean
}) {
  return (
    <>
      <TextInput
        label="Kernel"
        description="Notebook Kaggle chạy worker — Kite đẩy notebook lên kernel này mỗi lần bật."
        value={values.kernel ?? ''}
        readOnly={kernelReadOnly}
        onChange={(e) => set('kernel')(e.currentTarget.value)}
        required
      />
      <PasswordInput
        label="Kaggle API token"
        description="Lấy ở kaggle.com/settings → API."
        placeholder={editing ? 'Để trống để giữ token cũ' : 'Dán Kaggle API token của bạn vào đây'}
        value={values.kaggle_api_token ?? ''}
        onChange={(e) => set('kaggle_api_token')(e.currentTarget.value)}
        autoComplete="off"
        required={!editing}
      />
      <NumberInput
        label="Tự tắt sau (phút)"
        value={values.idle_minutes ?? ''}
        onChange={(v) => set('idle_minutes')(v === '' ? null : v)}
        min={0}
      />
      <Select
        label="Cách bật"
        data={[
          { value: 'api', label: 'Kaggle API (kaggle kernels push)' },
          { value: 'browser', label: 'Trình duyệt' },
        ]}
        value={values.via ?? 'browser'}
        onChange={(v) => set('via')(v)}
        allowDeselect={false}
      />
      <TextInput
        label="Trần quota GPU giờ"
        description="Quota GPU tuần của Kaggle — Kite không đặt riêng trần này."
        value={`${quotaTotalHours} giờ/tuần`}
        readOnly
      />
    </>
  )
}

/**
 * Tạo worker Kaggle 2 bước, mở ngay trên trang Worker (modal rộng 1000px,
 * tối đa 95vw). Bước 1 "Cấu hình Kaggle": 2 cột — Dataset + Secrets trái,
 * khung trình duyệt phải (cao 400px); không khóa bước, không nút
 * "Đã dán xong", nút "Tiếp tục" luôn bấm được. Bước 2 là form Kaggle;
 * footer "Quay lại" trái, "Đóng" + "Tạo worker" phải; quay lại giữ dữ liệu
 * đã nhập (state nằm ngoài modal). Tạo xong thì hiện token một lần.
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
  quotaTotalHours,
  token,
  busy,
  saving,
  test,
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
  quotaTotalHours: number
  token: string | null
  busy: boolean
  saving: boolean
  test: Record<string, any> | null
  onTest: () => void
  onCreate: () => void
  restartNote: boolean
  onRestartDone: () => void
}) {
  return (
    <Modal
      opened
      onClose={onClose}
      title={step === 1 ? 'Cấu hình Kaggle' : step === 2 ? 'Tạo worker Kaggle' : 'Đã tạo worker Kaggle'}
      size={1000}
      styles={{ content: { maxWidth: '95vw' } }}
    >
      {step === 1 ? (
        <Stack>
          <SimpleGrid cols={{ base: 1, md: 2 }}>
            <Stack>
              <Card withBorder padding="sm">
                <Text fw={600} size="sm" mb="xs">
                  Dataset
                </Text>
                <Stack gap="xs">
                  {KAGGLE_DATASETS.map((d) => (
                    <Group key={d.slug} justify="space-between" wrap="nowrap" gap="xs">
                      <Stack gap={0} style={{ minWidth: 0, flex: 1 }}>
                        <Text size="sm" className="workers-mono">
                          {d.slug}
                        </Text>
                        <Anchor href={d.url} target="_blank" rel="noreferrer" size="xs" truncate>
                          {d.url}
                        </Anchor>
                      </Stack>
                      <CopyButton value={d.url} label={`Sao chép link ${d.slug}`} />
                    </Group>
                  ))}
                </Stack>
              </Card>
              <Card withBorder padding="sm">
                <Text fw={600} size="sm" mb="xs">
                  Secrets
                </Text>
                <Stack gap="xs">
                  <TextInput
                    label="Tên secret"
                    value="KITE_WORKER_TOKEN"
                    readOnly
                    rightSection={<CopyButton value="KITE_WORKER_TOKEN" label="Sao chép tên secret" />}
                  />
                  <TextInput
                    label="Token"
                    value={token ?? ''}
                    placeholder="Chưa cấp được token — đóng rồi mở lại Bước 1 để thử lại"
                    readOnly
                    rightSection={<CopyButton value={token ?? ''} label="Sao chép token" disabled={!token} />}
                  />
                </Stack>
              </Card>
            </Stack>
            <div className="kaggle-browser-frame">
              <KaggleScreen />
            </div>
          </SimpleGrid>
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>
              Đóng
            </Button>
            <Button onClick={() => setStep(2)}>Tiếp tục</Button>
          </Group>
        </Stack>
      ) : step === 2 ? (
        <Stack>
          {formError ? <Alert color="red">{formError}</Alert> : null}
          <TextInput
            label="Tên hiển thị"
            description="Tên này sinh ra id kỹ thuật của worker (chữ thường, số, dấu -)."
            placeholder="Kaggle của Thuận"
            required
            maxLength={100}
            value={label}
            onChange={(e) => {
              setLabel(e.currentTarget.value)
            }}
            error={nameError}
          />
          <KaggleFields values={values} set={set} kernelReadOnly quotaTotalHours={quotaTotalHours} editing={false} />
          <TestResult test={test} />
          <Group justify="space-between">
            <Group gap="xs">
              <Button variant="default" onClick={() => setStep(1)}>
                Quay lại
              </Button>
              <Button variant="default" loading={busy} onClick={onTest}>
                Kiểm tra notebook
              </Button>
            </Group>
            <Group gap="xs">
              <Button variant="default" onClick={onClose}>
                Đóng
              </Button>
              <Button loading={saving} onClick={onCreate}>
                Tạo worker
              </Button>
            </Group>
          </Group>
        </Stack>
      ) : (
        <Stack>
          <Alert color="teal" title={`Đã thêm worker ${label.trim()}`}>
            Dán token dưới đây vào Kaggle (Add-ons → Secrets) tên KITE_WORKER_TOKEN, bật cho notebook; dán ô khởi
            động (kite worker stub) vào notebook; khởi động lại gateway.
          </Alert>
          {token ? (
            <Stack gap={4}>
              <Group gap="xs" wrap="nowrap">
                <Text size="sm" fw={600} style={{ flex: 1 }}>
                  Worker token — chỉ hiện một lần:
                </Text>
                <CopyButton value={token} label="Sao chép worker token" />
              </Group>
              <Code block>{token}</Code>
            </Stack>
          ) : null}
          {restartNote ? <RestartNote onDone={onRestartDone} /> : null}
          <Group justify="flex-end">
            <Button onClick={onDone}>Xong</Button>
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

export default function WorkerForm({ mode, workerId }: { mode: 'new' | 'edit'; workerId?: string }) {
  const t = useT()
  // Nạp song song ngay khi trang mount: preset về lúc nào thì bộ chọn hãng hiện lúc đó.
  const presetsLoad = useLoad(listPresets, [])
  const workersLoad = useLoad(listWorkers, [])
  const quotaLoad = useLoad(getGpuQuota, [])
  const worker = workersLoad.data?.workers.find((w) => w.id === workerId)

  const [label, setLabel] = useState('')
  const [nameError, setNameError] = useState<string | null>(null)
  const [formError, setFormError] = useState<string | null>(null)
  const [selection, setSelection] = useState<string | null>(null)
  const [values, setValues] = useState<Values>({})
  const [test, setTest] = useState<Record<string, any> | null>(null)
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [added, setAdded] = useState<Record<string, any> | null>(null)
  const [saved, setSaved] = useState(false)
  const [restartNote, setRestartNote] = useState(false)
  const [initialized, setInitialized] = useState(false)
  const [capPeriod, setCapPeriod] = useState<'monthly' | 'daily'>('monthly')
  const [kaggleStep, setKaggleStep] = useState<0 | 1 | 2 | 3>(0)
  const [kaggleToken, setKaggleToken] = useState<string | null>(null)
  const [kaggleMintFailed, setKaggleMintFailed] = useState(false)

  // Bước 1 mở ra là cấp token Kaggle một lần để hiện trong ô Secrets (chỉ hiện
  // một lần, dùng 1 lần lúc tạo). Cấp token lỗi thì giữ ô trống với câu
  // ghi rõ, không bịa token; quay lại Bước 1 khi đã có token thì không cấp lại.
  useEffect(() => {
    if (kaggleStep !== 1 || kaggleToken || kaggleMintFailed) return
    let alive = true
    void mintKaggleToken()
      .then((r) => {
        if (alive && typeof r?.worker_token === 'string') setKaggleToken(r.worker_token)
      })
      .catch(() => {
        if (alive) setKaggleMintFailed(true)
      })
    return () => {
      alive = false
    }
  }, [kaggleStep, kaggleToken, kaggleMintFailed])

  useEffect(() => {
    if (mode !== 'edit' || initialized || !worker) return
    setLabel(worker.label ?? '')
    setValues(buildInitial(worker))
    setCapPeriod(
      worker.api?.caps?.monthly_usd != null ? 'monthly' : worker.api?.caps?.daily_usd != null ? 'daily' : 'monthly',
    )
    setInitialized(true)
  }, [mode, worker, initialized])

  const set = (k: string) => (v: any) => setValues((s) => ({ ...s, [k]: v }))

  // Chỉ lấy preset relay (type openai/anthropic); Kaggle, RunPod, Muse là lựa chọn riêng.
  const relayPresets = (presetsLoad.data?.presets ?? []).filter((p) => p.type === 'openai' || p.type === 'anthropic')
  const preset = selection ? relayPresets.find((p) => p.brand === selection) : undefined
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
  const hasKaggleWorker = (workersLoad.data?.workers ?? []).some((w) => w.type === 'kaggle')
  const quotaTotalHours =
    parseGpuQuota(mode === 'edit' ? quotaLoad.data?.[workerId ?? '']?.detail : undefined)?.total ??
    KAGGLE_DEFAULT_GPU_HOURS

  const title =
    mode === 'new' ? t('workers.form.title-new') : t('workers.form.title-edit', { name: worker?.label ?? 'worker' })
  if (!presetsLoad.data) {
    return (
      <Page title={title}>
        <Loading error={presetsLoad.error} />
      </Page>
    )
  }
  if (mode === 'edit' && !workersLoad.data) {
    return (
      <Page title={title}>
        <Loading error={workersLoad.error} />
      </Page>
    )
  }
  if (mode === 'edit' && !worker) {
    return (
      <Page title={title}>
        <Alert color="red" title="Không có worker này">
          Worker đã bị xóa hoặc đường dẫn sai.
        </Alert>
        <Group>
          <Button variant="default" onClick={() => go('/workers')}>
            Về danh sách worker
          </Button>
        </Group>
      </Page>
    )
  }
  if (mode === 'edit' && !initialized) {
    return (
      <Page title={title}>
        <Loading />
      </Page>
    )
  }

  /** Chọn hãng: điền sẵn model/giá tham chiếu theo preset; đổi hãng thì làm mới form theo hãng. */
  const choose = (key: string) => {
    setSelection(key)
    setTest(null)
    setFormError(null)
    if (key === 'kaggle') {
      setValues((s) => ({ ...s, via: s.via ?? 'browser', kernel: s.kernel ?? KAGGLE_DEFAULT_KERNEL, idle_minutes: s.idle_minutes ?? 30 }))
      setKaggleToken(null)
      setKaggleMintFailed(false)
      setKaggleStep(1)
      return
    }
    if (key === 'runpod') {
      setValues({ port: 8000, idle_minutes: 30, model: '' })
      return
    }
    const chosen = relayPresets.find((p) => p.brand === key)
    if (chosen) {
      setValues({ model: chosen.models[0]?.id ?? '' })
      return
    }
    setValues({})
  }

  const validate = (): string | null => {
    const name = label.trim()
    if (!name || name.length > 100) {
      setNameError('Tên hiển thị bắt buộc, tối đa 100 ký tự.')
      return null
    }
    const slug = slugifyLabel(name)
    if (!SLUG_RE.test(slug)) {
      setNameError('Tên phải tạo được id: bắt đầu bằng chữ thường, chỉ gồm chữ thường, số và "-".')
      return null
    }
    setNameError(null)
    if (kind === 'kaggle') {
      if (!String(values.kernel ?? '').trim()) {
        setFormError('Cần kernel (<user>/<slug>).')
        return null
      }
      if (!String(values.kaggle_api_token ?? '').trim()) {
        setFormError('Tự bật notebook cần Kaggle API token (kaggle.com/settings → API).')
        return null
      }
    }
    if (kind === 'api' && preset?.type === 'anthropic') {
      if (!String(values.api_key ?? '').trim()) {
        setFormError('Anthropic cần API key.')
        return null
      }
    }
    if (kind === 'api' || kind === 'runpod' || kind === 'muse') {
      if (!String(values.model ?? '').trim()) {
        setFormError('Cần một model.')
        return null
      }
    }
    if (kind === 'muse' && !(MUSE_MODELS as readonly string[]).includes(String(values.model ?? '').trim())) {
      setFormError('Model Muse chỉ dùng bản Standard: muse-spark-1.3, muse-wonder-1.0.')
      return null
    }
    if (kind === 'runpod') {
      if (!String(values.runpod_api_key ?? '').trim()) {
        setFormError('Máy RunPod cần RunPod API key (quyền pods:write).')
        return null
      }
      if (!String(values.pod_id ?? '').trim()) {
        setFormError('Cần Pod ID.')
        return null
      }
      if (!String(values.api_key ?? '').trim()) {
        setFormError('Model server trên pod cần API key.')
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
      // Token đã cấp ở Bước 1 (nếu có): backend dùng đúng token đó để tạo worker.
      // Không có token đã cấp thì backend tự sinh token mới như trước.
      if (kaggleToken) out.worker_token = kaggleToken
      // Chỉ gửi model mặc định khi chắc chưa có worker Kaggle mẫu để chép:
      // đã có mẫu thì backend tự chép model của mẫu, gửi kèm sẽ ghi đè mất.
      if (workersLoad.data && !hasKaggleWorker) out.models = [KAGGLE_MAIN_MODEL]
      return out
    }
    if (kind === 'muse') {
      // Backend gán base URL sidecar, khóa và giá 0 (_build_muse_provider).
      out.type = 'muse'
      out.models = [String(values.model).trim()]
    } else if (kind === 'runpod') {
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
      // Giá chỉ đọc theo preset của đúng model đã gõ; giá 0 = chủ chưa điền.
      const m = preset?.models.find((x) => x.id === String(values.model).trim())
      out.price_in = m?.price_in ?? 0
      out.price_out = m?.price_out ?? 0
      if (m?.price_cached !== undefined) out.price_cached = m.price_cached
    }
    if (values.cap !== undefined && values.cap !== null && values.cap !== '') out.monthly_cap = values.cap
    return out
  }

  const submitCreate = async (fromModal: boolean) => {
    const slug = validate()
    if (!slug || !kind) return
    setSaving(true)
    try {
      const res = await createWorker(createBody(slug))
      if (fromModal) {
        setKaggleToken(typeof res?.worker_token === 'string' ? res.worker_token : null)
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
    const name = label.trim()
    if (name.length > 100) {
      setNameError('Tên hiển thị tối đa 100 ký tự.')
      return
    }
    setNameError(null)
    const changes: Values = {}
    if (name !== (worker.label ?? '')) changes.label = name
    if (kind !== 'kaggle') {
      const model = String(values.model ?? '').trim()
      if (model && model !== (worker.models[0] ?? '')) {
        if (kind === 'muse' && !(MUSE_MODELS as readonly string[]).includes(model)) {
          setFormError('Model Muse chỉ dùng bản Standard: muse-spark-1.3, muse-wonder-1.0.')
          return
        }
        changes.models = [model]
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
    }
    if (kind === 'api' || kind === 'runpod' || kind === 'muse') {
      const capKey = capPeriod === 'monthly' ? 'monthly_cap' : 'daily_cap'
      const initialCap =
        capPeriod === 'monthly' ? (worker.api?.caps?.monthly_usd ?? null) : (worker.api?.caps?.daily_usd ?? null)
      const capVal = values.cap ?? null
      if (capVal !== initialCap) changes[capKey] = capVal
    }
    if (!Object.keys(changes).length) {
      go('/workers')
      return
    }
    setSaving(true)
    try {
      const res = await updateWorker(worker.id, changes)
      if (res) {
        setSaved(true)
        setRestartNote(true)
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setSaving(false)
    }
  }

  /** Nút kiểm theo loại. Muse chưa có worker nên chưa có khóa sidecar để
   * probe: kiểm tra sidecar + đăng nhập Meta qua health thay vì /api/providers/test. */
  const runTest = async () => {
    const slug = validate()
    if (!slug || !kind) return
    setBusy(true)
    try {
      if (kind === 'muse') {
        const h = await getMetaHealth()
        setTest({
          ok: h.logged_in && h.reachable,
          detail: h.detail ?? (h.logged_in ? 'Đã đăng nhập Meta.' : 'Chưa đăng nhập Meta.'),
        })
      } else {
        setTest(await testProvider(createBody(slug)))
      }
    } catch (e) {
      notifyError(e)
    } finally {
      setBusy(false)
    }
  }

  const testLabel = kind === 'runpod' ? 'Kiểm tra pod' : kind === 'kaggle' ? 'Kiểm tra notebook' : 'Thử kết nối'

  if (added) {
    return (
      <div className="workers-page">
        <Page title={t('workers.form.title-new')}>
          <Stack>
            <Alert color="teal" title={`Đã thêm worker ${label.trim()}`}>
              {added.next ?? 'Worker đã thêm — khởi động lại gateway để gateway nhận worker mới.'}
            </Alert>
            {typeof added.worker_token === 'string' ? (
              <Stack gap={4}>
                <Text size="sm" fw={600}>
                  Worker token — chỉ hiện một lần, dán vào Kaggle Secrets tên KITE_WORKER_TOKEN:
                </Text>
                <Code block>{added.worker_token}</Code>
              </Stack>
            ) : null}
            {added.warning ? <Alert color="yellow">{added.warning}</Alert> : null}
            {restartNote ? <RestartNote onDone={() => setRestartNote(false)} /> : null}
            <Group justify="flex-end">
              <Button onClick={() => go('/workers')}>Xong</Button>
            </Group>
          </Stack>
        </Page>
      </div>
    )
  }

  if (saved) {
    return (
      <div className="workers-page">
        <Page title={title}>
          <Stack>
            <Alert color="teal" title="Đã lưu">
              Thay đổi sẽ có hiệu lực sau khi gateway khởi động lại.
            </Alert>
            {restartNote ? <RestartNote onDone={() => setRestartNote(false)} /> : null}
            <Group justify="flex-end">
              <Button onClick={() => go('/workers')}>Xong</Button>
            </Group>
          </Stack>
        </Page>
      </div>
    )
  }

  const brandChoices = [
    ...relayPresets.map((p) => ({ key: p.brand, label: p.label, hint: p.note || p.base_url })),
    { key: 'kaggle', label: 'Kaggle', hint: 'GPU T4 x2, miễn phí theo quota tuần' },
    { key: 'runpod', label: 'RunPod', hint: 'Máy GPU thuê theo giờ, tự tắt khi rảnh' },
  ]

  const brandGrid = (
    <SimpleGrid cols={{ base: 2, sm: 3, lg: 4 }}>
      {brandChoices.map((c) => (
        <Card
          key={c.key}
          withBorder
          padding="sm"
          style={{ cursor: 'pointer', borderColor: selection === c.key ? 'var(--mantine-color-indigo-5)' : undefined }}
          onClick={() => choose(c.key)}
        >
          <Text fw={selection === c.key ? 700 : 500} size="sm">
            {c.label}
          </Text>
          <Text size="xs" c="dimmed" lineClamp={2}>
            {c.hint}
          </Text>
        </Card>
      ))}
    </SimpleGrid>
  )

  // Giá chỉ đọc của model API đã gõ (theo preset); giá 0 = chủ chưa điền.
  const priceModel =
    kind === 'api' ? (preset?.models.find((m) => m.id === String(values.model ?? '').trim()) ?? preset?.models[0]) : undefined
  const priceLine =
    kind === 'api' && preset
      ? !priceModel
        ? 'Chưa có giá tham chiếu cho hãng này.'
        : priceModel.price_in === 0 && priceModel.price_out === 0
          ? `Giá: chưa điền — kiểm tra trang giá của ${preset.label} trước khi dùng.`
          : `Giá: ${fmtUsd(priceModel.price_in)} / 1M token vào · ${fmtUsd(priceModel.price_out)} / 1M token ra${
              priceModel.price_cached !== undefined ? ` · cache ${fmtUsd(priceModel.price_cached)}` : ''
            }`
      : kind === 'api' && mode === 'edit' && worker?.api
        ? worker.api.price.input === 0 && worker.api.price.output === 0
          ? 'Giá: chưa điền (giá 0 nghĩa là chủ chưa điền).'
          : `Giá: ${fmtUsd(worker.api.price.input)} / 1M token vào · ${fmtUsd(worker.api.price.output)} / 1M token ra${
              worker.api.price.cached !== undefined && worker.api.price.cached !== null
                ? ` · cache ${fmtUsd(worker.api.price.cached)}`
                : ''
            }`
        : ''

  const modelPlaceholder =
    kind === 'muse' ? 'muse-spark-1.3' : kind === 'runpod' ? 'Model chạy trên pod' : (preset?.models[0]?.id ?? '')

  return (
    <div className="workers-page">
      <Page title={title}>
        <Stack>
          {formError ? <Alert color="red">{formError}</Alert> : null}

          <TextInput
            label="Tên hiển thị"
            description="Tên này sinh ra id kỹ thuật của worker (chữ thường, số, dấu -)."
            placeholder="Kaggle của Thuận"
            required
            maxLength={100}
            value={label}
            onChange={(e) => {
              setLabel(e.currentTarget.value)
              setNameError(null)
            }}
            error={nameError}
          />

          {mode === 'edit' ? (
            <Text size="sm" c="dimmed">
              {worker?.brand ?? ''} · {worker?.type ?? ''}
            </Text>
          ) : (
            <Stack gap={4}>
              <Text fw={600} size="sm">
                Hãng
              </Text>
              {presetsLoad.error ? <Alert color="red">Không tải được danh sách hãng: {presetsLoad.error}</Alert> : null}
              {brandGrid}
            </Stack>
          )}

          {mode === 'new' && !kind ? (
            <Text size="sm" c="dimmed">
              Chọn một hãng để tiếp tục.
            </Text>
          ) : mode === 'new' && kind === 'kaggle' ? (
            <Card withBorder padding="sm">
              <Text size="sm">Cấu hình Kaggle mở trong cửa sổ riêng trên trang Worker.</Text>
              <Button mt="xs" onClick={() => setKaggleStep(1)}>
                Mở cấu hình Kaggle
              </Button>
            </Card>
          ) : kind ? (
            <>
              {kind === 'muse' ? <MetaDeviceBox /> : null}
              {kind === 'kaggle' && mode === 'edit' && !worker?.kaggle ? (
                <Text size="sm" c="dimmed">
                  Worker Kaggle này không có notebook tự bật (không có kernel) — cấu hình kernel ở đây chưa hỗ trợ.
                </Text>
              ) : kind === 'kaggle' ? (
                <KaggleFields values={values} set={set} kernelReadOnly={mode === 'new'} quotaTotalHours={quotaTotalHours} editing={mode === 'edit'} />
              ) : null}
              {kind === 'api' ? (
                <>
                  <PasswordInput
                    label="API key"
                    placeholder={mode === 'edit' ? 'Để trống để giữ key cũ' : undefined}
                    required={mode === 'new' && preset?.type === 'anthropic'}
                    value={values.api_key ?? ''}
                    onChange={(e) => set('api_key')(e.currentTarget.value)}
                    autoComplete="off"
                  />
                  {preset?.type === 'openai' ? (
                    <TextInput label="Base URL" value={preset.base_url} readOnly />
                  ) : null}
                  {mode === 'edit' && worker?.api?.base_url && worker.type === 'openai' ? (
                    <TextInput label="Base URL" value={worker.api.base_url} readOnly />
                  ) : null}
                </>
              ) : null}
              {kind === 'runpod' ? (
                <>
                  <PasswordInput
                    label="RunPod API key"
                    placeholder={mode === 'edit' ? 'Để trống để giữ key cũ' : undefined}
                    required={mode === 'new'}
                    value={values.runpod_api_key ?? ''}
                    onChange={(e) => set('runpod_api_key')(e.currentTarget.value)}
                    autoComplete="off"
                  />
                  <TextInput
                    label="Pod ID"
                    required={mode === 'new'}
                    value={values.pod_id ?? (mode === 'edit' ? (worker?.pod?.id ?? '') : '')}
                    readOnly={mode === 'edit'}
                    onChange={(e) => set('pod_id')(e.currentTarget.value)}
                  />
                  {mode === 'edit' ? (
                    <Text size="sm" c="dimmed">
                      Pod: {worker?.pod?.id ?? ''} · cổng {worker?.pod?.port ?? ''}
                    </Text>
                  ) : (
                    <NumberInput label="Cổng" value={values.port ?? ''} onChange={(v) => set('port')(v === '' ? null : v)} min={0} />
                  )}
                  <PasswordInput
                    label="API key của model server trên pod"
                    description="Khóa để gọi model server đang chạy trên pod."
                    placeholder={mode === 'edit' ? 'Để trống để giữ key cũ' : undefined}
                    required={mode === 'new'}
                    value={values.api_key ?? ''}
                    onChange={(e) => set('api_key')(e.currentTarget.value)}
                    autoComplete="off"
                  />
                </>
              ) : null}
              {kind === 'api' || kind === 'runpod' || kind === 'muse' ? (
                <TextInput
                  label="Model"
                  placeholder={modelPlaceholder}
                  required
                  value={values.model ?? ''}
                  onChange={(e) => set('model')(e.currentTarget.value)}
                />
              ) : null}
              {priceLine ? (
                <Text size="sm" c="dimmed">
                  {priceLine}
                </Text>
              ) : null}
              {kind === 'muse' ? (
                <Text size="sm" c="dimmed">
                  Giá: {fmtUsd(0)} — Muse tính phí theo gói đăng ký Meta, không theo token.
                </Text>
              ) : null}
              {kind === 'runpod' ? (
                <>
                  <NumberInput
                    label="Giá mỗi giờ (USD)"
                    description="Giá thuê pod mỗi giờ máy bật."
                    value={values.price_hour ?? ''}
                    onChange={(v) => set('price_hour')(v === '' ? null : v)}
                    min={0}
                    decimalScale={4}
                  />
                  <NumberInput
                    label="Tự tắt sau (phút)"
                    value={values.idle_minutes ?? ''}
                    onChange={(v) => set('idle_minutes')(v === '' ? null : v)}
                    min={0}
                  />
                </>
              ) : null}
              {kind === 'api' || kind === 'runpod' || kind === 'muse' ? (
                <NumberInput
                  label="Trần chi tiêu USD"
                  description="Trần tháng; để trống là không giới hạn."
                  value={values.cap ?? ''}
                  onChange={(v) => set('cap')(v === '' ? null : v)}
                  min={0}
                  decimalScale={2}
                />
              ) : null}
              <TestResult test={test} />
              <Group justify="space-between">
                {mode === 'new' ? (
                  <Button variant="default" loading={busy} onClick={() => void runTest()}>
                    {testLabel}
                  </Button>
                ) : (
                  <span />
                )}
                <Group gap="xs">
                  <Button variant="default" onClick={() => go('/workers')}>
                    Hủy
                  </Button>
                  {mode === 'new' ? (
                    <Button loading={saving} onClick={() => void submitCreate(false)}>
                      Tạo worker
                    </Button>
                  ) : (
                    <Button loading={saving} onClick={() => void submitEdit()}>
                      Lưu
                    </Button>
                  )}
                </Group>
              </Group>
            </>
          ) : null}
        </Stack>
        {kaggleStep > 0 ? (
          <KaggleCreateModal
            step={kaggleStep as 1 | 2 | 3}
            setStep={(s) => setKaggleStep(s)}
            onClose={() => setKaggleStep(0)}
            onDone={() => {
              setKaggleStep(0)
              go('/workers')
            }}
            label={label}
            setLabel={(v) => {
              setLabel(v)
              setNameError(null)
            }}
            nameError={nameError}
            formError={formError}
            values={values}
            set={set}
            quotaTotalHours={quotaTotalHours}
            token={kaggleToken}
            busy={busy}
            saving={saving}
            test={test}
            onTest={() => void runTest()}
            onCreate={() => void submitCreate(true)}
            restartNote={restartNote}
            onRestartDone={() => setRestartNote(false)}
          />
        ) : null}
      </Page>
    </div>
  )
}
