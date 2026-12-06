import { Component, Suspense, useEffect, useRef, type ComponentType, type ReactNode } from 'react'
import { useT } from './i18n'
import { setUnauthorizedHandler } from './api'
import { CHUNK_RELOAD_STORAGE_KEY, chunkRecoveryDecision, createPageSource } from './chunkLoadLogic'
import { Sidebar, readStoredNavCollapsed, useNavCollapsed } from './components/Sidebar'
import { sessionHintWrite, shouldPreloadLogin } from './loadingLogic'
import { segments, useRoute } from './router'
import { loadMe, retryLoadMe, startLive, stopLive, useKite } from './store'

type PageProps = { parts: string[] }
type PageComponent = ComponentType<PageProps>

// Chia code theo trang (Việc 8, lane perf-fe): mỗi trang một chunk riêng,
// chunk đầu chỉ còn shell + trang đang mở. three.js vẫn lazy như cũ (nằm
// trong chunk của Tổng quan/Giám sát qua OfficePanel/MonitorMap).
// `pageChunks` vừa là factory cho lazyPage vừa để nạp trước chunk của
// trang đích khi rê chuột/focus vào mục điều hướng (và của route hiện
// tại ngay khi App mount, song song với kiểm tra đăng nhập).
// Bộ nạp qua retryImport (Pha 2 Việc 4): lỗi mạng thoáng qua được thử
// lại một lần; chunk cũ 404 sau khi máy chủ cập nhật thì
// PageErrorBoundary tự tải lại trang một lần để lấy bản mới.
const pageChunks: Record<string, () => Promise<{ default: PageComponent }>> = {
  '': () => import('./pages/Overview'),
  workspace: () => import('./pages/Workspace'),
  chat: () => import('./pages/Chat'),
  tasks: () => import('./pages/Tasks'),
  environments: () => import('./pages/Environments'),
  repos: () => import('./pages/Repos'),
  workers: () => import('./pages/Workers'),
  browser: () => import('./pages/Browser'),
  connect: () => import('./pages/Connect'),
  knowledge: () => import('./pages/Knowledge'),
  bench: () => import('./pages/Bench'),
  'giam-sat': () => import('./pages/Monitor'),
  settings: () => import('./pages/Settings'),
}

/** Trang lazy tự hồi sau lỗi chunk (Pha 3 Việc 4): React.lazy giữ
 * rejection vĩnh viễn nên chunk hỏng một lần là điều hướng đi/về vẫn
 * thẻ lỗi dù mạng đã hồi. Bộ nạp thuần ở chunkLoadLogic: render ném
 * promise cho Suspense khi đang nạp; hỏng thì tự render thẻ lỗi (không
 * ném cho boundary): reset ngay trước khi ném làm React render lại
 * thành pending thay vì chốt boundary — vòng lặp nạp chunk vô hạn
 * (đo thật: 140 request/30s, skeleton treo). Thẻ lỗi mount thật nên
 * quyết định tự tải lại chạy trong effect một lần, và reset nguồn khi
 * unmount (đổi trang) để lần quay lại nạp chunk từ đầu. */
function lazyPage<T extends ComponentType<any>>(
  factory: () => Promise<{ default: T }>,
  opts?: { full?: boolean },
): T {
  const source = createPageSource(factory)
  function LazyPage(props: Record<string, unknown>) {
    const state = source.load()
    if (state.status === 'ready') {
      const Loaded = state.value as ComponentType<Record<string, unknown>>
      return <Loaded {...props} />
    }
    if (state.status === 'error') {
      return <ChunkErrorFallback error={state.error} full={opts?.full} reset={() => source.reset()} />
    }
    throw state.promise
  }
  return LazyPage as unknown as T
}

/** Thẻ lỗi chunk đã mount: chạy quyết định tự tải lại một lần (cùng
 * luật cửa sổ nghỉ của PageErrorBoundary), reset nguồn nạp khi rời
 * trang để điều hướng quay lại thử nạp chunk từ đầu. */
function ChunkErrorFallback({ error, full, reset }: { error: unknown; full?: boolean; reset: () => void }) {
  const resetRef = useRef(reset)
  resetRef.current = reset
  useEffect(() => {
    let lastReloadAt: number | null = null
    let storageOk = true
    try {
      const raw = sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY)
      lastReloadAt = raw ? Number(raw) : null
    } catch {
      storageOk = false
    }
    if (storageOk && chunkRecoveryDecision({ error, lastReloadAt, now: Date.now() }) === 'reload') {
      try {
        sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, String(Date.now()))
        location.reload()
      } catch {
        /* không lưu được mốc: giữ thẻ lỗi, không tải lại mù */
      }
    }
    return () => resetRef.current()
  }, [error])
  return <PageErrorFallback full={full} />
}

const Overview = lazyPage(pageChunks[''])
const Workspace = lazyPage(pageChunks['workspace'])
const Chat = lazyPage(pageChunks['chat'])
const Tasks = lazyPage(pageChunks['tasks'])
const Environments = lazyPage(pageChunks['environments'])
const Repos = lazyPage(pageChunks['repos'])
const Workers = lazyPage(pageChunks['workers'])
const Browser = lazyPage(pageChunks['browser'])
const Connect = lazyPage(pageChunks['connect'])
const Knowledge = lazyPage(pageChunks['knowledge'])
const Bench = lazyPage(pageChunks['bench'])
const Monitor = lazyPage(pageChunks['giam-sat'])
const Settings = lazyPage(pageChunks['settings'])

function preloadRoute(path: string) {
  // Nạp trước hỏng thì lặng lẽ bỏ qua: lần render thật gọi lại factory
  // và PageErrorBoundary xử lý (không để rejection treo ở console).
  void pageChunks[path]?.().catch(() => {})
}

// Trang đăng nhập cũng là chunk riêng (V4-6): trước đây Login import tĩnh
// nên mọi lần tải lại khi đã đăng nhập vẫn phải tải + parse form đăng nhập
// (TextInput/PinInput/PasswordInput của Mantine) dù không bao giờ hiện.
// Gợi ý phiên trong localStorage (chỉ là gợi ý giao diện, không phải bằng
// chứng đăng nhập): lần trước có phiên thì không nạp Login; chưa có gợi ý
// thì nạp song song với loadMe để form hiện ngay khi biết là chưa đăng nhập.
const loadLogin = () => import('./pages/Login')
const Login = lazyPage(loadLogin, { full: true })
const SESSION_HINT_KEY = 'kite-had-session'

function preloadLoginIfLikelyLoggedOut() {
  let hint: string | null = null
  let storageFailed = false
  try {
    hint = localStorage.getItem(SESSION_HINT_KEY)
  } catch {
    storageFailed = true
  }
  if (shouldPreloadLogin(hint, storageFailed)) void loadLogin().catch(() => {})
}

/**
 * Khung xương khi trang/chunk đang tải (Điểm 6, 03/12/2026): không vòng
 * quay — hiện hình khung trang ngay, nội dung thật nhường chỗ khi sẵn sàng.
 * `full` dùng cho cổng đăng nhập và route Chat (không có shell chung).
 */
function PageFallback({ full = false }: { full?: boolean }) {
  const t = useT()
  // Rail xương đúng bề rộng panel sắp hiện theo trạng thái đã lưu: rail luôn
  // 64px làm panel nhấp nháy 64→232 mỗi lần tải trang khi đang xổ (Pha 3
  // Việc 1 mảng B). Đọc đồng bộ localStorage như useNavCollapsed.
  const railCollapsed = readStoredNavCollapsed()
  return (
    <div className={`kite-skel${full ? ' kite-skel-full' : ''}`} role="status" aria-label={t('common.loading')}>
      {full ? (
        <div
          className={`kite-skel-rail ${railCollapsed ? 'kite-skel-rail-collapsed' : 'kite-skel-rail-expanded'}`}
          aria-hidden="true"
        />
      ) : null}
      <div className="kite-skel-main" aria-hidden="true">
        <div className="kite-skel-bar kite-skel-bar-title" />
        <div className="kite-skel-row">
          <div className="kite-skel-block" />
          <div className="kite-skel-block" />
        </div>
        <div className="kite-skel-block kite-skel-block-wide" />
      </div>
    </div>
  )
}

function PageErrorFallback({ full = false }: { full?: boolean }) {
  const t = useT()
  const railCollapsed = readStoredNavCollapsed()
  const card = (
    <div className="kite-page-error-card" role="alert">
      <p className="kite-page-error-title">{t('common.page-crash')}</p>
      <p className="kite-page-error-body">{t('common.page-crash-body')}</p>
      <div className="kite-page-error-actions">
        <button type="button" className="kite-page-error-btn" onClick={() => location.reload()}>
          {t('common.reload-page')}
        </button>
        <a className="kite-page-error-link" href="/">
          {t('nav.overview')}
        </a>
      </div>
    </div>
  )
  if (!full) return <div className="kite-page-error">{card}</div>
  return (
    <div className="kite-skel kite-skel-full">
      <div
        className={`kite-skel-rail ${railCollapsed ? 'kite-skel-rail-collapsed' : 'kite-skel-rail-expanded'}`}
        aria-hidden="true"
      />
      <div className="kite-skel-main">
        <div className="kite-page-error">{card}</div>
      </div>
    </div>
  )
}

/**
 * Cổng đăng nhập khi máy chủ không trả lời được (Pha 3 Việc 4):
 * /api/auth/me hết lượt thử lại vì 5xx/rớt kết nối/hết hạn chờ — phiên
 * có thể vẫn còn nên hiện thẻ lỗi kết nối + nút thử lại (loadMe lại
 * tại chỗ) thay vì form đăng nhập gây hiểu lầm là phiên đã hết.
 */
function MeLoadError() {
  const t = useT()
  const railCollapsed = readStoredNavCollapsed()
  return (
    <div className="kite-skel kite-skel-full">
      <div
        className={`kite-skel-rail ${railCollapsed ? 'kite-skel-rail-collapsed' : 'kite-skel-rail-expanded'}`}
        aria-hidden="true"
      />
      <div className="kite-skel-main">
        <div className="kite-page-error">
          <div className="kite-page-error-card" role="alert">
            <p className="kite-page-error-title">{t('common.load-error')}</p>
            <p className="kite-page-error-body">{t('common.network-error')}</p>
            <div className="kite-page-error-actions">
              <button type="button" className="kite-page-error-btn" onClick={retryLoadMe}>
                {t('common.retry')}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

/**
 * Chốt lỗi quanh chunk trang (Pha 2 Việc 4): trước đây một chunk tải
 * hỏng (chunk cũ 404 sau khi máy chủ tự cập nhật, tab đang mở điều
 * hướng SPA sang trang chưa nạp) làm React gỡ toàn bộ cây — trang đen,
 * không đường thoát ngoài tải lại tay. Nay: lỗi chunk thì tự tải lại
 * trang một lần trong cửa sổ nghỉ (lấy index + chunk mới; quyết định
 * thuần ở chunkLoadLogic), lỗi khác hoặc chunk vẫn hỏng thì hiện thẻ
 * lỗi trong khung shell — panel trái còn sống, đổi trang là boundary
 * remount theo key route nên tự hồi.
 */
class PageErrorBoundary extends Component<
  { children: ReactNode; full?: boolean },
  { failed: boolean }
> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidCatch(error: unknown) {
    let lastReloadAt: number | null = null
    let storageOk = true
    try {
      const raw = sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY)
      lastReloadAt = raw ? Number(raw) : null
    } catch {
      storageOk = false
    }
    if (!storageOk) return
    if (chunkRecoveryDecision({ error, lastReloadAt, now: Date.now() }) !== 'reload') return
    try {
      sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, String(Date.now()))
    } catch {
      return
    }
    location.reload()
  }

  render() {
    if (this.state.failed) return <PageErrorFallback full={this.props.full} />
    return this.props.children
  }
}

// Route → trang. Nhãn + icon điều hướng sống ở NAV_ITEMS trong
// components/Sidebar.tsx (panel dùng chung); bảng này chỉ giữ việc chọn
// trang theo route. Workspace/Task/Repos không còn trên nav (wave 2): vẫn
// giữ route (hidden) để deep link cũ không vỡ.
type Tab = { path: string; page: PageComponent; hidden?: boolean }

const TABS: Tab[] = [
  { path: '', page: Overview },
  { path: 'workspace', page: Workspace, hidden: true },
  { path: 'chat', page: Chat },
  { path: 'tasks', page: Tasks, hidden: true },
  { path: 'environments', page: Environments },
  { path: 'repos', page: Repos, hidden: true },
  { path: 'workers', page: Workers },
  { path: 'browser', page: Browser },
  { path: 'connect', page: Connect },
  { path: 'knowledge', page: Knowledge },
  { path: 'bench', page: Bench },
  { path: 'giam-sat', page: Monitor },
  { path: 'settings', page: Settings },
]

export default function App() {
  const me = useKite((s) => s.me)
  const meLoadFailed = useKite((s) => s.meLoadFailed)
  const routePath = useRoute((s) => s.path)
  // Khôi phục focus sau điều hướng qua lại Chat ↔ shell App (Pha 3 Việc 1
  // mảng B): hai shell remount sidebar nên focus bàn phím rơi về <body>,
  // người dùng mất vị trí. Sau khi route đổi, nếu focus đang ở body (dấu
  // hiệu remount — điều hướng bằng chuột giữ focus trên link, điều hướng
  // bằng nút giữ focus trên nút) thì đưa focus về mục nav active của trang
  // mới. Lần tải đầu không giành focus. Trang đích nạp lazy nên chờ mục
  // nav xuất hiện trong vài khung hình.
  const firstRoute = useRef(true)
  useEffect(() => {
    if (firstRoute.current) {
      firstRoute.current = false
      return
    }
    if (document.activeElement !== document.body) return
    let frames = 0
    let raf = 0
    const tryFocus = () => {
      // Kiểm lại ngay trước khi giành focus: một khôi phục focus cụ thể
      // hơn (vd đóng modal form worker trả focus về nút đã mở) có thể đã
      // đặt focus xong trong khung hình này — chỉ cứu khi focus vẫn ở
      // body, không ghi đè lên vị trí đúng đó.
      if (document.activeElement !== document.body) return
      const item = document.querySelector<HTMLElement>('.kite-nav-item.active')
      if (item) {
        item.focus()
        return
      }
      if (++frames < 180) raf = requestAnimationFrame(tryFocus)
    }
    raf = requestAnimationFrame(tryFocus)
    return () => cancelAnimationFrame(raf)
  }, [routePath])
  useEffect(() => {
    // App đã mount: xóa mốc tự tải lại của watchdog boot-skeleton để
    // lần hỏng entry sau trong cùng tab lại được tự tải lại một lần.
    try {
      sessionStorage.removeItem('kite-boot-reload-at')
    } catch {
      /* storage unavailable: watchdog tự xử lý khi storage hỏng */
    }
    setUnauthorizedHandler(() => useKite.getState().setMe(null))
    loadMe()
    // Nạp trước chunk của route đang mở song song với kiểm tra đăng nhập:
    // đăng nhập xong là trang hiện ngay, không chờ thêm một vòng tải chunk.
    preloadRoute(segments(location.pathname)[0] ?? '')
    preloadLoginIfLikelyLoggedOut()
  }, [])
  useEffect(() => {
    if (me) startLive()
    else stopLive()
    // Gợi ý phiên cho lần tải sau (xem SESSION_HINT_KEY): chỉ ghi khi đã
    // biết chắc trạng thái đăng nhập, không ghi lúc đang chờ (undefined).
    const hintWrite = sessionHintWrite(me)
    if (hintWrite !== 'none') {
      try {
        if (hintWrite === 'set') localStorage.setItem(SESSION_HINT_KEY, '1')
        else localStorage.removeItem(SESSION_HINT_KEY)
      } catch {
        /* no storage: the hint just never applies */
      }
    }
  }, [me])
  if (me === undefined) return <PageFallback full />
  if (me === null && meLoadFailed) return <MeLoadError />
  if (me === null)
    return (
      <PageErrorBoundary full>
        <Suspense fallback={<PageFallback full />}>
          <Login />
        </Suspense>
      </PageErrorBoundary>
    )
  return <Shell />
}

function Shell() {
  // Điểm 4 (03/12/2026): panel mặc định THU LẠI 64px; xổ ra 232px hay không
  // tùy người dùng — lựa chọn lưu localStorage, lần đầu chưa có → thu lại.
  // Hook dùng chung với trang Chat (components/Sidebar.tsx).
  const [navCollapsed, toggleNavCollapsed] = useNavCollapsed()
  const path = useRoute((s) => s.path)
  const go = useRoute((s) => s.go)
  const parts = segments(path)
  const isProvidersRedirect = parts[0] === 'providers'
  useEffect(() => {
    if (isProvidersRedirect) go('/workers', true)
  }, [isProvidersRedirect, go])
  const tab = TABS.find((t) => t.path === (parts[0] ?? '')) ?? TABS[0]
  const PageComponent = tab.page
  const isChat = tab.path === 'chat'

  // D3: trang Chat có bố cục toàn màn hình riêng (lịch sử + khung chat +
  // dải phải) nên không dùng .kite-main của khung chung — /chat render toàn
  // màn hình, không có top bar. Panel trái của Chat là cùng <Sidebar/>
  // dùng chung (Chat render nó trong .chat-page); đợt tích hợp thay
  // IconRail riêng của Chat bằng component đó.
  if (isChat) {
    return (
      <PageErrorBoundary key={path} full>
        <Suspense fallback={<PageFallback full />}>
          <PageComponent parts={parts.slice(1)} />
        </Suspense>
      </PageErrorBoundary>
    )
  }

  return (
    <div className={`kite-shell${navCollapsed ? ' kite-shell-collapsed' : ''}`}>
      <Sidebar collapsed={navCollapsed} onToggle={toggleNavCollapsed} activePath={tab.path} onPreload={preloadRoute} />
      <main className="kite-main">
        <PageErrorBoundary key={path}>
          <Suspense fallback={<PageFallback />}>
            <PageComponent parts={parts.slice(1)} />
          </Suspense>
        </PageErrorBoundary>
      </main>
    </div>
  )
}
