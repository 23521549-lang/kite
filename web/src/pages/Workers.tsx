// Trang Worker: lưới khung worker — 3 cột desktop, 2 tablet, 1 mobile, mọi
// khung cùng kích thước. Bố cục theo đúng demo moi-truong-kite (§4):
// chấm 9px + tên đậm + chip hãng viền tím + chip trạng thái chữ hoa,
// nhãn "Model" + tên model, ô "Còn lại trong trần" nền #1d1d25 số lớn 18px,
// MỘT công tắc "Bật / tắt" (trái, PATCH enabled — bật/tắt worker trong cấu
// hình; gateway chỉ nạp worker lúc khởi động nên thay đổi chỉ có hiệu lực
// sau khi khởi động lại gateway: khi cấu hình lệch trạng thái gateway đang
// áp dụng, thẻ giữ nhãn trạng thái demo theo enabled (nguồn sự thật cấu
// hình) nhưng chấm chuyển hổ phách và hiện khối "chưa áp dụng" + nút khởi
// động lại ngay tại thẻ, kèm banner ở đầu trang. Pending đọc từ cờ bền của
// BE (restart_needed) nên reload trang không mất; gateway không phản hồi
// thì banner gateway-down hiện kèm nút khởi động lại và badge worker là
// "Chưa rõ" thay vì khẳng định tắt/bật theo gateway) + nút "⋯" (phải, menu:
// Cấu hình + Dừng/Bật ngay (Kaggle/RunPod) + Trình duyệt Kaggle (chỉ Kaggle)
// + Xóa). Các công tắc vận hành (tự bật khi tới chat, Kite tự bấm, nhận việc
// ngay) không nằm trên thẻ nữa mà ở form cấu hình worker (WorkerForm).
// Nút "Tạo worker" mở modal "Tạo worker — chọn hãng" lưới 3×4, 12 nút chỉ
// tên; chọn hãng thì mở modal form "Tạo worker — <hãng>" ngay trên trang
// này (URL /workers/new/<hãng> để deep-link/back-button không vỡ). Menu
// "Cấu hình" mở modal "Cấu hình — <tên>" (URL /workers/<id>).
import './Workers.css'
import { Alert, Button, Card, Group, Menu, Modal, Stack, Text } from '@mantine/core'
import { useEffect, useRef, useState } from 'react'
import { ConfirmButton, Empty, Loading, Page } from '../components/common'
import { useLanguage, useT } from '../i18n'
import { translateBeError } from '../beError.i18n'
import { go } from '../router'
import { useKite } from '../store'
import { attempt, gatewayStatusSignature, notifyError, notifyOk, useLoad, workerState } from '../util'
import type { GpuQuota, ProviderPreset, WorkerPending, WorkerRowExt } from './Workers.api'
import {
  deleteWorker,
  displayModel,
  fmtHours,
  getGpuQuota,
  isRestartConflict,
  listPresets,
  listWorkers,
  openKaggleBrowser,
  setAutoClick,
  setWorkerAuto,
  parseGpuQuota,
  restartGateway,
  runpodHours,
  startWorker,
  stopWorker,
  updateWorker,
  usdCap,
  workerKind,
  workerPendingFromApi,
} from './Workers.api'
import WorkerForm, { DEMO_BRAND_LABELS, demoBrandChoices } from './WorkerForm'
import { WORKER_DEMO_STATE } from './workerDemoState'

/** Nhãn hãng hiển thị theo đúng demo: preset BE ghi "Meta (Muse)" /
 * "xAI (Grok)" / "Anthropic (Claude)" — chip demo chỉ ghi "Meta" / "xAI" /
 * "Anthropic". Chỉ đổi nhãn hiển thị trên thẻ; brand gốc (BE) không đổi,
 * logic nhận diện Meta (isMeta) vẫn dùng brand gốc. */
const DEMO_BRAND_DISPLAY: Record<string, string> = {
  'meta (muse)': 'Meta',
  'xai (grok)': 'xAI',
  'anthropic (claude)': 'Anthropic',
}

function displayBrand(brand: string): string {
  // Nhãn hãng BE trả tiếng Việt ("Tùy chỉnh (host)"…) dịch tại điểm hiện.
  return DEMO_BRAND_DISPLAY[brand.toLowerCase()] ?? translateBeError(brand)
}

/** Modal "Tạo worker — chọn hãng" (demo: hộp 520px, lưới 3 cột × 4 hàng,
 * 12 nút chỉ tên hãng). Chọn hãng thì đóng modal này và mở modal form tạo
 * mới với hãng đã chọn sẵn (URL /workers/new/<hãng>). Danh sách preset chỉ
 * tải khi modal sắp mở (mở thật, deep-link /workers/new, hoặc rê chuột/focus
 * vào nút "Tạo worker" — `prefetch`): trước đây modal luôn mounted nên
 * /api/provider-presets bắn ngay lúc vào trang dù người dùng không tạo
 * worker. Tải một lần rồi giữ (latch `wanted`), mở lại không tải lại. */
function CreateBrandModal({
  opened,
  prefetch = false,
  onClose,
  onPick,
}: {
  opened: boolean
  prefetch?: boolean
  onClose: () => void
  onPick: (brand: string) => void
}) {
  const t = useT()
  // Deep-link /workers/new mounted với opened=true: wanted đúng ngay từ
  // khung hình đầu để lưới hiện khung xương thay vì 2 nút Kaggle/RunPod
  // lóe lên một khung hình trước khi effect chạy.
  const [wanted, setWanted] = useState(opened || prefetch)
  useEffect(() => {
    if (opened || prefetch) setWanted(true)
  }, [opened, prefetch])
  const presetsLoad = useLoad(
    () => (wanted ? listPresets() : Promise.resolve({ presets: [] as ProviderPreset[] })),
    [wanted],
  )
  const choices = demoBrandChoices(presetsLoad.data?.presets ?? [])
  // Focus đầu modal: lưới hãng về sau khung xương nên FocusTrap kích
  // hoạt trước khi nút hãng render và focus rơi vào nút đóng X; danh
  // sách về thì đưa focus vào nút hãng đầu (một lần mỗi lần mở).
  const brandGridRef = useRef<HTMLDivElement>(null)
  const brandFocusedRef = useRef(false)
  useEffect(() => {
    if (!opened) {
      brandFocusedRef.current = false
      return
    }
    if (!brandFocusedRef.current && choices.length > 2) {
      const first = brandGridRef.current?.querySelector<HTMLElement>('.brand-pick')
      if (first) {
        brandFocusedRef.current = true
        first.focus()
      }
    }
  }, [opened, choices.length])
  return (
    <Modal
      opened={opened}
      onClose={onClose}
      title={t('workers.create.choose-brand-title')}
      size={520}
      centered
      classNames={{
        content: 'worker-modal-content',
        header: 'worker-modal-header',
        title: 'worker-modal-title',
        close: 'worker-modal-close',
        overlay: 'worker-modal-overlay',
        body: 'worker-modal-body',
      }}
    >
      {presetsLoad.error ? (
        <Text size="sm" c="red" mb="sm">
          {t('workers.create.brand-load-error', { error: presetsLoad.error })}
        </Text>
      ) : null}
      {wanted && presetsLoad.loading ? (
        <div className="brand-grid brand-grid-loader" role="status" aria-label={t('common.loading')}>
          {[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((i) => (
            <span key={i} className="brand-pick brand-skel" aria-hidden="true" />
          ))}
        </div>
      ) : (
        <div className="brand-grid" ref={brandGridRef}>
          {choices.map((c) => (
            <button
              key={c.key}
              type="button"
              className="brand-pick"
              onClick={() => onPick(c.key)}
            >
              {c.label}
            </button>
          ))}
        </div>
      )}
    </Modal>
  )
}

/** Khung xương lưới thẻ worker lúc /api/workers chưa trả (Việc 4): hiện hình
 * đúng lưới thẻ thật (đầu thẻ, model, ô số liệu, chân thẻ) thay vòng quay
 * "Đang tải...", tiêu đề + nút Tạo worker hiện ngay ở Page ngoài. Sáu thẻ
 * giữ chỗ (2 hàng desktop); dữ liệu về thì lưới thật nhường chỗ, danh sách
 * rỗng hiện trạng thái trống ngay. Class chứa "loader" để cổng settled của
 * e2e nhận diện đang tải (test_web_pages SETTLE_SCRIPT). */
function WorkersSkeleton() {
  const t = useT()
  return (
    <div className="workers-grid workers-skeleton-loader" role="status" aria-label={t('common.loading')}>
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div key={i} className="worker-card worker-skel-card" aria-hidden="true">
          <div className="worker-skel-head">
            <span className="worker-skel-dot" />
            <span className="worker-skel-bar worker-skel-name" />
            <span className="worker-skel-bar worker-skel-badge" />
          </div>
          <span className="worker-skel-bar worker-skel-label" />
          <span className="worker-skel-bar worker-skel-model" />
          <div className="worker-skel-stat">
            <span className="worker-skel-bar worker-skel-stat-k" />
            <span className="worker-skel-bar worker-skel-stat-v" />
          </div>
          <div className="worker-skel-foot">
            <span className="worker-skel-switch" />
            <span className="worker-skel-bar worker-skel-switch-label" />
            <span className="worker-skel-dots" />
          </div>
        </div>
      ))}
    </div>
  )
}

/** Công tắc kiểu demo: checkbox 34×20 tự vẽ (không dùng Mantine Switch),
 * nhãn tĩnh bên phải. Handler và state giữ nguyên như cũ. Khóa khi đang gửi
 * PATCH hoặc đang khởi động lại gateway để hai lần gạt không đua nhau. */
function WorkerSwitch({
  label,
  checked,
  onChange,
  ariaLabel,
  disabled = false,
}: {
  label: string
  checked: boolean
  onChange: (on: boolean) => void
  ariaLabel: string
  disabled?: boolean
}) {
  return (
    <label className="worker-switch">
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={(e) => onChange(e.currentTarget.checked)}
      />
      <span className="worker-switch-label">{label}</span>
    </label>
  )
}

/** Nhịp poll lưới an toàn của /api/workers. Trạng thái sống trên thẻ
 * (alive/busy/running/draining/model đang nạp/in_gateway) đều suy từ
 * gateway /status mà WS đã đẩy mỗi khi đổi (gatewayStatusSignature) nên
 * trang tải lại ngay theo sự kiện WS; poll 15s chỉ còn bắt số liệu không
 * nằm trong status: chi tiêu sổ cái (đổi khi relay tính tiền giữa task
 * dài) và cấu hình sửa ngoài giao diện. Trước đây poll 5s bất kể WS. */
const WORKERS_POLL_MS = 15000

export default function Workers({ parts }: { parts: string[] }) {
  const t = useT()
  const { data, error, reload } = useLoad(listWorkers, [], WORKERS_POLL_MS)
  // Quota GPU chỉ có nghĩa khi có worker Kaggle: chưa biết danh sách (data
  // chưa về) hoặc không có Kaggle thì không bắn request nào (fn trả {} tại
  // chỗ, không ra mạng); hasKaggle lật true thì deps đổi → tải ngay + poll
  // 60s như cũ. Trước đây quota bắn ngay lúc vào trang qua /api/overview
  // kể cả khi không có worker Kaggle nào.
  const hasKaggle = data?.workers.some((w) => workerKind(w) === 'kaggle') ?? false
  const quota = useLoad(
    () => (hasKaggle ? getGpuQuota() : Promise.resolve({} as GpuQuota)),
    [hasKaggle],
    60000,
  )
  // quota.loading chỉ bật sau effect của useLoad chạy (sau khung hình đầu
  // tiên thẻ hiện) nên ô quota cần mốc settled riêng theo "epoch" hasKaggle:
  // hasKaggle vừa lật true là pending ngay, tới khi lần tải quota đầu tiên
  // của epoch đó xong (kể cả lỗi — lúc đó "chưa đọc được" là sự thật).
  const [quotaSettled, setQuotaSettled] = useState(false)
  const quotaSawLoadingRef = useRef(false)
  useEffect(() => {
    quotaSawLoadingRef.current = false
    setQuotaSettled(false)
  }, [hasKaggle])
  useEffect(() => {
    if (!hasKaggle) return
    if (quota.loading) {
      quotaSawLoadingRef.current = true
      return
    }
    // Chỉ settled khi đã thấy một vòng loading thật của epoch này kết thúc
    // (loading false của epoch trước không tính).
    if (quotaSawLoadingRef.current && quota.data !== undefined) setQuotaSettled(true)
  }, [hasKaggle, quota.loading, quota.data])
  const quotaPending = hasKaggle && !quotaSettled
  const [createOpen, setCreateOpen] = useState(false)
  const [createPrefetch, setCreatePrefetch] = useState(false)
  // Worker vừa gạt công tắc mà PATCH trả restart_needed: khi gateway không
  // trả lời, in_gateway không kết luận được lệch nên trang dựa vào dấu này
  // để hiện "chưa áp dụng" (gateway lên lại thì lệch enabled/in_gateway tự
  // quyết, dấu cũ không còn tác dụng).
  const [savedPending, setSavedPending] = useState<ReadonlySet<string>>(new Set())
  const [restartBusy, setRestartBusy] = useState(false)
  // Hai lần tải lại trễ sau restart (4s/9s) giữ id để hủy khi rời trang —
  // không bắn fetch cho hook đã unmount.
  const restartTimersRef = useRef<number[]>([])
  useEffect(
    () => () => {
      for (const id of restartTimersRef.current) window.clearTimeout(id)
      restartTimersRef.current = []
    },
    [],
  )
  // Message 409 của BE (kèm id task đang chạy) khi restart bị chặn.
  const [restartConflict, setRestartConflict] = useState<string | null>(null)
  // Làm mới theo sự kiện WS: chữ ký status đổi thật (worker lên/xuống/bận/
  // rảnh, gateway lên/xuống) thì tải lại /api/workers ngay; lần đầu chỉ ghi
  // mốc (lần tải đầu của trang đã gồm status phía server). WS nối lại sau
  // đứt quãng cũng tải lại một lần để bù khoảng mù.
  const liveStatus = useKite((s) => s.status)
  const liveGatewayUp = useKite((s) => s.gatewayUp)
  const liveConnected = useKite((s) => s.connected)
  const statusSig = gatewayStatusSignature(liveStatus, liveGatewayUp)
  const seenSigRef = useRef<string | null>(null)
  useEffect(() => {
    if (seenSigRef.current === null) {
      seenSigRef.current = statusSig
      return
    }
    if (seenSigRef.current !== statusSig) {
      seenSigRef.current = statusSig
      reload()
    }
  }, [statusSig, reload])
  const wasConnectedRef = useRef(liveConnected)
  useEffect(() => {
    if (liveConnected && !wasConnectedRef.current) reload()
    wasConnectedRef.current = liveConnected
  }, [liveConnected, reload])
  // Form tạo/sửa là modal trên trang này, URL giữ vai trò deep-link:
  // /workers/new/<hãng> mở modal form của hãng đó (Kaggle mở thẳng modal
  // 2 bước), /workers/new không hãng (hoặc hãng lạ) mở modal chọn hãng,
  // /workers/<id> mở modal Cấu hình của worker đó. Đóng modal = về /workers.
  // Form tạo mở ngay cả khi danh sách chưa tải xong (form tự tải dữ liệu của
  // nó); form sửa cần hàng worker nên chờ data về như trước.
  const routeNew = parts[0] === 'new'
  const routeBrand = routeNew ? parts[1] : undefined
  const validBrand = routeBrand !== undefined && routeBrand in DEMO_BRAND_LABELS ? routeBrand : undefined
  const editing = data && parts[0] && !routeNew ? data.workers.find((w) => w.id === parts[0]) : undefined
  // Đóng modal form thì focus quay về nút đã mở nó: form tạo về nút
  // "Tạo worker", form sửa về nút ⋯ của thẻ worker đó. Không dựa vào
  // returnFocus của Mantine ở đây: nút hãng đã bấm để mở form tạo bị
  // gỡ khỏi DOM khi modal chọn hãng đóng, Mantine trả focus về phần tử
  // đã mất nên focus rơi về body và người dùng bàn phím mất vị trí.
  const restoreFormFocus = (workerId?: string) => {
    requestAnimationFrame(() => {
      const target =
        (workerId
          ? document.querySelector<HTMLElement>(`[data-kite-worker-menu="${workerId}"]`)
          : null) ?? document.querySelector<HTMLElement>('[data-kite-create-worker]')
      target?.focus()
    })
  }
  const closeForm = () => {
    const workerId = editing?.id
    go('/workers')
    // Đóng form cũng tải lại danh sách: công tắc "Bật / tắt" trong form
    // sửa đổi enabled ngay (PATCH), thẻ phải thấy pending/"Đã tắt" ngay
    // khi đóng thay vì chờ nhịp poll 15s.
    reload()
    restoreFormFocus(workerId)
  }
  const doneForm = () => {
    const workerId = editing?.id
    go('/workers')
    reload()
    restoreFormFocus(workerId)
  }

  const workers = data?.workers ?? []
  const gatewayReachable = data ? (data.gateway_reachable ?? data.gateway_up) : false
  // Pending đọc từ cờ bền của BE (restart_needed từng hàng): reload trang hay
  // gateway đang tắt đều không mất. savedPending chỉ còn là dự phòng cho BE
  // cũ không trả cờ (hàng không có restart_needed dạng boolean).
  const pendingOf = (w: WorkerRowExt): WorkerPending =>
    workerPendingFromApi(w, gatewayReachable) ??
    (typeof w.restart_needed !== 'boolean' && !gatewayReachable && savedPending.has(w.id)
      ? w.enabled
        ? 'enable'
        : 'disable'
      : null)
  const pendingWorkers = workers.filter((w) => pendingOf(w) !== null)
  // Cờ toàn cục của BE còn bao cả worker đã xóa mà gateway còn nạp (không còn
  // thẻ để hiện pending) — banner vẫn phải hiện nút khởi động lại.
  const restartNeeded = data !== undefined && (pendingWorkers.length > 0 || data.restart_needed === true)
  // 409 cũ chỉ còn giá trị khi vẫn còn việc khởi động lại đang chờ (pending
  // hoặc gateway đang tắt): cấu hình đổi thêm (gạt công tắc khác) hoặc lệch
  // tự hết (gateway được khởi động lại ở nơi khác) thì message + nút ép cũ
  // phải biến mất, không hiện lại ở lần pending sau.
  const activeConflict = restartNeeded || !gatewayReachable ? restartConflict : null

  /** Khởi động lại gateway để áp dụng cấu hình (POST /api/system/restart).
   * 409 (đang có task chạy) thì hiện nguyên message của BE + nút "Vẫn khởi
   * động lại" có xác nhận riêng — không bao giờ tự force lặng lẽ. Thành công
   * thì làm mới danh sách (poll 5s + hai lần tải lại trễ để bắt gateway vừa
   * lên); lệch enabled/in_gateway hết thì banner + khối trên thẻ tự ẩn. */
  async function restartGatewayNow(force: boolean) {
    setRestartBusy(true)
    try {
      const res = await restartGateway(force)
      if (res.ok === false) {
        notifyError(res.error ?? t('workers.restart.failed'))
        return
      }
      setRestartConflict(null)
      setSavedPending(new Set())
      notifyOk(res.queued ? t('workers.restart.requested') : t('workers.restart.done'))
      reload()
      restartTimersRef.current.push(window.setTimeout(() => reload(), 4000))
      restartTimersRef.current.push(window.setTimeout(() => reload(), 9000))
    } catch (e) {
      if (!force && isRestartConflict(e)) {
        setRestartConflict(e.message)
        return
      }
      notifyError(e)
    } finally {
      setRestartBusy(false)
    }
  }

  const renderRestartAction = (applyLabel: string) =>
    activeConflict ? (
      <>
        <Text size="sm" mb="xs">
          {activeConflict}
        </Text>
        <ConfirmButton
          size="xs"
          color="red"
          label={restartBusy ? t('workers.restart.restarting') : t('workers.restart.force')}
          title={t('workers.restart.force-title')}
          message={t('workers.restart.force-message')}
          confirmLabel={t('workers.restart.force')}
          busyLabel={t('workers.restart.restarting')}
          loading={restartBusy}
          onConfirm={() => restartGatewayNow(true)}
        />
      </>
    ) : (
      <ConfirmButton
        size="xs"
        className="worker-btn-primary"
        label={restartBusy ? t('workers.restart.restarting') : applyLabel}
        title={t('workers.restart.confirm-title')}
        message={t('workers.restart.confirm-message')}
        confirmLabel={t('workers.restart.confirm')}
        busyLabel={t('workers.restart.restarting')}
        loading={restartBusy}
        onConfirm={() => restartGatewayNow(false)}
      />
    )

  return (
    <div className="workers-page">
      <Page
        title={t('workers.title')}
        actions={
          <Button
            className="worker-btn-primary"
            data-kite-create-worker=""
            onMouseEnter={() => setCreatePrefetch(true)}
            onFocus={() => setCreatePrefetch(true)}
            onClick={() => setCreateOpen(true)}
          >
            {t('workers.create')}
          </Button>
        }
      >
        {!data ? (
          // Chưa có dữ liệu: lỗi thì Alert như cũ, đang tải thì khung xương
          // lưới thẻ (tiêu đề + nút Tạo worker ở Page đã hiện ngay).
          error ? (
            <Loading error={error} onRetry={reload} />
          ) : (
            <WorkersSkeleton />
          )
        ) : (
          <>
            {!gatewayReachable ? (
              <Alert color="red" className="workers-gateway-down-banner">
                <Text size="sm" mb="xs">
                  {t('workers.gateway-down')}
                </Text>
                {renderRestartAction(t('workers.restart.gateway'))}
              </Alert>
            ) : null}
            {restartNeeded ? (
              <Alert color="yellow" title={t('workers.restart.pending-title')} className="workers-restart-banner">
                <Text size="sm" mb="xs">
                  {pendingWorkers.length
                    ? t('workers.restart.pending-body', { names: pendingWorkers.map((w) => w.label || w.id).join(', ') })
                    : t('workers.restart.pending-body-generic')}
                </Text>
                {renderRestartAction(t('workers.restart.apply'))}
              </Alert>
            ) : null}
            {workers.length ? (
              <div className="workers-grid">
                {workers.map((w) => (
                  <WorkerCard
                    key={w.id}
                    worker={w}
                    gatewayReachable={gatewayReachable}
                    quotaDetail={quota.data?.[w.id]?.detail}
                    quotaPending={quotaPending}
                    pending={pendingOf(w)}
                    restartBusy={restartBusy}
                    restartConflict={activeConflict}
                    onRestart={(force) => void restartGatewayNow(force)}
                    onSavedPending={(id) => {
                      setSavedPending((prev) => new Set(prev).add(id))
                      // Cấu hình vừa đổi: 409 của lần restart trước không còn
                      // mô tả đúng tình trạng task hiện tại.
                      setRestartConflict(null)
                    }}
                    onChanged={reload}
                    onBrowser={() => {
                      // Demo: "Trình duyệt Kaggle" mở notebook rồi chuyển
                      // sang trang Trình duyệt (không mở modal). Mở lỗi thì
                      // trang Trình duyệt tự thử mở lại và báo lỗi tại đó.
                      void attempt(() => openKaggleBrowser(w.id)).then(() => go('/browser'))
                    }}
                  />
                ))}
              </div>
            ) : (
              <Empty>{t('workers.empty')}</Empty>
            )}
          </>
        )}
        <CreateBrandModal
          opened={createOpen || (routeNew && !validBrand)}
          prefetch={createPrefetch}
          onClose={() => {
            setCreateOpen(false)
            if (routeNew) go('/workers')
            restoreFormFocus()
          }}
          onPick={(brand) => {
            setCreateOpen(false)
            go(`/workers/new/${brand}`)
          }}
        />
        {validBrand ? (
          <WorkerForm
            key={`new-${validBrand}`}
            mode="new"
            initialBrand={validBrand}
            onClose={closeForm}
            onDone={doneForm}
          />
        ) : null}
        {editing ? (
          <WorkerForm key={editing.id} mode="edit" workerId={editing.id} onClose={closeForm} onDone={doneForm} />
        ) : null}
      </Page>
    </div>
  )
}

function WorkerCard({
  worker: w,
  gatewayReachable,
  quotaDetail,
  quotaPending,
  pending,
  restartBusy,
  restartConflict,
  onRestart,
  onSavedPending,
  onChanged,
  onBrowser,
}: {
  worker: WorkerRowExt
  gatewayReachable: boolean
  quotaDetail?: string
  quotaPending: boolean
  pending: WorkerPending
  restartBusy: boolean
  restartConflict: string | null
  onRestart: (force: boolean) => void
  onSavedPending: (id: string) => void
  onChanged: () => void
  onBrowser: () => void
}) {
  const t = useT()
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [starting, setStarting] = useState(false)
  const [toggling, setToggling] = useState(false)
  const st = workerState(w)
  const kind = workerKind(w)
  const label = w.label || w.id
  const demo = WORKER_DEMO_STATE[st.key]
  // Gateway không trả lời: phía gateway của worker là "chưa rõ" — badge không
  // được khẳng định "Đã tắt"/"Đang chạy" theo gateway (F-C1). Công tắc thẻ
  // vẫn theo enabled trong cấu hình, khối pending (cờ bền của BE) vẫn hiện.
  const gatewayUnknown = w.gateway_state === 'unknown' || !gatewayReachable

  /** Công tắc trên thẻ theo demo sống (Pha 2 đối chiếu: thẻ Kaggle có
   * "Tự bật khi tới chat" + "Kite tự bấm", thẻ RunPod "Tự bật khi tới
   * chat", thẻ API "Bật / tắt" — catalog §4 ghi đơn giản một công tắc
   * "Bật / tắt" cho mọi thẻ nhưng demo sống là chuẩn). "Bật / tắt" của
   * Kaggle/RunPod (enabled trong cấu hình) chuyển vào form Cấu hình để
   * không mất khả năng tắt/bật cấu hình; PATCH enabled vẫn trả
   * restart_needed và thẻ hiện khối "chưa áp dụng" như trước. */
  async function toggleEnabled(on: boolean) {
    if (toggling) return
    setToggling(true)
    try {
      const res = await attempt(() => updateWorker(w.id, { enabled: on }), t('workers.saved'))
      if (res?.restart_needed) onSavedPending(w.id)
      onChanged()
    } finally {
      setToggling(false)
    }
  }

  async function toggleAuto(on: boolean) {
    if (toggling) return
    setToggling(true)
    try {
      await attempt(() => setWorkerAuto(w.id, on))
      onChanged()
    } finally {
      setToggling(false)
    }
  }

  async function toggleAutoClick(on: boolean) {
    if (toggling) return
    if (on && !window.confirm(t('workers.auto-click-confirm'))) {
      onChanged()
      return
    }
    setToggling(true)
    try {
      await attempt(() => setAutoClick(w.id, on))
      onChanged()
    } finally {
      setToggling(false)
    }
  }

  async function togglePower() {
    if (starting) return
    setStarting(true)
    try {
      await attempt(() => (w.alive ? stopWorker(w.id) : startWorker(w.id)))
    } finally {
      setStarting(false)
      onChanged()
    }
  }

  async function confirmDelete() {
    setDeleting(true)
    try {
      await deleteWorker(w.id)
      setDeleteOpen(false)
      onChanged()
    } catch (e) {
      notifyError(e)
    } finally {
      setDeleting(false)
    }
  }

  return (
    <Card withBorder padding="md" className="worker-card">
      <div className="worker-head">
        <span className={`worker-dot ${pending ? 'run' : gatewayUnknown ? 'off' : demo.cls}`} />
        <span className="worker-name">{label}</span>
        <span className="worker-brand-badge">{displayBrand(w.brand)}</span>
        {/* Nhãn trạng thái là 1 trong 4 nhãn demo, suy từ enabled + trạng
            thái gateway qua workerState (enabled=false → "Đã tắt" kể cả khi
            switch.on còn bật); pending thể hiện bằng chấm hổ phách + khối
            "chưa áp dụng" bên dưới. Riêng khi gateway không trả lời, nhãn là
            "Chưa rõ": không khẳng định trạng thái phía gateway khi chưa biết. */}
        <span className={`worker-status-badge ${gatewayUnknown ? 'off' : demo.cls}`}>
          {gatewayUnknown ? t('workers.state.unknown') : t(demo.labelKey)}
        </span>
      </div>

      <div className="worker-model-label">{t('workers.card.model')}</div>
      <div className="worker-model workers-mono">{displayModel(w)}</div>

      <MetricCell worker={w} quotaDetail={quotaDetail} quotaPending={quotaPending} />

      {pending ? (
        <div className="worker-pending">
          <div className="worker-pending-text">
            {t(
              gatewayUnknown
                ? pending === 'enable'
                  ? 'workers.pending.enable-unknown'
                  : 'workers.pending.disable-unknown'
                : pending === 'enable'
                  ? 'workers.pending.enable'
                  : pending === 'disable-switch-off'
                    ? 'workers.pending.disable-switch-off'
                    : 'workers.pending.disable',
            )}
          </div>
          {restartConflict ? (
            <>
              <div className="worker-pending-conflict">{restartConflict}</div>
              <ConfirmButton
                size="xs"
                color="red"
                className="worker-pending-btn"
                label={restartBusy ? t('workers.restart.restarting') : t('workers.restart.force')}
                title={t('workers.restart.force-title')}
                message={t('workers.restart.force-message')}
                confirmLabel={t('workers.restart.force')}
                busyLabel={t('workers.restart.restarting')}
                loading={restartBusy}
                onConfirm={() => onRestart(true)}
              />
            </>
          ) : (
            <ConfirmButton
              size="xs"
              className="worker-btn-primary worker-pending-btn"
              label={restartBusy ? t('workers.restart.restarting') : t('workers.restart.apply')}
              title={t('workers.restart.confirm-title')}
              message={t('workers.restart.confirm-message')}
              confirmLabel={t('workers.restart.confirm')}
              busyLabel={t('workers.restart.restarting')}
              loading={restartBusy}
              onConfirm={() => onRestart(false)}
            />
          )}
        </div>
      ) : null}

      <div className="worker-card-foot">
        <div className="worker-switches">
          {kind === 'api' ? (
            <WorkerSwitch
              label={t('workers.card.switch-on-off')}
              checked={w.enabled}
              disabled={toggling || restartBusy}
              onChange={(on) => void toggleEnabled(on)}
              ariaLabel={t('workers.card.switch-on-off-aria', { name: label })}
            />
          ) : (
            <>
              <WorkerSwitch
                label={t('workers.card.switch-auto')}
                checked={w.switch.auto}
                disabled={toggling || restartBusy}
                onChange={(on) => void toggleAuto(on)}
                ariaLabel={t('workers.card.switch-auto-aria', { name: label })}
              />
              {kind === 'kaggle' ? (
                <WorkerSwitch
                  label={t('workers.switch.auto-click')}
                  checked={w.kaggle?.auto_click ?? false}
                  disabled={toggling || restartBusy}
                  onChange={(on) => void toggleAutoClick(on)}
                  ariaLabel={t('workers.card.switch-autoclick-aria', { name: label })}
                />
              ) : null}
            </>
          )}
        </div>
        <Menu position="top-end" withinPortal>
          <Menu.Target>
            <button type="button" className="worker-dots" data-kite-worker-menu={w.id} aria-label={t('workers.card.options-aria', { name: label })}>
              ⋯
            </button>
          </Menu.Target>
          <Menu.Dropdown className="worker-menu-dropdown">
            <Menu.Item className="worker-menu-item" onClick={() => go(`/workers/${w.id}`)}>
              {t('workers.configure')}
            </Menu.Item>
            {kind === 'kaggle' || kind === 'runpod' ? (
              <Menu.Item className="worker-menu-item" disabled={starting} onClick={() => void togglePower()}>
                {w.alive ? t('workers.stop') : t('workers.start-now')}
              </Menu.Item>
            ) : null}
            {kind === 'kaggle' ? (
              <Menu.Item className="worker-menu-item" onClick={onBrowser}>
                {t('workers.kaggle-browser-btn')}
              </Menu.Item>
            ) : null}
            <Menu.Divider className="worker-menu-divider" />
            <Menu.Item className="worker-menu-item danger" onClick={() => setDeleteOpen(true)}>
              {t('workers.card.delete')}
            </Menu.Item>
          </Menu.Dropdown>
        </Menu>
      </div>

      <Modal
        opened={deleteOpen}
        onClose={() => setDeleteOpen(false)}
        title={t('workers.card.delete-title', { name: label })}
        centered
        size={420}
        classNames={{
          content: 'worker-delete-content',
          header: 'worker-delete-header',
          title: 'worker-delete-title',
          close: 'worker-delete-close',
          overlay: 'worker-delete-overlay',
          body: 'worker-delete-body',
        }}
      >
        <Stack>
          <Text size="sm" className="worker-delete-desc">
            {t('workers.card.delete-desc')}
          </Text>
          <Group justify="flex-end">
            <Button variant="default" className="worker-btn-secondary" onClick={() => setDeleteOpen(false)}>
              {t('workers.cancel')}
            </Button>
            <Button color="red" className="worker-btn-danger" disabled={deleting} aria-busy={deleting} onClick={() => void confirmDelete()}>
              {deleting ? t('common.deleting') : t('workers.card.delete-worker')}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Card>
  )
}

/** Đúng một ô số liệu theo loại worker, kiểu demo (.stat): nền #1d1d25,
 * nhãn nhỏ + số lớn 18px. USD theo đúng demo money(): "$" + 2 chữ số thập
 * phân dấu chấm; giờ theo fmtHours (dấu phẩy kiểu Việt Nam, như demo). */
function MetricCell({ worker: w, quotaDetail, quotaPending }: { worker: WorkerRowExt; quotaDetail?: string; quotaPending: boolean }) {
  const t = useT()
  const { language } = useLanguage()
  const kind = workerKind(w)
  if (kind === 'kaggle') {
    // Quota tải sau danh sách (chỉ khi có worker Kaggle): lúc chờ, ô số
    // liệu hiện thanh khung xương thay chữ "chưa đọc được" lóe lên rồi
    // đổi thành số thật.
    if (quotaPending && quotaDetail === undefined) {
      return (
        <div className="worker-stat" aria-hidden="true">
          <span className="worker-skel-bar worker-skel-stat-k" />
          <span className="worker-skel-bar worker-skel-stat-v" />
        </div>
      )
    }
    const parsed = parseGpuQuota(quotaDetail)
    if (parsed) {
      const pct = Math.round((parsed.remaining / parsed.total) * 100)
      return (
        <div className="worker-stat">
          <div className="worker-stat-k">{t('workers.card.gpu-quota-left')}</div>
          <div className="worker-stat-v">
            {fmtHours(parsed.remaining, language)} <small>· {pct}%</small>
          </div>
          <div className="worker-stat-bar">
            <i style={{ width: `${pct}%` }} />
          </div>
        </div>
      )
    }
    // Không đọc được quota vẫn phải có đúng 1 hộp số liệu trên thẻ (bất biến
    // thẻ Worker): hộp .worker-stat như nhánh đọc được. Chữ hiện là nhãn
    // i18n "chưa đọc được"; chi tiết của gateway (chuỗi BE) giữ ở title để
    // vẫn tra được, dịch theo ngôn ngữ như mọi chữ lỗi BE (Luật 8).
    return (
      <div className="worker-stat">
        <div className="worker-stat-k">{t('workers.card.gpu-quota-left')}</div>
        <div className="worker-stat-v" title={quotaDetail ? translateBeError(quotaDetail) : undefined}>
          {t('workers.card.quota-unread')}
        </div>
      </div>
    )
  }
  if (kind === 'runpod') {
    const hours = runpodHours(w)
    return (
      <div className="worker-stat">
        <div className="worker-stat-k">{t('workers.card.cap-left')}</div>
        <div className="worker-stat-v">
          {hours ? (
            <>
              {fmtHours(hours.remaining, language)} <small>/ {fmtHours(hours.total, language)}</small>
            </>
          ) : (
            t('workers.card.no-cap')
          )}
        </div>
      </div>
    )
  }
  const cap = usdCap(w)
  return (
    <div className="worker-stat">
      <div className="worker-stat-k">{t('workers.card.cap-left')}</div>
      <div className="worker-stat-v">
        {cap ? (
          <>
            ${Math.max(0, cap.cap - cap.spent).toFixed(2)}{' '}
            <small>/ ${Number.isInteger(cap.cap) ? cap.cap : cap.cap.toFixed(2)}</small>
          </>
        ) : (
          t('workers.card.no-cap')
        )}
      </div>
    </div>
  )
}
