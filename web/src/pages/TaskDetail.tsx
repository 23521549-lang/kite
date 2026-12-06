import {
  Alert,
  Badge,
  Button,
  Card,
  Code,
  CopyButton,
  Group,
  Modal,
  PasswordInput,
  Stack,
  Tabs,
  Text,
  TextInput,
  Timeline,
} from '@mantine/core'
import { get, post } from '../api'
import { ConfirmButton, DiffView, Empty, JsonView, KeyValue, Loading, StateBadge } from '../components/common'
import { go } from '../router'
import { useT } from '../i18n'
import { useState } from 'react'
import { attempt, fmtTime, short, useLoad } from '../util'

export type Detail = {
  log: Record<string, any>
  status: Record<string, any>
  result?: Record<string, any>
  journal: { runs: any[]; trace: any[]; requests: Record<string, any>; actions: any[]; notes: any[] }
  environment_id?: string | null
  chat_session_id?: string | null
  last_apply_error?: { code: string; head: string; failed_files: string[]; at: number; task_id: string } | null
  confirm_codes_on_web?: boolean
}

// What POST /api/tasks/{id}/confirm-codes answers (confirm.issue_task_codes).
type Codes = {
  patch_sha256: string
  files: string[]
  lines: string
  apply_code: string
  commit_code: string
  expires_in_minutes: number
}

export default function TaskDetail({ taskId, onChanged }: { taskId: string; onChanged: () => void }) {
  const t = useT()
  const [rerunning, setRerunning] = useState(false)
  const [minted, setMinted] = useState<{ taskId: string; codes: Codes } | null>(null)
  const { data, error, reload } = useLoad(
    () => get<Detail>(`/api/tasks/${encodeURIComponent(taskId)}`),
    [taskId],
    6000,
  )
  const patchText = useLoad(async () => {
    try {
      const res = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/patch`, { credentials: 'same-origin' })
      return res.ok ? await res.text() : ''
    } catch {
      return ''
    }
  }, [taskId, data?.status?.workflow])
  if (!data) return <Loading error={error} variant="detail" rows={6} onRetry={reload} />
  const s = data.status ?? {}
  const log = data.log ?? {}
  const result = data.result ?? {}
  const running = s.workflow === 'RUNNING'
  const done = s.workflow === 'COMPLETED'
  const id = encodeURIComponent(taskId)
  const act = async (path: string, body: unknown = {}, ok?: string) => {
    await attempt(() => post(`/api/tasks/${id}/${path}`, body), ok)
    reload()
    onChanged()
  }
  // Rerun only exists for an apply conflict: it creates a new task and navigates to it
  // (no reload of the old detail).
  const rerun = async () => {
    if (rerunning) return
    setRerunning(true)
    try {
      const res = await attempt(() => post<{ task_id: string }>(`/api/tasks/${id}/rerun`, {}), t('tasks.detail.rerun-created'))
      if (res?.task_id) {
        onChanged()
        go(`/tasks/${encodeURIComponent(res.task_id)}`)
      }
    } finally {
      setRerunning(false)
    }
  }
  const applyError = data.last_apply_error
  const showApplyError = applyError?.code === 'apply_conflict'
  const patch = patchText.data ?? ''
  const codes = minted?.taskId === taskId ? minted.codes : null    // never another task's codes
  return (
    <Stack>
      <Card withBorder>
        <Group justify="space-between" align="flex-start">
          <div style={{ minWidth: 0, flex: 1 }}>
            <Text fw={600}>{taskId}</Text>
            <Group gap={4} mt={4}>
              <Text size="xs" c="dimmed">
                {t('tasks.origin.env')}
              </Text>
              {data.environment_id ? (
                <Badge
                  size="xs"
                  variant="light"
                  style={{ cursor: 'pointer' }}
                  title={t('tasks.origin.filter-env')}
                  onClick={() => go(`/tasks?env=${encodeURIComponent(data.environment_id as string)}`)}
                >
                  {short(data.environment_id, 20)}
                </Badge>
              ) : (
                <Text size="xs" c="dimmed">
                  {t('tasks.origin.unknown')}
                </Text>
              )}
              <Text size="xs" c="dimmed">
                →
              </Text>
              <Text size="xs" c="dimmed">
                {t('tasks.origin.session')}
              </Text>
              {data.chat_session_id ? (
                <Badge
                  size="xs"
                  variant="light"
                  style={{ cursor: 'pointer' }}
                  title={t('tasks.origin.filter-session')}
                  onClick={() => go(`/tasks?session=${encodeURIComponent(data.chat_session_id as string)}`)}
                >
                  {short(data.chat_session_id, 20)}
                </Badge>
              ) : (
                <Text size="xs" c="dimmed">
                  {t('tasks.origin.unknown')}
                </Text>
              )}
              <Text size="xs" c="dimmed">
                →
              </Text>
              <Text size="xs" c="dimmed">
                {t('tasks.origin.task')}
              </Text>
            </Group>
            <Text size="sm" c="dimmed">
              {s.now ?? s.step ?? s.waiting_for ?? ''}
            </Text>
          </div>
          <Group gap={6}>
            {s.queue_state ? <StateBadge state={s.queue_state} /> : null}
            {s.workflow ? (
              <Badge variant="outline" size="sm">
                {s.workflow}
              </Badge>
            ) : null}
          </Group>
        </Group>
        {s.error ? (
          <Alert color="yellow" mt="sm">
            {t('tasks.detail.temporal-error', { error: short(s.error, 200) })}
          </Alert>
        ) : null}
        <Group gap="xs" mt="md">
          {done && patch ? (
            <ConfirmButton
              color="teal"
              size="xs"
              label={t('tasks.detail.apply-patch')}
              title={t('tasks.detail.apply-title')}
              message={
                <Stack gap="xs">
                  <Text size="sm">{t('tasks.detail.apply-message')}</Text>
                  <Text size="sm">
                    {t('tasks.detail.apply-code-hint', { command: `kite tasks confirm ${taskId}` })}
                  </Text>
                </Stack>
              }
              askCode
              codeLabel={t('tasks.detail.apply-code-label')}
              codePlaceholder={t('tasks.detail.apply-code-placeholder')}
              codeDefault={codes?.apply_code}
              confirmLabel={t('tasks.detail.apply')}
              busyLabel={t('tasks.detail.applying')}
              onConfirm={(_text, code) => act('apply', { confirmation_code: code ?? '' }, t('tasks.detail.applied'))}
            />
          ) : null}
          {done && patch ? (
            <ConfirmButton
              size="xs"
              variant="light"
              label={t('tasks.detail.commit')}
              title={t('tasks.detail.commit-title')}
              message={
                <Text size="sm">
                  {t('tasks.detail.commit-code-hint', { command: `kite tasks confirm ${taskId}` })}
                </Text>
              }
              askText
              textLabel={t('tasks.detail.commit-label')}
              askCode
              codeLabel={t('tasks.detail.commit-code-label')}
              codePlaceholder={t('tasks.detail.commit-code-placeholder')}
              codeDefault={codes?.commit_code}
              confirmLabel={t('tasks.detail.commit-button')}
              busyLabel={t('tasks.detail.committing')}
              onConfirm={(message, code) =>
                act('commit', { message, confirmation_code: code ?? '' }, t('tasks.detail.committed'))
              }
            />
          ) : null}
          {done && patch && data.confirm_codes_on_web ? <WebCodes taskId={taskId} onCodes={(c) => setMinted({ taskId, codes: c })} /> : null}
          {running ? (
            <>
              <Button size="xs" variant="light" onClick={() => act('pause', {}, t('tasks.detail.paused'))}>
                {t('tasks.detail.pause')}
              </Button>
              <Button size="xs" variant="light" onClick={() => act('resume', {}, t('tasks.detail.resumed'))}>
                {t('tasks.detail.resume')}
              </Button>
              <ConfirmButton
                size="xs"
                variant="light"
                label={t('tasks.detail.instruct')}
                title={t('tasks.detail.instruct-title')}
                askText
                textLabel={t('tasks.detail.instruct-label')}
                confirmLabel={t('tasks.detail.instruct-send')}
                busyLabel={t('tasks.detail.instruct-sending')}
                onConfirm={(text) => act('instruct', { text }, t('tasks.detail.instructed'))}
              />
              <ConfirmButton
                size="xs"
                color="red"
                variant="light"
                label={t('tasks.detail.cancel')}
                title={t('tasks.detail.cancel-title')}
                message={t('tasks.detail.cancel-message')}
                confirmLabel={t('tasks.detail.cancel')}
                busyLabel={t('tasks.detail.cancelling')}
                onConfirm={() => act('cancel', {}, t('tasks.detail.cancelled'))}
              />
            </>
          ) : null}
          {!running ? (
            <>
              <ConfirmButton
                size="xs"
                variant="subtle"
                color="teal"
                label={t('tasks.detail.good')}
                title={t('tasks.detail.good-title')}
                askText
                textLabel={t('tasks.detail.good-reason')}
                textDefault="ok"
                textRequired={false}
                confirmLabel={t('tasks.detail.record')}
                busyLabel={t('tasks.detail.recording')}
                onConfirm={(reason) => act('note', { verdict: 'good', reason }, t('tasks.detail.recorded'))}
              />
              <ConfirmButton
                size="xs"
                variant="subtle"
                color="red"
                label={t('tasks.detail.bad')}
                title={t('tasks.detail.bad-title')}
                askText
                textLabel={t('tasks.detail.bad-reason')}
                confirmLabel={t('tasks.detail.record')}
                busyLabel={t('tasks.detail.recording')}
                onConfirm={(reason) => act('note', { verdict: 'bad', reason }, t('tasks.detail.recorded'))}
              />
            </>
          ) : null}
        </Group>
        {codes ? (
          <Alert color="teal" mt="sm" title={t('tasks.detail.web-codes-shown', { minutes: codes.expires_in_minutes })} withCloseButton onClose={() => setMinted(null)}>
            <Stack gap={6}>
              <Text size="sm" style={{ wordBreak: 'break-all' }}>
                {t('tasks.detail.web-codes-patch', { sha: codes.patch_sha256, lines: codes.lines, files: codes.files.join(', ') })}
              </Text>
              <CodeLine label={t('tasks.detail.apply-code-label')} value={codes.apply_code} />
              <CodeLine label={t('tasks.detail.commit-code-label')} value={codes.commit_code} />
              <Text size="xs" c="dimmed">
                {t('tasks.detail.web-codes-note')}
              </Text>
            </Stack>
          </Alert>
        ) : null}
      </Card>
      {showApplyError && applyError ? (
        <Alert color="red" title={t('tasks.detail.apply-error-title')}>
          <Stack gap="xs">
            <Text size="sm">{t('tasks.detail.apply-error-head', { head: short(applyError.head, 80) })}</Text>
            <Text size="sm">{t('tasks.detail.apply-error-files')}</Text>
            <Stack gap={0}>
              {applyError.failed_files.map((f) => (
                <Text key={f} size="sm" ff="monospace">
                  {f}
                </Text>
              ))}
            </Stack>
            <Text size="sm">{t('tasks.detail.apply-error-choose')}</Text>
            <Group gap="xs">
              <Button size="xs" onClick={rerun} disabled={rerunning} aria-busy={rerunning}>
                {rerunning ? t('tasks.detail.rerunning') : t('tasks.detail.rerun')}
              </Button>
              <Button size="xs" variant="light" onClick={() => act('apply-error/dismiss', {}, t('tasks.detail.dismissed'))}>
                {t('tasks.detail.dismiss-patch')}
              </Button>
            </Group>
            <Text size="sm">
              {t('tasks.detail.apply-error-manual')}
            </Text>
          </Stack>
        </Alert>
      ) : null}
      <Tabs defaultValue="progress" keepMounted={false}>
        <Tabs.List>
          <Tabs.Tab value="progress">{t('tasks.detail.tab-progress')}</Tabs.Tab>
          <Tabs.Tab value="result">{t('tasks.detail.tab-result')}</Tabs.Tab>
          <Tabs.Tab value="diff">{t('tasks.detail.tab-diff')}</Tabs.Tab>
          <Tabs.Tab value="journal">{t('tasks.detail.tab-journal')}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="progress" pt="sm">
          <Card withBorder>
            <KeyValue
              rows={[
                [t('tasks.detail.elapsed'), log.elapsed ?? s.elapsed ?? '—'],
                [t('tasks.detail.doing'), log.now ?? s.now ?? (running ? s.step : '—') ?? '—'],
                ...(s.waiting_for ? ([[t('tasks.detail.waiting'), s.waiting_for]] as [string, string][]) : []),
                ...(log.fast_path ? ([[t('tasks.detail.fast-path'), short(log.fast_path, 200)]] as [string, string][]) : []),
              ]}
            />
            {(log.progress ?? []).length ? (
              <Timeline active={(log.progress ?? []).length} bulletSize={12} lineWidth={2} mt="md">
                {(log.progress as string[]).map((line, i) => (
                  <Timeline.Item key={i}>
                    <Text size="sm">{line}</Text>
                  </Timeline.Item>
                ))}
              </Timeline>
            ) : (
              <Empty>{log.note ?? t('tasks.detail.no-steps')}</Empty>
            )}
          </Card>
        </Tabs.Panel>
        <Tabs.Panel value="result" pt="sm">
          <Card withBorder>
            {done ? (
              <Stack>
                <KeyValue
                  rows={[
                    [t('tasks.detail.status'), result.status ?? '—'],
                    [t('tasks.detail.worker'), result.worker ?? '—'],
                    [t('tasks.detail.repo'), result.repo_path ?? '—'],
                    ...(log.result
                      ? ([
                          [t('tasks.detail.self-test'), log.result.verified ? t('tasks.detail.self-test-pass') : t('tasks.detail.self-test-fail')],
                          [t('tasks.detail.duration'), log.result.wall_seconds ? t('tasks.detail.duration-seconds', { seconds: Math.round(log.result.wall_seconds) }) : '—'],
                          [t('tasks.detail.changed-files'), (log.result.changed_files ?? []).join(', ') || '—'],
                          ...(typeof log.result.patch_added === 'number'
                            ? ([[t('tasks.detail.lines-added'), `+${log.result.patch_added}`]] as [string, string][])
                            : []),
                          ...(typeof log.result.patch_removed === 'number'
                            ? ([[t('tasks.detail.lines-removed'), `−${log.result.patch_removed}`]] as [string, string][])
                            : []),
                        ] as [string, string][])
                      : []),
                  ]}
                />
                {result.summary ? (
                  <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
                    {result.summary}
                  </Text>
                ) : null}
              </Stack>
            ) : (
              <Empty>{t('tasks.detail.not-done')}</Empty>
            )}
          </Card>
        </Tabs.Panel>
        <Tabs.Panel value="diff" pt="sm">
          <Card withBorder p={0}>
            {patch ? <DiffView patch={patch} /> : <Empty>{t('tasks.detail.no-patch')}</Empty>}
          </Card>
        </Tabs.Panel>
        <Tabs.Panel value="journal" pt="sm">
          <Stack>
            <Card withBorder>
              <KeyValue
                rows={[
                  [t('tasks.detail.requests'), String(data.journal.requests?.count ?? 0)],
                  [t('tasks.detail.tokens'), `${data.journal.requests?.prompt_tokens ?? 0} / ${data.journal.requests?.completion_tokens ?? 0}`],
                  [t('tasks.detail.model-time'), t('tasks.detail.model-seconds', { seconds: data.journal.requests?.model_seconds ?? 0 })],
                  [t('tasks.detail.errors'), (data.journal.requests?.errors ?? []).length ? short((data.journal.requests.errors as string[]).join('; '), 300) : t('tasks.detail.no-errors')],
                ]}
              />
            </Card>
            {data.journal.notes.length ? (
              <Card withBorder>
                <Text fw={600} mb={4}>
                  {t('tasks.detail.notes')}
                </Text>
                {data.journal.notes.map((n, i) => (
                  <Text key={i} size="sm">
                    {fmtTime(n.at ?? n.ts)} · {n.verdict}: {n.reason}
                  </Text>
                ))}
              </Card>
            ) : null}
            <Card withBorder>
              <Text fw={600} mb={4}>
                {t('tasks.detail.runs')}
              </Text>
              {data.journal.runs.length ? <JsonView data={data.journal.runs} /> : <Empty>{t('tasks.detail.no-runs')}</Empty>}
            </Card>
          </Stack>
        </Tabs.Panel>
      </Tabs>
    </Stack>
  )
}

// The owner proves both factors again; the codes come back once and are never stored by the page.
function WebCodes({ taskId, onCodes }: { taskId: string; onCodes: (codes: Codes) => void }) {
  const t = useT()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const close = () => {
    setOpen(false)
    setPassword('')
    setCode('')
  }
  return (
    <>
      <Button size="xs" variant="light" onClick={() => setOpen(true)}>
        {t('tasks.detail.web-codes')}
      </Button>
      <Modal opened={open} onClose={close} title={t('tasks.detail.web-codes-title')} centered>
        <Stack gap="xs">
          <Text size="sm">{t('tasks.detail.web-codes-message')}</Text>
          <PasswordInput
            label={t('settings.totp.password')}
            value={password}
            onChange={(e) => setPassword(e.currentTarget.value)}
            autoComplete="current-password"
          />
          <TextInput
            label={t('settings.totp.current-code')}
            value={code}
            onChange={(e) => setCode(e.currentTarget.value)}
            maxLength={6}
            inputMode="numeric"
            autoComplete="one-time-code"
          />
          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              {t('common.cancel')}
            </Button>
            <Button
              disabled={busy || !password || code.length !== 6}
              aria-busy={busy}
              onClick={async () => {
                setBusy(true)
                try {
                  const res = await attempt(() =>
                    post<Codes>(`/api/tasks/${encodeURIComponent(taskId)}/confirm-codes`, { password, code }),
                  )
                  if (res) {
                    onCodes(res)
                    close()
                  }
                } finally {
                  setBusy(false)
                }
              }}
            >
              {busy ? t('tasks.detail.web-codes-getting') : t('tasks.detail.web-codes-get')}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </>
  )
}

function CodeLine({ label, value }: { label: string; value: string }) {
  const t = useT()
  return (
    <Group gap="xs" wrap="nowrap">
      <Text size="sm" style={{ minWidth: 0 }}>
        {label}:
      </Text>
      <Code>{value}</Code>
      <CopyButton value={value}>
        {({ copied, copy }) => (
          <Button size="compact-xs" variant="light" onClick={copy}>
            {copied ? t('settings.totp.copied') : t('settings.totp.copy')}
          </Button>
        )}
      </CopyButton>
    </Group>
  )
}
