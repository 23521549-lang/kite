// Panel trái dùng chung cho mọi trang (vòng 3, Việc 1 — agent V1-2).
//
// Trước đây panel chỉ sống trong App.tsx (Shell) còn trang Chat tự vẽ rail
// riêng (IconRail trong Chat.tsx) nên hai panel lệch nhau: Chat thiếu khối
// user/avatar ở đáy, CSS rail riêng ghi đè bề rộng, trạng thái xổ/thu không
// theo trang khác. Component này là nguồn sự thật duy nhất của panel:
// thương hiệu + chấm gateway + nút xổ/thu, 10 mục điều hướng, khối user
// (avatar chữ cái đầu + username thật từ /api/auth/me qua store.me) mở menu
// Tài khoản/Đăng xuất. Mọi trang render cùng một <Sidebar/> nên panel giống
// hệt nhau theo cấu trúc, không còn bản sao để lệch.
//
// Trạng thái xổ/thu: hook useNavCollapsed đọc/ghi cùng khóa localStorage
// 'kite-nav-collapsed'; chưa có lựa chọn nào được lưu thì mặc định THU LẠI
// 64px (Điểm 4, 03/12/2026). Bề rộng thật do token CSS trong app.css quyết
// (--kite-panel-w-expanded 232px / --kite-panel-w-collapsed 64px) qua lớp
// .kite-shell-collapsed trên phần tử gốc của shell (.kite-shell ở App,
// .chat-page ở Chat) — component này chỉ phát lớp/class như cũ.
import { ActionIcon, Menu, Tooltip } from '@mantine/core'
import {
  IconActivity,
  IconBooks,
  IconBrowser,
  IconChartBar,
  IconChevronLeft,
  IconChevronRight,
  IconCpu,
  IconFolders,
  IconLayoutDashboard,
  IconLogout,
  IconMessages,
  IconPuzzle,
  IconSettings,
} from '@tabler/icons-react'
import { useEffect, useState, type ComponentType } from 'react'
import { post } from '../api'
import { useT, type DictKey } from '../i18n'
import { go } from '../router'
import { useKite } from '../store'
import { Dot } from './dot'

/** Khóa lưu lựa chọn xổ/thu panel (Điểm 4, 03/12/2026). */
export const NAV_COLLAPSED_KEY = 'kite-nav-collapsed'

export function readStoredNavCollapsed(): boolean {
  try {
    const value = localStorage.getItem(NAV_COLLAPSED_KEY)
    if (value === '0') return false
    if (value === '1') return true
  } catch {
    /* no storage: the default */
  }
  return true
}

/** Trạng thái xổ/thu panel dùng chung: mặc định thu 64px, lựa chọn của
 * người dùng được lưu để chuyển trang không đổi trạng thái panel. */
export function useNavCollapsed(): [boolean, () => void] {
  const [navCollapsed, setNavCollapsed] = useState<boolean>(readStoredNavCollapsed)
  // Hai tab cùng lúc: tab kia xổ/thu panel thì tab này theo ngay qua sự
  // kiện storage (chỉ bắn ở tab khác), không chờ tải lại trang (V1-9b).
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === NAV_COLLAPSED_KEY) setNavCollapsed(readStoredNavCollapsed())
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])
  const toggleNavCollapsed = () => {
    setNavCollapsed((v) => {
      const next = !v
      try {
        localStorage.setItem(NAV_COLLAPSED_KEY, next ? '1' : '0')
      } catch {
        /* the choice lasts for this visit only */
      }
      return next
    })
  }
  return [navCollapsed, toggleNavCollapsed]
}

export type NavItem = {
  path: string
  labelKey: DictKey
  icon: ComponentType<{ size?: number; stroke?: number }>
}

/** 10 mục điều hướng hiện trên panel — thứ tự và icon duy nhất cho mọi trang. */
export const NAV_ITEMS: NavItem[] = [
  { path: '', labelKey: 'nav.overview', icon: IconLayoutDashboard },
  { path: 'chat', labelKey: 'nav.chat', icon: IconMessages },
  { path: 'environments', labelKey: 'nav.environments', icon: IconFolders },
  { path: 'workers', labelKey: 'nav.workers', icon: IconCpu },
  { path: 'browser', labelKey: 'nav.browser', icon: IconBrowser },
  { path: 'connect', labelKey: 'nav.connect', icon: IconPuzzle },
  { path: 'knowledge', labelKey: 'nav.knowledge', icon: IconBooks },
  { path: 'bench', labelKey: 'nav.bench', icon: IconChartBar },
  { path: 'giam-sat', labelKey: 'nav.monitor', icon: IconActivity },
  { path: 'settings', labelKey: 'nav.settings', icon: IconSettings },
]

/** Kite mark — một hình chim đơn giản, màu accent, 37px ở cả hai trạng thái
 * panel (Điểm 6, 03/12/2026); demo dùng mark gradient stingray (G3, P2 —
 * chưa làm theo demo ở lane này). */
export function KiteMark({ size = 37 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="kite-brand-mark">
      <path
        d="M16 5 C20 9 26 11 29 13 C25 15 21 16 18 18 L17 27 C16.6 29 15.4 29 15 27 L14 18 C11 16 7 15 3 13 C6 11 12 9 16 5 Z"
        fill="#6c6ce5"
      />
      <circle cx="16" cy="12" r="1.4" fill="#070709" />
    </svg>
  )
}

export function Sidebar({
  collapsed,
  onToggle,
  activePath,
  onPreload,
  extraClassName,
}: {
  collapsed: boolean
  onToggle: () => void
  activePath: string
  onPreload?: (path: string) => void
  extraClassName?: string
}) {
  const t = useT()
  const me = useKite((s) => s.me)
  const connected = useKite((s) => s.connected)
  const gatewayUp = useKite((s) => s.gatewayUp)
  const logout = async () => {
    try {
      await post('/api/auth/logout')
    } finally {
      useKite.getState().setMe(null)
    }
  }
  const gatewayLabel = !connected
    ? t('header.connection-lost')
    : gatewayUp
      ? t('header.gateway-running')
      : t('header.gateway-down')
  const gatewayStatus = !connected ? t('header.status-offline') : gatewayUp ? t('header.status-gateway-running') : t('header.status-gateway-down')
  // Khối user cuối panel: đúng username từ /api/auth/me (store.me); avatar là
  // chữ cái đầu viết hoa. Me không có trường role nên không hiện dòng vai trò.
  const username = me?.username ?? ''
  const initial = username.slice(0, 1).toUpperCase() || '?'

  return (
    <aside className={`kite-sidebar${extraClassName ? ` ${extraClassName}` : ''}`}>
      <div className="kite-brand">
        <KiteMark size={37} />
        <span className="kite-brand-name">Kite</span>
        <Tooltip label={`${gatewayLabel} — ${gatewayStatus}`}>
          <span className="kite-brand-dot">
            <Dot color={!connected ? 'gray' : gatewayUp ? 'teal' : 'red'} />
          </span>
        </Tooltip>
        <ActionIcon
          variant="subtle"
          onClick={onToggle}
          title={collapsed ? t('header.expand-panel') : t('header.collapse-panel')}
          aria-label={collapsed ? t('header.expand-panel') : t('header.collapse-panel')}
          className="kite-side-toggle"
        >
          {collapsed ? <IconChevronRight size={16} /> : <IconChevronLeft size={16} />}
        </ActionIcon>
      </div>
      <nav className="kite-nav" aria-label="Kite">
        {NAV_ITEMS.map((item) => (
          <Tooltip key={item.path} label={t(item.labelKey)} position="right" disabled={!collapsed}>
            <a
              href={`/${item.path}`}
              className={`kite-nav-item${item.path === activePath ? ' active' : ''}`}
              aria-current={item.path === activePath ? 'page' : undefined}
              // aria-label giữ tên truy cập cho link khi panel thu 64px:
              // nhãn chữ display:none bị loại khỏi tên truy cập, icon không
              // có tiêu đề — không có aria-label thì link thu gọn không tên
              // với trình đọc màn hình (Pha 3 Việc 1 mảng B). Khi xổ, tên
              // trùng nhãn chữ nên không đổi hành vi.
              aria-label={t(item.labelKey)}
              onMouseEnter={() => onPreload?.(item.path)}
              onFocus={() => onPreload?.(item.path)}
              onClick={(e) => {
                e.preventDefault()
                go(`/${item.path}`)
              }}
            >
              <item.icon size={18} stroke={1.6} />
              <span className="kite-nav-label">{t(item.labelKey)}</span>
            </a>
          </Tooltip>
        ))}
      </nav>
      {/* Điểm 4 (03/12/2026): dòng "Kite không bao giờ push" bỏ khỏi panel;
      nút VI/EN + sáng/tối chuyển vào trang Cài đặt (mục Giao diện). Menu
      user giữ ở panel: bấm vào khối user cuối panel để mở. */}
      <Menu position={collapsed ? 'right-end' : 'top-end'}>
        <Menu.Target>
          <button type="button" className="kite-side-user" title={username} aria-label={username}>
            <span className="kite-avatar" aria-hidden="true">
              {initial}
            </span>
            <span className="kite-umeta">
              <span className="kite-un">{username}</span>
            </span>
          </button>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Label>{username}</Menu.Label>
          <Menu.Item leftSection={<IconSettings size={14} />} onClick={() => go('/settings')}>
            {t('header.account-settings')}
          </Menu.Item>
          <Menu.Item color="red" leftSection={<IconLogout size={14} />} onClick={logout}>
            {t('header.logout')}
          </Menu.Item>
        </Menu.Dropdown>
      </Menu>
    </aside>
  )
}
