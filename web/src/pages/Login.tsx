import { Alert, Anchor, Button, Center, Paper, PasswordInput, PinInput, Stack, Text, TextInput, Title } from '@mantine/core'
import { useRef, useState } from 'react'
import { post, type Me } from '../api'
import { useT } from '../i18n'
import { createBusyGuard } from '../pollLogic'
import { loadMe } from '../store'
import { missingLoginFields } from './loginMissing'

export default function Login() {
  const t = useT()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [recovery, setRecovery] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const guardRef = useRef<ReturnType<typeof createBusyGuard> | null>(null)
  if (guardRef.current === null) guardRef.current = createBusyGuard()

  // TOTP path: exactly 6 digits. Recovery path: 12 code characters (dashes and
  // spaces ignored — the backend's recovery_digest strips them too).
  const codeOk = recovery ? code.replace(/[^A-Za-z0-9]/g, '').length >= 12 : code.length === 6

  // Luật UI 4: nút gửi khóa thì title nêu đúng ô còn thiếu theo trạng
  // thái điền (tên/mật khẩu/mã), cùng danh sách với điều kiện khóa.
  const missing = missingLoginFields(
    { username, password, codeOk },
    {
      username: t('login.username'),
      password: t('login.password'),
      code: recovery ? t('login.recovery-label') : t('login.totp'),
    },
  )
  const submitDisabled = busy || missing.length > 0
  const submitTitle = busy
    ? t('login.submitting')
    : missing.length > 0
      ? t('login.missing', { fields: missing.join(', ') })
      : undefined

  async function submit() {
    if (missing.length > 0) return
    // Chốt busy đồng bộ: Enter trong ô nhập (implicit submission) là đường
    // gửi thứ hai ngoài nút disabled — hai POST login cùng mã TOTP thì mã
    // chống dùng lại ở BE có thể từ chối lần hai và hiện lỗi oan.
    await guardRef.current!.tryRun(async () => {
      setBusy(true)
      setError(null)
      try {
        await post<Pick<Me, 'username' | 'csrf'>>('/api/auth/login', { username: username.trim(), password, code })
        setPassword('')
        setCode('')
        await loadMe()
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
        setCode('')
      } finally {
        setBusy(false)
      }
    })
  }

  return (
    <Center mih="100vh" p="md">
      <Paper withBorder p="xl" w={380} radius="lg">
        <form
          onSubmit={(e) => {
            e.preventDefault()
            submit()
          }}
        >
          <Stack>
            <div>
              <Title order={2}>Kite</Title>
              <Text c="dimmed" size="sm">
                {t('login.subtitle')}
              </Text>
            </div>
            <TextInput label={t('login.username')} value={username} onChange={(e) => setUsername(e.currentTarget.value)} autoComplete="username" required disabled={busy} />
            <PasswordInput label={t('login.password')} value={password} onChange={(e) => setPassword(e.currentTarget.value)} autoComplete="current-password" required disabled={busy} />
            <div>
              {recovery ? (
                <>
                  <TextInput
                    label={t('login.recovery-label')}
                    placeholder={t('login.recovery-placeholder')}
                    value={code}
                    onChange={(e) => setCode(e.currentTarget.value)}
                    autoComplete="off"
                    required
                    disabled={busy}
                  />
                  <Text size="xs" c="dimmed" mt={4}>
                    {t('login.recovery-note')}
                  </Text>
                </>
              ) : (
                <>
                  <Text size="sm" fw={500} mb={4}>
                    {t('login.totp')}{' '}
                    <span aria-hidden="true" style={{ color: '#e03131' }}>
                      *
                    </span>
                  </Text>
                  <PinInput length={6} type="number" oneTimeCode value={code} onChange={setCode} onComplete={() => undefined} disabled={busy} />
                </>
              )}
              <Anchor
                size="sm"
                mt={6}
                onClick={() => {
                  setRecovery(!recovery)
                  setCode('')
                }}
              >
                {recovery ? t('login.back-to-totp') : t('login.recovery-link')}
              </Anchor>
            </div>
            {error ? <Alert color="red">{error}</Alert> : null}
            {/* Gửi form (chuẩn vòng 3, V4-10): nút gửi khóa + đổi chữ
                "Đang đăng nhập…" trong lúc xác thực, không vòng tròn load;
                mọi ô nhập cũng khóa trong lúc gửi. */}
            <Button type="submit" disabled={submitDisabled} title={submitTitle} aria-busy={busy}>
              {busy ? t('login.submitting') : t('login.submit')}
            </Button>
          </Stack>
        </form>
      </Paper>
    </Center>
  )
}
