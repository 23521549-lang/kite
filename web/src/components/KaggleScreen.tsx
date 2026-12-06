// Trình duyệt Kite kiểu Claude: thanh tab + thanh địa chỉ đứng yên, khung web
// lấp đầy khung chính; chỉ nội dung web bên trong cuộn (cuộn trong Chromium xa,
// khung hình JPEG gửi về qua WebSocket). Không có hàng điều khiển Kite bên trong
// trình duyệt — không chọn worker, không "Kite tự bấm". "Quên đăng nhập" có nút
// riêng ở khu vực trạng thái "Chưa kết nối" (wave 2): gọi POST
// /api/browser/forget sau khi hỏi bằng confirm (xem forgetLogin).
// Mở trang chỉ ẩn trình duyệt đi: unmount gửi {t:'hide'} để BE dừng screencast
// nhưng giữ Chromium + phiên đăng nhập chạy nền (xem Browser.api.ts); chỉ
// "Dừng trình duyệt" (có xác nhận) mới gửi {t:'close'} để dừng thật.
// Khung hiện là mở trình duyệt thật ngay (effect "Mở trình duyệt thật ngay
// khi khung hiện" bên dưới): hỏi trạng thái trước — đang mở thì để yên trang
// đang hiện; chưa mở thì POST mở kaggle.com thật (chưa có worker) hoặc mở
// notebook của worker, rồi nối WebSocket như luồng cũ. Thẻ "Đăng nhập
// Kaggle" ở overlay chỉ còn là trạng thái chờ/lỗi, không phải form đăng nhập.
import { ActionIcon, Button, Modal, TextInput, Tooltip } from '@mantine/core'
import { IconArrowLeft, IconArrowRight, IconGlobe, IconLock, IconPlus, IconRefresh, IconX } from '@tabler/icons-react'
import { useEffect, useRef, useState } from 'react'
import { useT } from '../i18n'
import { refusedRollback, syncHistory, syncNote } from '../pages/browserTabSync'
import { go } from '../router'
import { displayErrorText } from '../util'
import {
  BASE_VIEWPORT_HEIGHT,
  BASE_VIEWPORT_WIDTH,
  KAGGLE_HOME,
  browserConnected,
  ensureBrowserConnection,
  fetchBrowserStatus,
  forgetBrowserLogin,
  openBrowser,
  openWorkerBrowser,
  reconnectBrowser,
  resolveAddress,
  sendBrowser,
  subscribeBrowser,
  tabTitleFromUrl,
  type BrowserStatus,
} from '../pages/Browser.api'
import './KaggleScreen.css'

type BrowserTab = {
  id: string
  title: string
  url: string
  input: string
  back: string[]
  forward: string[]
  blank: boolean
  // Ghi chú của riêng tab này (lỗi điều hướng, trang bị chặn…): tab trống
  // không bao giờ hiện note lỗi của tab Kaggle.
  note: string
  // Ghi chú do BE gửi (true) hay FE tự đặt khi chặn trang ở thanh địa chỉ
  // (false): trạng thái sạch chỉ được xóa ghi chú của BE, ghi chú FE đặt
  // phải ở lại cho người dùng đọc (xem syncNote).
  noteFromBe: boolean
}

let nextTabId = 0
const newTabId = () => `tab-${++nextTabId}`

// Tieu de tab dau theo demo (desktop-trinh-duyet.png): "Dang nhap — Kaggle".
// Khi da noi, effect status ben duoi van doi tieu de theo trang that (logic cu).
function kaggleTab(title: string): BrowserTab {
  return { id: newTabId(), title, url: KAGGLE_HOME, input: KAGGLE_HOME, back: [], forward: [], blank: false, note: '', noteFromBe: false }
}

function blankTab(title: string): BrowserTab {
  return { id: newTabId(), title, url: '', input: '', back: [], forward: [], blank: true, note: '', noteFromBe: false }
}

// URL nội bộ của Chromium khi trang lỗi: không bao giờ hiện lên thanh địa chỉ.
const isInternalUrl = (url: string) => url.startsWith('chrome-error://') || url.startsWith('chrome://')

const BUTTONS = ['left', 'middle', 'right']

export default function KaggleScreen({ worker, mode = 'modal' }: { worker?: string; mode?: 'page' | 'modal' }) {
  const t = useT()
  // The WebSocket handlers below close over the first render: keep the
  // current translator in a ref so a language switch also translates later notes.
  const tRef = useRef(t)
  tRef.current = t
  const canvas = useRef<HTMLCanvasElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const size = useRef({ w: BASE_VIEWPORT_WIDTH, h: BASE_VIEWPORT_HEIGHT })
  const lastMove = useRef(0)
  const expectingUrl = useRef<string | null>(null)
  const expectingUrlAt = useRef(0)
  // URL đích của lần đi FE gửi chỉ còn nghĩa "đang bay" trong 15s: quá hạn
  // (đi thất bại, trang chuyển hướng khác đích) thì trạng thái báo về được
  // đồng bộ như điều hướng thật, không bị giữ ngăn xếp mãi.
  const setExpecting = (url: string | null) => {
    expectingUrl.current = url
    expectingUrlAt.current = Date.now()
  }
  const freshExpecting = () =>
    expectingUrl.current !== null && Date.now() - expectingUrlAt.current < 15000 ? expectingUrl.current : null
  const [tabs, setTabs] = useState<BrowserTab[]>(() => [kaggleTab(t('browser.kaggle-tab-title'))])
  const [activeId, setActiveId] = useState(() => tabs[0].id)
  const activeIdRef = useRef(activeId)
  activeIdRef.current = activeId
  const [status, setStatus] = useState<BrowserStatus | null>(null)
  // Thông báo toàn cục (mất kết nối, "Quên đăng nhập" xong/lỗi): khác note
  // lỗi của từng tab (tab.note + lỗi trong status của tab đang sở hữu trang BE).
  const [notice, setNotice] = useState('')
  const [disconnectedNote, setDisconnectedNote] = useState('')
  const [connected, setConnected] = useState(browserConnected())
  const [frameSize, setFrameSize] = useState({ w: BASE_VIEWPORT_WIDTH, h: BASE_VIEWPORT_HEIGHT })
  const [scale, setScale] = useState(1)
  const [forgetting, setForgetting] = useState(false)
  // Hộp xác nhận kiểu demo (.kb-confirm): Dừng trình duyệt / Quên đăng nhập
  // hỏi bằng hộp thoại của Kite, không dùng confirm() mặc định của trình duyệt.
  const [confirmKind, setConfirmKind] = useState<'stop' | 'forget' | null>(null)
  // Đã nhận khung hình đầu tiên chưa: trình duyệt đang mở mà khung hình chưa
  // về thì hiện skeleton thay vì canvas đen (khung đầu có thể chậm vài giây).
  const [hasFrame, setHasFrame] = useState(false)
  // Đang mở trình duyệt thật (effect mount bên dưới / nút "Mở notebook"):
  // overlay hiện "Đang mở…" thay vì "đang tắt", và note 4503 (chưa khởi
  // động) không chen vào lúc này. Bắt đầu là true vì mount là mở ngay.
  const [opening, setOpening] = useState(true)
  const openingRef = useRef(opening)
  openingRef.current = opening
  // Phiên Kite đã đổi IP/trình duyệt (WS đóng 4403): màn hình không nối lại
  // được bằng phiên cũ, overlay phải nói rõ cần xác thực lại thay vì skeleton
  // "Đang mở…" vô hạn. Gỡ khi socket nối được hoặc khung hình về (phiên đã
  // được chấp nhận trở lại sau khi chủ xác thực lại).
  const [reauth, setReauth] = useState(false)
  // Gương ref của reauth cho handler socket: socket nối lại thoáng qua
  // rồi bị 4403 đóng ngay không được xóa ghi chú reauth (chớp tắt ghi
  // chú + overlay) — chỉ khung hình về mới chứng minh phiên được nhận
  // lại và mới gỡ reauth/ghi chú (Pha 2 Việc 4).
  const reauthRef = useRef(false)

  const active = tabs.find((tab) => tab.id === activeId) ?? tabs[0]

  useEffect(() => {
    const image = new Image()
    image.onload = () => {
      const c = canvas.current
      if (!c) return
      const { w, h } = size.current
      if (c.width !== w || c.height !== h) {
        c.width = w
        c.height = h
      }
      c.getContext('2d')?.drawImage(image, 0, 0, w, h)
    }
    return subscribeBrowser((m) => {
      if (m.t === 'frame') {
        setHasFrame(true)
        setReauth(false)
        reauthRef.current = false
        setDisconnectedNote('')
        size.current = { w: m.w, h: m.h }
        setFrameSize((prev) => (prev.w === m.w && prev.h === m.h ? prev : { w: m.w, h: m.h }))
        image.src = `data:image/jpeg;base64,${m.d}`
      } else if (m.t === 'note') {
        // Note từ BE gắn vào tab đang mở lúc nó tới (tab trống không nhận
        // note lỗi của tab khác).
        setTabs((prev) => prev.map((tab) => (tab.id === activeIdRef.current ? { ...tab, note: m.s, noteFromBe: true } : tab)))
      } else if (m.t === 'status') setStatus(m.status)
      else if (m.t === 'connected') {
        setConnected(true)
        // Đang reauth thì "connected" thoáng qua chưa phải phiên được
        // nhận lại (4403 có thể đóng ngay sau đó): giữ ghi chú reauth
        // tới khi khung hình về (nhánh frame gỡ cả hai).
        if (!reauthRef.current) setDisconnectedNote('')
      } else if (m.t === 'disconnected') {
        setConnected(false)
        // 4403 (phiên đổi IP/trình duyệt): nói thẳng cần xác thực lại, kể cả
        // khi đang mở — skeleton "Đang mở…" lúc này là nói dối vì socket
        // không tự nối lại và khung hình sẽ không bao giờ về bằng phiên cũ.
        if (m.kind === 'reauth') {
          setReauth(true)
          reauthRef.current = true
          setOpening(false)
          setDisconnectedNote(m.reason || tRef.current('workers.kaggle.reauth'))
          return
        }
        // Đang mở trình duyệt (effect mount / nút thử lại): socket bị đóng
        // 4503 là chuyện thường của lúc chưa khởi động xong, skeleton trong
        // khung đã nói rõ đang mở — không chen thêm câu lỗi nào; mở xong
        // reconnectBrowser() nối lại ngay, mở lỗi thì notice báo lỗi thật
        // của POST. Ngoài lúc mở, câu báo theo nguyên nhân client dùng
        // chung đã kiểm chứng bằng trạng thái thật (m.kind): 4502 chỉ nói
        // "Gateway không trả lời" khi gateway thật sự không tới được;
        // 4503/chưa mở nói trình duyệt chưa khởi động; đang khởi động/nối
        // lại nói đang mở/kết nối lại; lỗi khác hiện lý do thật của BE.
        if (openingRef.current) setDisconnectedNote('')
        else if (m.kind === 'error') setDisconnectedNote(m.reason || tRef.current('workers.kaggle.disconnected'))
        else if (m.code === 4503 || m.kind === 'not-started') setDisconnectedNote(tRef.current('workers.kaggle.browser-not-started'))
        else if (m.code === 4502 && m.kind === 'gateway-down') setDisconnectedNote(tRef.current('workers.kaggle.gateway-down'))
        else if (m.kind === 'gateway-down') setDisconnectedNote(tRef.current('workers.kaggle.gateway-down'))
        else if (m.kind === 'starting') setDisconnectedNote(tRef.current('workers.kaggle.opening'))
        else if (m.kind === 'reconnecting') setDisconnectedNote(tRef.current('workers.kaggle.reconnecting'))
        else setDisconnectedNote(tRef.current('workers.kaggle.disconnected'))
      }
    })
  }, [])

  // Đồng bộ tab sở hữu trang BE với trang BE đang hiển thị: bấm link trong
  // trang Kaggle đổi url (đẩy url cũ vào history của tab); lần đi do FE chủ
  // động gửi thì expectingUrl đã đặt trước nên chỉ cập nhật, không đẩy
  // history hai lần. Tab trống đang mở thì không bị "cướp" thành tab Kaggle:
  // chỉ tab có url trùng trang BE mới được cập nhật tiêu đề. URL lỗi nội bộ
  // của Chromium (chrome-error://) không bao giờ ghi vào tab — thanh địa chỉ
  // giữ URL đích người dùng định mở. Note lỗi không ghi ở đây: nó suy ra từ
  // status cho đúng tab sở hữu trang (xem statusNote bên dưới), nên dừng
  // trình duyệt (status.open=false) là note lỗi sạch ngay.
  useEffect(() => {
    if (!status) return
    if (status.open) {
      setNotice((prev) => (prev ? '' : prev))
      setOpening(false)
    }
    if (!status.open || !status.url || isInternalUrl(status.url)) return
    const url = status.url
    const clean = !status.error && !status.blocked
    setTabs((prev) => {
      const activeTab = prev.find((tab) => tab.id === activeIdRef.current)
      return prev.map((tab) => {
        if (activeTab && !activeTab.blank) {
          if (tab.id !== activeTab.id) return tab
          const title = status.title || tabTitleFromUrl(url, tab.title)
          // Ngăn xếp Lùi/Tiến dịch theo URL thật báo về (syncHistory): URL
          // trung gian của SPA trùng đầu Tiến/đỉnh Lùi là đã tiến/lùi,
          // không phải điều hướng mới xóa Tiến. Ghi chú theo syncNote:
          // trạng thái sạch không xóa ghi chú FE tự đặt.
          // BE từ chối đúng địa chỉ FE đang chờ (status.blocked trùng
          // expecting, vd URL tìm kiếm Google từ từ khóa): rút điều
          // hướng lạc quan thay vì dịch ngăn xếp theo URL cũ báo về.
          const history =
            refusedRollback(tab, url, status.blocked ?? '', freshExpecting()) ??
            syncHistory(tab, url, freshExpecting())
          if (history.consumedExpecting) setExpecting(null)
          const note = syncNote(tab, url !== tab.url, clean)
          return {
            ...tab,
            url,
            // URL không đổi thì giữ nguyên chữ người dùng đang gõ ở thanh
            // địa chỉ; chỉ khi trang thật đổi URL mới đồng bộ thanh địa chỉ.
            input: url !== tab.url ? url : tab.input,
            title,
            blank: false,
            ...note,
            back: history.back,
            forward: history.forward,
          }
        }
        if (tab.url !== url) return tab
        return { ...tab, title: status.title || tab.title, ...syncNote(tab, false, clean) }
      })
    })
  }, [status])

  // Trang web render ở chiều rộng cơ sở 1280px rồi zoom theo tỉ lệ khung
  // (tối đa 1): vừa khung ngang lẫn dọc nên không tràn, không bị cắt đáy.
  // Chiều cao khung xa được chỉnh theo tỉ lệ khung thật (lệnh resize) để
  // trang lấp đầy khung như demo, không còn dải đen ở đáy do lệch tỉ lệ
  // 1280×800 cố định. Chỉ gửi khi lệch trên 8px, gộp nhịp 250ms.
  // Gửi lại khi WebSocket nối xong / trình duyệt mở / khung hình đầu về:
  // lệnh resize gửi lúc mount (trình duyệt chưa mở) có thể tới gateway
  // trước khi Chromium sẵn sàng và bị bỏ qua, mà khung hình đầu vẫn là
  // 1280×800 như frameSize khởi tạo nên effect không tự chạy lại — dải
  // đen 42px đứng yên vô hạn (lỗi B1, Pha 3 Việc 2-B). Ba tín hiệu dưới
  // đây (connected, hasFrame, status.open) đổi đúng lúc resize bắt đầu
  // có hiệu lực, nên update() chạy lại và gửi resize còn thiếu.
  const resizeTimer = useRef<number | undefined>(undefined)
  useEffect(() => {
    const el = viewport.current
    if (!el) return
    const update = () => {
      const scale = Math.min(1, el.clientWidth / frameSize.w, el.clientHeight / frameSize.h)
      setScale(Number.isFinite(scale) && scale > 0 ? scale : 1)
      if (el.clientWidth > 0 && el.clientHeight > 0) {
        const wantH = Math.max(400, Math.min(2000, Math.round((BASE_VIEWPORT_WIDTH * el.clientHeight) / el.clientWidth)))
        if (Math.abs(wantH - frameSize.h) > 8) {
          window.clearTimeout(resizeTimer.current)
          resizeTimer.current = window.setTimeout(() => sendBrowser({ t: 'resize', h: wantH }), 250)
        }
      }
    }
    update()
    const observer = new ResizeObserver(update)
    observer.observe(el)
    return () => {
      observer.disconnect()
      window.clearTimeout(resizeTimer.current)
    }
  }, [frameSize, connected, hasFrame, status?.open])

  // Mở trình duyệt thật ngay khi khung hiện: trang Trình duyệt (và khung
  // Kaggle trong form tạo worker / modal của worker) không để chủ ngồi nhìn
  // thẻ đăng nhập mô phỏng không đăng nhập được. Hỏi trạng thái trước: trình
  // duyệt đang mở (kể cả đang ẩn chạy nền) thì để yên trang đang hiện — chỉ
  // nối WebSocket (effect subscribe ở trên) là thấy lại đúng trang, không
  // điều hướng bất ngờ khỏi phiên đăng nhập đang dở. Chưa mở: có worker thì
  // mở notebook của worker đó, chưa có worker thì POST /api/browser/open {}
  // mở kaggle.com thật; mở xong ghi trạng thái trả về rồi nối WebSocket ngay
  // (reconnectBrowser) thay vì chờ vòng thử-lại của socket. Mở lỗi thì báo lỗi qua notice và
  // giữ nút "Mở notebook" để thử lại. Chạy một lần mỗi lần khung mount
  // (guard mở đầu effect; cleanup gỡ guard cho lần mount lại của StrictMode
  // và cho worker đổi).
  const openStarted = useRef(false)
  useEffect(() => {
    if (openStarted.current) return
    openStarted.current = true
    let alive = true
    ;(async () => {
      setOpening(true)
      try {
        const s = await fetchBrowserStatus()
        if (!alive) return
        // Ghi trạng thái hỏi được ngay: đang mở thì overlay gỡ tức thì,
        // không chờ tin status qua WebSocket (socket có thể chưa nối xong).
        setStatus(s)
        if (s.open) return
        const report = worker ? await openWorkerBrowser(worker) : await openBrowser()
        if (!alive) return
        setStatus(report)
        reconnectBrowser()
      } catch (e) {
        if (alive) setNotice(displayErrorText(e instanceof Error ? e.message : String(e)))
      } finally {
        if (alive) setOpening(false)
      }
    })()
    return () => {
      alive = false
      openStarted.current = false
    }
  }, [worker])

  const pos = (e: { clientX: number; clientY: number }) => {
    const c = canvas.current!
    const r = c.getBoundingClientRect()
    return { x: ((e.clientX - r.left) * size.current.w) / r.width, y: ((e.clientY - r.top) * size.current.h) / r.height }
  }
  const printable = (e: React.KeyboardEvent) => e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey

  const setActiveTabNote = (text: string) =>
    setTabs((prev) => prev.map((tab) => (tab.id === activeIdRef.current ? { ...tab, note: text, noteFromBe: false } : tab)))

  const navigateTo = (url: string) => {
    setExpecting(url)
    ensureBrowserConnection()
    sendBrowser({ t: 'goto', u: url })
    setNotice('')
    setTabs((prev) =>
      prev.map((tab) =>
        tab.id !== activeIdRef.current
          ? tab
          : {
              ...tab,
              url,
              input: url,
              title: tabTitleFromUrl(url, tab.title),
              blank: false,
              note: '',
              noteFromBe: false,
              back: tab.url && tab.url !== url ? [...tab.back, tab.url] : tab.back,
              forward: [],
            },
      ),
    )
  }

  const submitAddress = (raw: string) => {
    const resolved = resolveAddress(raw)
    if (resolved.kind === 'empty') return
    if (resolved.kind === 'blocked') {
      setActiveTabNote(tRef.current('workers.kaggle.blocked-outside', { blocked: resolved.blocked }))
      return
    }
    navigateTo(resolved.url)
  }

  // Nút "Mở notebook" ở overlay (thử lại khi lần mở tự động lúc mount lỗi,
  // hoặc mở lại sau khi đã dừng): đi bằng POST như effect mount — WS chỉ
  // nối được khi trình duyệt đã mở, nên gửi {t:'goto'} qua WS lúc chưa mở
  // sẽ kẹt trong hàng chờ. Mở xong nối WebSocket ngay.
  const openNotebook = () => {
    setOpening(true)
    setNotice('')
    setDisconnectedNote('')
    const opening = worker ? openWorkerBrowser(worker) : openBrowser()
    opening
      .then((report) => {
        setStatus(report)
        reconnectBrowser()
      })
      .catch((e) => setNotice(displayErrorText(e instanceof Error ? e.message : String(e))))
      .finally(() => setOpening(false))
  }

  const switchTab = (id: string) => {
    const target = tabs.find((tab) => tab.id === id)
    if (!target) return
    setActiveId(id)
    if (target.url && status?.open && status.url !== target.url) {
      setExpecting(target.url)
      sendBrowser({ t: 'goto', u: target.url })
    }
  }

  const openNewTab = () => {
    const tab = blankTab(t('browser.new-tab'))
    setTabs((prev) => [...prev, tab])
    setActiveId(tab.id)
  }

  const closeTab = (id: string) => {
    const index = tabs.findIndex((tab) => tab.id === id)
    if (index === -1) return
    if (tabs.length === 1) {
      const tab = blankTab(t('browser.new-tab'))
      setTabs([tab])
      setActiveId(tab.id)
      return
    }
    const rest = tabs.filter((tab) => tab.id !== id)
    setTabs(rest)
    if (id === activeId) setActiveId(rest[Math.min(index, rest.length - 1)].id)
  }

  const goBack = () => {
    const back = active.back
    if (!back.length) return
    const url = back[back.length - 1]
    setExpecting(url)
    sendBrowser({ t: 'goto', u: url })
    setTabs((prev) =>
      prev.map((tab) =>
        tab.id !== activeIdRef.current
          ? tab
          : { ...tab, url, input: url, back: back.slice(0, -1), forward: [tab.url, ...tab.forward], blank: false, note: '', noteFromBe: false },
      ),
    )
  }

  const goForward = () => {
    const forward = active.forward
    if (!forward.length) return
    const url = forward[0]
    setExpecting(url)
    sendBrowser({ t: 'goto', u: url })
    setTabs((prev) =>
      prev.map((tab) =>
        tab.id !== activeIdRef.current
          ? tab
          : { ...tab, url, input: url, back: [...tab.back, tab.url], forward: forward.slice(1), blank: false, note: '', noteFromBe: false },
      ),
    )
  }

  const stopBrowser = () => setConfirmKind('stop')

  const doStopBrowser = () => {
    setConfirmKind(null)
    setExpecting(null)
    setNotice('')
    // Dừng hẳn như demo: tab về một tab trống, thanh địa chỉ trống; overlay
    // thẻ đăng nhập + nút "Mở notebook" là đường mở lại.
    const tab = blankTab(t('browser.new-tab'))
    setTabs([tab])
    setActiveId(tab.id)
    setHasFrame(false)
    sendBrowser({ t: 'close' })
    const c = canvas.current
    const g = c?.getContext('2d')
    if (c && g) {
      g.fillStyle = '#000'
      g.fillRect(0, 0, c.width, c.height)
    }
  }

  // Nut × goc phai thanh tab (demo: aria-label "Ve trang Worker"): CHI AN
  // trinh duyet — gui {t:'hide'} de BE dung screencast nhung giu Chromium +
  // phien Kaggle chay nen — roi ve trang Worker (unmount cung gui hide lan
  // nua, vo hai). Khong gui {t:'close'}: chi "Dung trinh duyet" moi dung han.
  const hideBrowser = () => {
    sendBrowser({ t: 'hide' })
    go('/workers')
  }

  // "Quên đăng nhập": hỏi trước, rồi POST /api/browser/forget {"confirm": true}
  // — dừng Chromium và xóa phiên Kaggle đã lưu trên máy Kite. Gọi lỗi thì báo
  // lỗi qua note, không giả vờ đã xóa xong.
  const forgetLogin = () => setConfirmKind('forget')

  const doForgetLogin = () => {
    setConfirmKind(null)
    setForgetting(true)
    forgetBrowserLogin()
      .then(() => {
        setNotice(t('browser.forget-login-done'))
        const tab = blankTab(t('browser.new-tab'))
        setTabs([tab])
        setActiveId(tab.id)
        setHasFrame(false)
      })
      .catch((e) => setNotice(displayErrorText(e instanceof Error ? e.message : String(e))))
      .finally(() => setForgetting(false))
  }

  const browserOff = !status?.open
  const showNewTab = !browserOff && active.blank

  // Note lỗi của trang BE thuộc về tab sở hữu trang đó (tab có url trùng
  // status.url; URL lỗi nội bộ thì tab đang mở không trống là chủ). Đang ở
  // tab trống thì note lỗi của tab Kaggle không hiện. Trình duyệt đã dừng
  // (status.open=false) thì không còn note lỗi trang nào. Lỗi thô kiểu
  // Playwright (gateway cũ) được thay bằng câu thân thiện.
  const statusUrl = status?.url ?? ''
  const ownerTab = !status?.open
    ? undefined
    : (tabs.find((tab) => tab.id === activeId && !tab.blank && (isInternalUrl(statusUrl) || !statusUrl || tab.url === statusUrl)) ??
      tabs.find((tab) => tab.url !== '' && tab.url === statusUrl) ??
      tabs.find((tab) => !tab.blank))
  const rawError = status?.error ?? ''
  const errorText = /net::|Call log|Page\.goto|^Error:/.test(rawError) ? t('browser.open-failed') : rawError
  const statusNote =
    ownerTab && ownerTab.id === activeId
      ? status?.blocked
        ? t('workers.kaggle.blocked-outside', { blocked: status.blocked })
        : errorText
      : ''
  // Ghi chú FE tự đặt (chặn ngay ở thanh địa chỉ) là hành động mới nhất
  // của chủ: nó thắng ghi chú chặn cũ còn trong status của lần chặn
  // trước (gõ example.com ngay sau từ khóa bị chặn mà ghi chú vẫn tên
  // URL Google cũ thì chủ không biết lần gõ này bị chặn — ca 2d đo lại
  // 04/12/2026). Điều hướng thật kế tiếp xóa ghi chú FE như thường.
  const feNote = active.note && !active.noteFromBe ? active.note : ''
  const note = disconnectedNote || notice || feNote || statusNote || active.note

  return (
    <div className={`kite-browser kite-browser--${mode}`}>
      <div className="kite-browser__tabbar">
        {tabs.map((tab) => (
          <div
            key={tab.id}
            role="button"
            tabIndex={0}
            className={`kite-browser__tab${tab.id === activeId ? ' kite-browser__tab--active' : ''}`}
            onClick={() => switchTab(tab.id)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') switchTab(tab.id)
            }}
            title={tab.url || t('browser.new-tab')}
          >
            <span className="kite-browser__tab-fav">
              <IconGlobe size={15} />
            </span>
            {/* Nhan tab trong nhu demo: tab Kaggle "Dang nhap — Kaggle", tab
                trong "New tab" (chuoi tieng Anh cua chrome trinh duyet, nhu
                "Browse the web" / "Type a URL" o duoi — xem state-tab-moi.png). */}
            <span className="kite-browser__tab-label">{tab.blank ? t('browser.new-tab') : tab.title}</span>
            {/* Khung mini trong modal tạo Kaggle của demo chỉ có tab (không
                × đóng tab, không "+", không Dừng) — các nút đó chỉ ở trang
                Trình duyệt. */}
            {mode === 'page' ? (
              <button
                type="button"
                className="kite-browser__tab-close"
                aria-label={t('browser.close-tab')}
                title={t('browser.close-tab')}
                onClick={(e) => {
                  e.stopPropagation()
                  closeTab(tab.id)
                }}
              >
                <IconX size={12} />
              </button>
            ) : null}
          </div>
        ))}
        {mode === 'page' ? (
          <>
            <button type="button" className="kite-browser__newtab" aria-label={t('browser.new-tab')} title={t('browser.new-tab')} onClick={openNewTab}>
              <IconPlus size={16} />
            </button>
            <button type="button" className="kite-browser__stop" disabled={!status?.open} onClick={stopBrowser}>
              {t('browser.stop')}
            </button>
          </>
        ) : null}
        {/* Chi o trang Trình duyet (mode="page"): khung mini trong form Worker
            cua demo khong co nut × nay (xem state-tao-worker-kaggle.png). */}
        {mode === 'page' ? (
          <button type="button" className="kite-browser__hide" aria-label={t('browser.back-to-workers')} title={t('browser.back-to-workers')} onClick={hideBrowser}>
            <IconX size={19} />
          </button>
        ) : null}
      </div>
      <div className="kite-browser__toolbar">
        {/* Nút khóa vẫn nêu lý do (luật UI 4): Tooltip bọc span để hover
            được cả khi ActionIcon disabled; nhãn đổi thành lý do khóa. */}
        <Tooltip label={!status?.open ? t('browser.not-open') : !active.back.length ? t('browser.back-disabled') : t('workers.kaggle.back')}>
          <span style={{ display: 'inline-flex' }}>
            <ActionIcon variant="subtle" onClick={goBack} disabled={!status?.open || !active.back.length} aria-label={t('workers.kaggle.back')}>
              <IconArrowLeft size={16} />
            </ActionIcon>
          </span>
        </Tooltip>
        <Tooltip label={!status?.open ? t('browser.not-open') : !active.forward.length ? t('browser.forward-disabled') : t('browser.forward')}>
          <span style={{ display: 'inline-flex' }}>
            <ActionIcon variant="subtle" onClick={goForward} disabled={!status?.open || !active.forward.length} aria-label={t('browser.forward')}>
              <IconArrowRight size={16} />
            </ActionIcon>
          </span>
        </Tooltip>
        <Tooltip label={!status?.open ? t('browser.not-open') : active.blank ? t('browser.reload-blank') : t('workers.kaggle.reload')}>
          <span style={{ display: 'inline-flex' }}>
            <ActionIcon
              variant="subtle"
              onClick={() => sendBrowser({ t: 'nav', a: 'reload' })}
              disabled={!status?.open || active.blank}
              aria-label={t('workers.kaggle.reload')}
            >
              <IconRefresh size={16} />
            </ActionIcon>
          </span>
        </Tooltip>
        <TextInput
          size="sm"
          radius="xl"
          className="kite-browser__address"
          placeholder={t('browser.type-url')}
          value={active.input}
          /* D-LOCK-TABMOI: ổ khóa chỉ hiện khi tab có URL thật; tab trống
             (demo state-tab-moi.png) không có khóa. */
          leftSection={
            active.blank ? undefined : (
              <span className="kite-browser__lock">
                <IconLock size={13} />
              </span>
            )
          }
          onChange={(e) => {
            const value = e.currentTarget.value
            setTabs((prev) => prev.map((tab) => (tab.id === activeIdRef.current ? { ...tab, input: value } : tab)))
          }}
          onFocus={(e) => e.currentTarget.select()}
          onKeyDown={(e) => {
            if (e.key === 'Enter') submitAddress(e.currentTarget.value)
            else if (e.key === 'Escape') {
              setTabs((prev) => prev.map((tab) => (tab.id === activeIdRef.current ? { ...tab, input: tab.url } : tab)))
              e.currentTarget.blur()
            }
          }}
          aria-label={t('browser.type-url')}
        />
      </div>
      <div className="kite-browser__viewport" ref={viewport}>
        {/* Dải ghi chú phủ trên mép trên khung web (Pha 2 Việc 4): trước
            đây note là hàng riêng giữa toolbar và viewport — socket
            chập chờn lúc khởi động làm note bật/tắt liên tục, viewport
            nhảy 31px mỗi lần (CLS đo thật 1,03). Phủ absolute thì bố
            cục đứng yên ở mọi trạng thái, hình khung khớp demo. */}
        {note ? <div className="kite-browser__note">{note}</div> : null}
        <div
          className="kite-browser__canvas-wrap"
          style={{ width: frameSize.w, height: frameSize.h, transform: `scale(${scale})` }}
        >
          <canvas
            ref={canvas}
            className="screen"
            tabIndex={0}
            width={frameSize.w}
            height={frameSize.h}
            onMouseMove={(e) => {
              const now = performance.now()
              if (now - lastMove.current < 40) return
              lastMove.current = now
              sendBrowser({ t: 'mouse', a: 'move', ...pos(e) })
            }}
            onMouseDown={(e) => {
              e.preventDefault()
              canvas.current?.focus()
              sendBrowser({ t: 'mouse', a: 'down', b: BUTTONS[e.button] ?? 'left', c: e.detail || 1, ...pos(e) })
            }}
            onMouseUp={(e) => sendBrowser({ t: 'mouse', a: 'up', b: BUTTONS[e.button] ?? 'left', c: e.detail || 1, ...pos(e) })}
            onWheel={(e) => sendBrowser({ t: 'mouse', a: 'wheel', dx: e.deltaX, dy: e.deltaY, ...pos(e) })}
            onContextMenu={(e) => e.preventDefault()}
            onKeyDown={(e) => {
              if ((e.ctrlKey || e.metaKey) && e.key === 'v') return
              e.preventDefault()
              sendBrowser(printable(e) ? { t: 'text', s: e.key } : { t: 'key', a: 'down', k: e.key })
            }}
            onKeyUp={(e) => {
              if (!printable(e)) {
                e.preventDefault()
                sendBrowser({ t: 'key', a: 'up', k: e.key })
              }
            }}
            onPaste={(e) => {
              e.preventDefault()
              sendBrowser({ t: 'text', s: e.clipboardData.getData('text') })
            }}
          />
        </div>
        {reauth ? (
          /* Phiên đổi IP/trình duyệt (4403): khung hình không về được bằng
             phiên cũ nên không hiện skeleton; nói rõ lý do + đường xác thực
             lại ở trang Cài đặt, và nút nối lại sau khi đã xác thực. */
          <div className="kite-browser__overlay kite-browser__overlay--offline" role="alert">
            <div className="kite-browser__overlay-title">{t('workers.kaggle.reauth')}</div>
            <div className="kite-browser__overlay-subtitle">{t('workers.kaggle.reauth-hint')}</div>
            <button type="button" className="kite-browser__login-btn" onClick={() => go('/settings')}>
              {t('workers.kaggle.reauth-settings')}
            </button>
            <button
              type="button"
              className="kite-browser__login-forget"
              onClick={() => {
                setReauth(false)
                setDisconnectedNote('')
                reconnectBrowser()
              }}
            >
              {t('workers.kaggle.reauth-retry')}
            </button>
          </div>
        ) : browserOff ? (
          opening ? (
            /* Đang khởi động Chromium + tải trang Kaggle thật: skeleton
               hình trang web + một dòng ghi ngắn, không vòng tròn quay và
               không thẻ đăng nhập mô phỏng — trang thật hiện ngay khi mở
               xong (status.open gỡ overlay này). */
            <div className="kite-browser__overlay kite-browser__overlay--opening" role="status" aria-label={t('workers.kaggle.opening')}>
              <div className="kite-browser__skel" aria-hidden="true">
                <span className="kite-browser__skel-bar kite-browser__skel-bar--head" />
                <span className="kite-browser__skel-block" />
                <span className="kite-browser__skel-bar" style={{ width: '72%' }} />
                <span className="kite-browser__skel-bar" style={{ width: '54%' }} />
              </div>
              <div className="kite-browser__overlay-subtitle">{t('workers.kaggle.opening')}</div>
            </div>
          ) : (
          <div className="kite-browser__overlay kite-browser__overlay--offline">
            {/* Trang thai chua noi: ve theo viewport cua demo (kb-login): nen
                trang + dau trang Kaggle xanh + the dang nhap o giua. Day KHONG
                phai form dang nhap that — khong co o email/mat khau: mat khau
                chi go truc tiep vao trang Kaggle that khi trinh duyet mo (nut
                "Mo notebook" ben duoi), Kite khong thay/khong luu. Nut mo dung
                handler cu (openNotebook); ghi chu loi neu co hien dang canh
                bao do theo mau .kb-login-err cua demo. */}
            <div className="kite-browser__login-top">
              <span className="kite-browser__login-brand">Kaggle</span>
              <span className="kite-browser__login-tag">{t('workers.kaggle.login-tag')}</span>
            </div>
            <div className="kite-browser__login-body">
              <div className="kite-browser__login-card">
                <h4>{t('workers.kaggle.login-title')}</h4>
                <p>{t('workers.kaggle.login-body')}</p>
                {note ? <div className="kite-browser__login-status">{note}</div> : null}
                <div className="kite-browser__login-state">
                  {status?.busy ? t('workers.kaggle.opening') : connected ? t('workers.kaggle.browser-off') : t('workers.kaggle.connecting')}
                </div>
                {/* Mở bằng POST nên không cần WS đã nối: lần mở tự động lỗi
                    (gateway tắt…) vẫn còn nút này để thử lại. */}
                <button type="button" className="kite-browser__login-btn" onClick={openNotebook}>
                  {t('workers.kaggle.open-notebook')}
                </button>
                <button type="button" className="kite-browser__login-forget" onClick={forgetLogin} disabled={forgetting}>
                  {t('workers.kaggle.forget-login')}
                </button>
              </div>
            </div>
          </div>
          )
        ) : !hasFrame && !active.blank ? (
          /* Trình duyệt đã mở nhưng khung hình đầu chưa về: skeleton thay
             canvas đen trong lúc chờ khung đầu tiên. */
          <div className="kite-browser__overlay kite-browser__overlay--opening" role="status" aria-label={t('workers.kaggle.opening')}>
            <div className="kite-browser__skel" aria-hidden="true">
              <span className="kite-browser__skel-bar kite-browser__skel-bar--head" />
              <span className="kite-browser__skel-block" />
              <span className="kite-browser__skel-bar" style={{ width: '72%' }} />
              <span className="kite-browser__skel-bar" style={{ width: '54%' }} />
            </div>
            <div className="kite-browser__overlay-subtitle">{t('workers.kaggle.opening')}</div>
          </div>
        ) : showNewTab ? (
          <div className="kite-browser__overlay kite-browser__overlay--blank">
            {/* Tab moi theo demo (state-tab-moi.png): chi co globe + 2 dong
                chu, khong co o nhap URL trong viewport — URL go o thanh dia
                chi ben tren. */}
            <IconGlobe size={40} className="kite-browser__blank-globe" />
            <div className="kite-browser__overlay-title">{t('browser.browse-web')}</div>
            <div className="kite-browser__overlay-subtitle">Type a URL to open a site.</div>
          </div>
        ) : null}
      </div>
      <Modal
        opened={confirmKind !== null}
        onClose={() => setConfirmKind(null)}
        title={confirmKind === 'forget' ? t('workers.kaggle.forget-login') : t('browser.stop')}
        centered
        size={420}
        classNames={{
          content: 'kite-confirm-content',
          header: 'kite-confirm-header',
          title: 'kite-confirm-title',
          close: 'kite-confirm-close',
          overlay: 'kite-confirm-overlay',
          body: 'kite-confirm-body',
        }}
      >
        <p className="kite-confirm-text">
          {confirmKind === 'forget' ? t('workers.kaggle.forget-login-confirm') : t('browser.stop-confirm')}
        </p>
        <div className="kite-confirm-foot">
          <Button variant="default" className="kite-confirm-cancel" onClick={() => setConfirmKind(null)}>
            {t('browser.confirm-cancel')}
          </Button>
          <Button
            className="kite-confirm-del"
            onClick={confirmKind === 'forget' ? doForgetLogin : doStopBrowser}
          >
            {confirmKind === 'forget' ? t('workers.kaggle.forget-login') : t('browser.stop')}
          </Button>
        </div>
      </Modal>
    </div>
  )
}
