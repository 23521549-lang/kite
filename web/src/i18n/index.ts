import { createContext, createElement, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type { DictKey } from './vi'

export type { DictKey }

export type Language = 'vi' | 'en'

/** The t() function: translate a static key, with optional {var} interpolation. */
export type TFunction = (key: DictKey, vars?: Record<string, string | number>) => string

export const LANGUAGE_STORAGE_KEY = 'kite-language'

type Dict = Record<DictKey, string>

// Chỉ nạp ngôn ngữ đang dùng (Việc 8, lane perf-fe): mỗi từ điển là một
// chunk riêng (~62KB), nạp lười bằng dynamic import và giữ trong cache của
// phiên — chuyển VI/EN lần đầu chờ một vòng tải chunk, các lần sau tức thì
// như cũ. Từ điển còn lại không tải cho tới khi người dùng chuyển sang nó.
const dictCache: Partial<Record<Language, Dict>> = {}
const dictPromises: Partial<Record<Language, Promise<Dict>>> = {}

function loadDict(language: Language): Promise<Dict> {
  const cached = dictCache[language]
  if (cached) return Promise.resolve(cached)
  let pending = dictPromises[language]
  if (!pending) {
    pending = (language === 'vi' ? import('./vi').then((m) => m.vi) : import('./en').then((m) => m.en)).then(
      (dict) => {
        dictCache[language] = dict as Dict
        return dictCache[language] as Dict
      },
    )
    dictPromises[language] = pending
  }
  return pending
}

function readStoredLanguage(): Language {
  try {
    const value = localStorage.getItem(LANGUAGE_STORAGE_KEY)
    if (value === 'vi' || value === 'en') return value
  } catch {
    /* no storage: the default */
  }
  return 'vi'
}

// Bắt đầu nạp từ điển của ngôn ngữ đã lưu ngay khi module chạy, song song
// với quá trình khởi động React — provider chỉ chờ phần còn lại.
void loadDict(readStoredLanguage())

type LanguageState = { language: Language; dict: Dict; setLanguage: (next: Language) => void }

const LanguageContext = createContext<LanguageState | null>(null)

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [language, setLanguageState] = useState<Language>(readStoredLanguage)
  const [dict, setDict] = useState<Dict | null>(() => dictCache[readStoredLanguage()] ?? null)
  useEffect(() => {
    if (dict) return
    let alive = true
    void loadDict(language).then((loaded) => {
      if (alive) setDict(loaded)
    })
    return () => {
      alive = false
    }
  }, [dict, language])
  // Chuyển ngôn ngữ nhanh hai lần liên tiếp: chỉ lần chuyển mới nhất được áp.
  const switchToken = useRef(0)
  const value = useMemo<LanguageState | null>(() => {
    if (!dict) return null
    return {
      language,
      dict,
      setLanguage(next: Language) {
        try {
          localStorage.setItem(LANGUAGE_STORAGE_KEY, next)
        } catch {
          /* the choice lasts for this visit only */
        }
        const token = ++switchToken.current
        const cached = dictCache[next]
        if (cached) {
          setLanguageState(next)
          setDict(cached)
          return
        }
        // Chưa nạp: giữ nguyên ngôn ngữ + từ điển hiện tại cho tới khi chunk
        // về (không hiện khóa thô), rồi mới chuyển.
        void loadDict(next).then((loaded) => {
          if (switchToken.current !== token) return
          setLanguageState(next)
          setDict(loaded)
        })
      },
    }
  }, [language, dict])
  // No JSX here: this file stays index.ts (per the Gói 0(b) contract).
  // Chờ chunk từ điển: khung xương trang (components/skeleton.css, nạp ở
  // main.tsx) thay vòng quay — cùng hình với PageFallback của App shell.
  if (!value) {
    const bar = (className: string, style?: Record<string, string | number>) =>
      createElement('div', { className, style, 'aria-hidden': true })
    return createElement(
      'div',
      {
        className: 'kite-skel-wrap',
        role: 'status',
        'aria-label': language === 'en' ? 'Loading' : 'Đang tải',
        style: { minHeight: '100vh', padding: '22px 24px', boxSizing: 'border-box' },
      },
      bar('kite-skel-line kite-skel-line-title', { width: 220 }),
      createElement(
        'div',
        { className: 'kite-skel-page-row', 'aria-hidden': true },
        bar('kite-skel-block-lg', { height: 180 }),
        bar('kite-skel-block-lg', { height: 180 }),
      ),
      bar('kite-skel-block-lg', { height: 240 }),
    )
  }
  return createElement(LanguageContext.Provider, { value }, children)
}

export function useLanguage() {
  const ctx = useContext(LanguageContext)
  if (!ctx) throw new Error('useLanguage must be used inside LanguageProvider')
  return ctx
}

/** Read the current language without a hook — for code outside React
 *  (e.g. util.ts error helpers). Reads the same 'kite-language' key the
 *  provider persists; defaults to 'vi' when nothing is stored. */
export function getLanguage(): Language {
  return readStoredLanguage()
}

function interpolate(out: string, vars?: Record<string, string | number>): string {
  if (!vars) return out
  return Object.entries(vars).reduce((s, [k, v]) => s.split(`{${k}}`).join(String(v)), out)
}

/** Translate a key without a hook — for code outside React (e.g. the 3D
 *  office scene). Same lookup + fallback as useT(); callers that cache the
 *  result must re-run it when the language changes. */
export function translate(key: DictKey, vars?: Record<string, string | number>): string {
  const dict = dictCache[getLanguage()] ?? dictCache.vi ?? dictCache.en
  return interpolate(dict?.[key] ?? key, vars)
}

/** Translate a key. Falls back to the Vietnamese string when the English one is
 *  missing — the UI never renders an empty string. A missing key is still a bug:
 *  the dictionaries share one key set, enforced by TypeScript. */
export function useT(): TFunction {
  const { dict } = useLanguage()
  return (key, vars) => interpolate(dict[key] ?? dictCache.vi?.[key] ?? key, vars)
}
