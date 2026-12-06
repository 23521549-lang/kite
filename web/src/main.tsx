import '@fontsource/be-vietnam-pro/400.css'
import '@fontsource/be-vietnam-pro/500.css'
import '@fontsource/be-vietnam-pro/600.css'
import '@fontsource/be-vietnam-pro/700.css'
import '@fontsource/be-vietnam-pro/800.css'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import '@fontsource/jetbrains-mono/600.css'
import '@mantine/core/styles.css'
import '@mantine/notifications/styles.css'
import './app.css'
import './components/skeleton.css'
import { MantineProvider, createTheme } from '@mantine/core'
import { Notifications } from '@mantine/notifications'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { LanguageProvider } from './i18n'

const theme = createTheme({
  // G6 — token toàn cục theo demo (design system §0.1): accent #6c6ce5,
  // nền #070709, panel #17171d, card #1a1a21, radius 10px, body 15px (app.css).
  // `kite` là màu chính: shade 5 và 6 đều = #6c6ce5 để nút filled ra đúng
  // accent ở cả hai chế độ (primaryShade ép về 6); shade 7 = accent-strong.
  colors: {
    kite: ['#ededfc', '#dbdbf9', '#bcbcf3', '#9999ec', '#7c7ce9', '#6c6ce5', '#6c6ce5', '#5555d6', '#4646b8', '#38389a'],
    dark: ['#f2f2f5', '#c9c9d4', '#9a9aa8', '#6d6d7c', '#2a2a34', '#23232c', '#1a1a21', '#070709', '#101016', '#17171d'],
  },
  primaryColor: 'kite',
  primaryShade: { light: 6, dark: 6 },
  defaultRadius: 10,
  fontFamily: '"Be Vietnam Pro", system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif',
  fontFamilyMonospace: '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace',
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <MantineProvider theme={theme} defaultColorScheme="dark">
      <Notifications position="top-right" limit={4} />
      <LanguageProvider>
        <App />
      </LanguageProvider>
    </MantineProvider>
  </StrictMode>,
)
