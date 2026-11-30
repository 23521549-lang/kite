// Trình duyệt Kite kiểu Claude: thanh tab + thanh địa chỉ đứng yên, khung web
// lấp đầy khung chính; chỉ nội dung web bên trong cuộn (cuộn trong Chromium xa,
// khung hình JPEG gửi về qua WebSocket). Không có hàng điều khiển Kite bên trong
// trình duyệt — không chọn worker, không "Kite tự bấm". "Quên đăng nhập" có nút
// riêng ở khu vực trạng thái "Chưa kết nối" (wave 2): gọi POST
// /api/browser/forget sau khi hỏi bằng confirm (xem forgetLogin).
// Mở trang chỉ ẩn trình duyệt đi: unmount gửi {t:'hide'} để BE dừng screencast
// nhưng giữ Chromium + phiên đăng nhập chạy nền (xem Browser.api.ts); chỉ
// "Dừng trình duyệt" (có xác nhận) mới gửi {t:'close'} để dừng thật.
import { ActionIcon, Button, TextInput, Tooltip } from '@mantine/core'
import { IconArrowLeft, IconArrowRight, IconGlobe, IconPlus, IconRefresh, IconX } from '@tabler/icons-react'
import { useEffect, useRef, useState } from 'react'
import { useT } from '../i18n'
import {
  BASE_VIEWPORT_HEIGHT,
  BASE_VIEWPORT_WIDTH,
  KAGGLE_HOME,
  browserConnected,
  ensureBrowserConnection,
  forgetBrowserLogin,
  openWorkerBrowser,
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
}

let nextTabId = 0
const newTabId = () => `tab-${++nextTabId}`

function kaggleTab(): BrowserTab {
  return { id: newTabId(), title: 'Kaggle', url: KAGGLE_HOME, input: KAGGLE_HOME, back: [], forward: [], blank: false }
}

function blankTab(): BrowserTab {
  return { id: newTabId(), title: 'Tab mới', url: '', input: '', back: [], forward: [], blank: true }
}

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
  const [tabs, setTabs] = useState<BrowserTab[]>(() => [kaggleTab()])
  const [activeId, setActiveId] = useState(() => tabs[0].id)
  const activeIdRef = useRef(activeId)
  activeIdRef.current = activeId
  const [status, setStatus] = useState<BrowserStatus | null>(null)
  const [note, setNote] = useState('')
  const [connected, setConnected] = useState(browserConnected())
  const [frameSize, setFrameSize] = useState({ w: BASE_VIEWPORT_WIDTH, h: BASE_VIEWPORT_HEIGHT })
  const [scale, setScale] = useState(1)
  const [newTabInput, setNewTabInput] = useState('')
  const [forgetting, setForgetting] = useState(false)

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
        size.current = { w: m.w, h: m.h }
        setFrameSize((prev) => (prev.w === m.w && prev.h === m.h ? prev : { w: m.w, h: m.h }))
        image.src = `data:image/jpeg;base64,${m.d}`
      } else if (m.t === 'note') setNote(m.s)
      else if (m.t === 'status') setStatus(m.status)
      else if (m.t === 'connected') setConnected(true)
      else if (m.t === 'disconnected') {
        setConnected(false)
        setNote(m.code === 4502 ? tRef.current('workers.kaggle.gateway-down') : tRef.current('workers.kaggle.disconnected'))
      }
    })
  }, [])

  // Đồng bộ tab đang mở với trang BE đang hiển thị: bấm link trong trang Kaggle
  // đổi url (đẩy url cũ vào history của tab); lần đi do FE chủ động gửi thì
  // expectingUrl đã đặt trước nên chỉ cập nhật, không đẩy history hai lần.
  useEffect(() => {
    if (!status || !status.open || !status.url) return
    if (status.blocked) setNote(tRef.current('workers.kaggle.blocked-outside', { blocked: status.blocked }))
    else if (status.error) setNote(status.error)
    else setNote('')
    const url = status.url
    setTabs((prev) =>
      prev.map((tab) => {
        if (tab.id !== activeIdRef.current) return tab
        const title = status.title || tabTitleFromUrl(url, tab.title)
        if (url === tab.url) return { ...tab, title }
        if (expectingUrl.current === url) {
          expectingUrl.current = null
          return { ...tab, url, input: url, title, blank: false }
        }
        return {
          ...tab,
          url,
          input: url,
          title,
          blank: false,
          back: tab.url ? [...tab.back, tab.url] : tab.back,
          forward: [],
        }
      }),
    )
  }, [status])

  // Trang web render ở chiều rộng cơ sở 1280px rồi zoom theo tỉ lệ khung
  // (tối đa 1): vừa khung ngang lẫn dọc nên không tràn, không bị cắt đáy.
  useEffect(() => {
    const el = viewport.current
    if (!el) return
    const update = () => {
      const scale = Math.min(1, el.clientWidth / frameSize.w, el.clientHeight / frameSize.h)
      setScale(Number.isFinite(scale) && scale > 0 ? scale : 1)
    }
    update()
    const observer = new ResizeObserver(update)
    observer.observe(el)
    return () => observer.disconnect()
  }, [frameSize])

  const pos = (e: { clientX: number; clientY: number }) => {
    const c = canvas.current!
    const r = c.getBoundingClientRect()
    return { x: ((e.clientX - r.left) * size.current.w) / r.width, y: ((e.clientY - r.top) * size.current.h) / r.height }
  }
  const printable = (e: React.KeyboardEvent) => e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey

  const navigateTo = (url: string) => {
    expectingUrl.current = url
    ensureBrowserConnection()
    sendBrowser({ t: 'goto', u: url })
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
      setNote(tRef.current('workers.kaggle.blocked-outside', { blocked: resolved.blocked }))
      return
    }
    navigateTo(resolved.url)
  }

  const openNotebook = () => {
    if (worker) {
      openWorkerBrowser(worker).catch((e) => setNote(e instanceof Error ? e.message : String(e)))
      return
    }
    submitAddress(KAGGLE_HOME)
  }

  const switchTab = (id: string) => {
    const target = tabs.find((tab) => tab.id === id)
    if (!target) return
    setActiveId(id)
    setNewTabInput('')
    if (target.url && status?.open && status.url !== target.url) {
      expectingUrl.current = target.url
      sendBrowser({ t: 'goto', u: target.url })
    }
  }

  const openNewTab = () => {
    const tab = blankTab()
    setTabs((prev) => [...prev, tab])
    setActiveId(tab.id)
    setNewTabInput('')
  }

  const closeTab = (id: string) => {
    const index = tabs.findIndex((tab) => tab.id === id)
    if (index === -1) return
    if (tabs.length === 1) {
      const tab = blankTab()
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
    expectingUrl.current = url
    sendBrowser({ t: 'goto', u: url })
    setTabs((prev) =>
      prev.map((tab) =>
        tab.id !== activeIdRef.current
          ? tab
          : { ...tab, url, input: url, back: back.slice(0, -1), forward: [tab.url, ...tab.forward], blank: false },
      ),
    )
  }

  const goForward = () => {
    const forward = active.forward
    if (!forward.length) return
    const url = forward[0]
    expectingUrl.current = url
    sendBrowser({ t: 'goto', u: url })
    setTabs((prev) =>
      prev.map((tab) =>
        tab.id !== activeIdRef.current
          ? tab
          : { ...tab, url, input: url, back: [...tab.back, tab.url], forward: forward.slice(1), blank: false },
      ),
    )
  }

  const stopBrowser = () => {
    if (!confirm(t('browser.stop-confirm'))) return
    expectingUrl.current = null
    sendBrowser({ t: 'close' })
    const c = canvas.current
    const g = c?.getContext('2d')
    if (c && g) {
      g.fillStyle = '#000'
      g.fillRect(0, 0, c.width, c.height)
    }
  }

  // "Quên đăng nhập": hỏi trước, rồi POST /api/browser/forget {"confirm": true}
  // — dừng Chromium và xóa phiên Kaggle đã lưu trên máy Kite. Gọi lỗi thì báo
  // lỗi qua note, không giả vờ đã xóa xong.
  const forgetLogin = () => {
    if (!confirm(t('workers.kaggle.forget-login-confirm'))) return
    setForgetting(true)
    forgetBrowserLogin()
      .then(() => setNote(t('browser.forget-login-done')))
      .catch((e) => setNote(e instanceof Error ? e.message : String(e)))
      .finally(() => setForgetting(false))
  }

  const browserOff = !status?.open
  const showNewTab = !browserOff && active.blank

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
            {tab.blank ? <IconGlobe size={14} /> : null}
            <span className="kite-browser__tab-label">{tab.blank ? t('browser.new-tab') : tab.title}</span>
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
          </div>
        ))}
        <button type="button" className="kite-browser__newtab" aria-label={t('browser.new-tab')} title={t('browser.new-tab')} onClick={openNewTab}>
          <IconPlus size={16} />
        </button>
        <Button
          size="xs"
          variant="subtle"
          color="red"
          className="kite-browser__stop"
          disabled={!status?.open}
          onClick={stopBrowser}
        >
          {t('browser.stop')}
        </Button>
      </div>
      <div className="kite-browser__toolbar">
        <Tooltip label={t('workers.kaggle.back')}>
          <ActionIcon variant="default" onClick={goBack} disabled={!status?.open || !active.back.length} aria-label={t('workers.kaggle.back')}>
            <IconArrowLeft size={16} />
          </ActionIcon>
        </Tooltip>
        <Tooltip label={t('browser.forward')}>
          <ActionIcon variant="default" onClick={goForward} disabled={!status?.open || !active.forward.length} aria-label={t('browser.forward')}>
            <IconArrowRight size={16} />
          </ActionIcon>
        </Tooltip>
        <Tooltip label={t('workers.kaggle.reload')}>
          <ActionIcon
            variant="default"
            onClick={() => sendBrowser({ t: 'nav', a: 'reload' })}
            disabled={!status?.open || active.blank}
            aria-label={t('workers.kaggle.reload')}
          >
            <IconRefresh size={16} />
          </ActionIcon>
        </Tooltip>
        <TextInput
          size="sm"
          radius="xl"
          className="kite-browser__address"
          placeholder={t('browser.type-url')}
          value={active.input}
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
      {note ? <div className="kite-browser__note">{note}</div> : null}
      <div className="kite-browser__viewport" ref={viewport}>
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
        {browserOff ? (
          <div className="kite-browser__overlay">
            <div className="kite-browser__overlay-title">{t('browser.not-connected')}</div>
            <div>{connected ? t('workers.kaggle.browser-off') : t('workers.kaggle.connecting')}</div>
            <div className="kite-browser__overlay-hint">{t('workers.kaggle.login-hint')}</div>
            <Button onClick={openNotebook} disabled={!connected}>
              {t('workers.kaggle.open-notebook')}
            </Button>
            <Button variant="subtle" color="red" size="xs" onClick={forgetLogin} disabled={!connected || forgetting} loading={forgetting}>
              {t('workers.kaggle.forget-login')}
            </Button>
          </div>
        ) : showNewTab ? (
          <div className="kite-browser__overlay">
            <IconGlobe size={40} />
            <div className="kite-browser__overlay-title">{t('browser.browse-web')}</div>
            <TextInput
              size="md"
              radius="xl"
              className="kite-browser__overlay-input"
              placeholder={t('browser.type-url')}
              value={newTabInput}
              onChange={(e) => setNewTabInput(e.currentTarget.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') submitAddress(e.currentTarget.value)
              }}
              autoFocus
              aria-label={t('browser.type-url')}
            />
          </div>
        ) : null}
      </div>
    </div>
  )
}
