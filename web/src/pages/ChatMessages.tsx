// Chat page — how one conversation's messages, tool calls, permission
// questions and forms are drawn. Split out of Chat.tsx (the page and its
// conversation engine stay there).
import {
  Alert,
  Box,
  Button,
  Card,
  Checkbox,
  Code,
  Collapse,
  Group,
  Paper,
  Radio,
  Stack,
  Text,
  TextInput,
  UnstyledButton,
} from '@mantine/core'
import {
  IconAlertTriangle,
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconTool,
} from '@tabler/icons-react'
import { useMemo, useState } from 'react'
import { post } from '../api'
import { ConfirmButton, JsonView, Markdown } from '../components/common'
import { go } from '../router'
import { useT, type DictKey, type TFunction } from '../i18n'
import { attempt, short } from '../util'
import type { ToolState, Part, Message, Permission, Form } from './Chat'
import { OC } from './Chat.api'

const KITE_TOOLS: Record<string, DictKey> = {
  start_task: 'chat.tool.start-task',
  task_status: 'chat.tool.task-status',
  wait_task: 'chat.tool.wait-task',
  task_log: 'chat.tool.task-log',
  task_result: 'chat.tool.task-result',
  apply_result: 'chat.tool.apply-result',
  commit_result: 'chat.tool.commit-result',
  repo_status: 'chat.tool.repo-status',
  run_command: 'chat.tool.run-command',
  send_instruction: 'chat.tool.send-instruction',
  pause_task: 'chat.tool.pause-task',
  resume_task: 'chat.tool.resume-task',
  cancel_task: 'chat.tool.cancel-task',
  list_tasks: 'chat.tool.list-tasks',
  worker_status: 'chat.tool.worker-status',
  note_task: 'chat.tool.note-task',
  remember: 'chat.tool.remember',
  memory_show: 'chat.tool.memory-show',
  memory_forget: 'chat.tool.memory-forget',
  repo_config: 'chat.tool.repo-config',
  doctor: 'chat.tool.doctor',
  cleanup: 'chat.tool.cleanup',
  worker_restart: 'chat.tool.worker-restart',
  update_kite: 'chat.tool.update-kite',
  bench_start: 'chat.tool.bench-start',
  bench_history: 'chat.tool.bench-history',
}

const OTHER_TOOLS: Record<string, DictKey> = { shell: 'chat.tool.shell', question: 'chat.tool.question', read: 'chat.tool.read', glob: 'chat.tool.glob', grep: 'chat.tool.grep' }

function toolLabel(name: string, t: TFunction): string {
  const kite = name.match(/^kite[_.:-](.+)$/)
  if (kite) {
    const key = KITE_TOOLS[kite[1]]
    return key ? t(key) : kite[1]
  }
  const other = OTHER_TOOLS[name]
  return other ? t(other) : name
}

function toolOutput(state: ToolState): string {
  return (state.content ?? [])
    .map((c) => (c.type === 'text' ? c.text ?? '' : JSON.stringify(c)))
    .join('\n')
    .trim()
}

function parseJson(text: string): any {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

// ---------------------------------------------------------------- messages
export function MessageView({ message: m }: { message: Message }) {
  const t = useT()
  switch (m.type) {
    case 'user':
      return (
        <Group justify="flex-end">
          <div className="bubble-user">{m.text}</div>
        </Group>
      )
    case 'assistant':
      return (
        <Stack gap={6}>
          <AssistantParts parts={m.content ?? []} />
          {m.error ? (
            <Alert color="red" py={6} title={t('chat.model-error')}>
              {m.error.message}
            </Alert>
          ) : null}
        </Stack>
      )
    case 'shell':
      return (
        <Card withBorder p="xs">
          <Text size="xs" c="dimmed">
            shell ({m.status})
          </Text>
          <Code block>{`$ ${m.command}\n${m.output?.output ?? ''}`}</Code>
        </Card>
      )
    case 'idle':
      if (m.outcome === 'failed' && m.error)
        return (
          <Alert color="red" py={6} title={t('chat.turn-error')}>
            {m.error.message}
          </Alert>
        )
      if (m.outcome === 'interrupted')
        return (
          <Text size="xs" c="dimmed" ta="center">
            {t('chat.stopped')}
          </Text>
        )
      return null
    case 'synthetic':
    case 'system':
    case 'skill':
      return <Fold label={m.description || (m.type === 'skill' ? 'skill' : t('chat.system-note'))} text={m.text ?? ''} />
    case 'agent-switched':
      return (
        <Text size="xs" c="dimmed" ta="center">
          {t('chat.agent-switched', { agent: m.agent ?? '' })}
        </Text>
      )
    case 'model-switched':
      return (
        <Text size="xs" c="dimmed" ta="center">
          {t('chat.model-switched', { model: m.model?.id ?? '' })}
        </Text>
      )
    default:
      if (m.type.startsWith('compaction'))
        return (
          <Text size="xs" c="dimmed" ta="center">
            {t('chat.compaction')}
          </Text>
        )
      return null
  }
}

function Fold({ label, text }: { label: string; text: string }) {
  const [open, setOpen] = useState(false)
  return (
    <Box>
      <UnstyledButton onClick={() => setOpen((o) => !o)}>
        <Group gap={4} c="dimmed">
          {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          <Text size="xs">{label}</Text>
        </Group>
      </UnstyledButton>
      <Collapse expanded={open}>
        <Text size="sm" c="dimmed" style={{ whiteSpace: 'pre-wrap' }} pl="md">
          {text}
        </Text>
      </Collapse>
    </Box>
  )
}

export function AssistantParts({ parts, streaming }: { parts: Part[]; streaming?: boolean }) {
  const t = useT()
  return (
    <Stack gap={6}>
      {parts.map((p, i) => {
        if (p.type === 'text')
          return p.text.trim() ? (
            <div key={i} className="chat-bubble-agent">
              <Markdown text={p.text} />
            </div>
          ) : null
        if (p.type === 'reasoning') return p.text.trim() ? <Fold key={i} label={t('chat.thinking')} text={p.text} /> : null
        return <ToolCard key={p.id} name={p.name} state={p.state} />
      })}
      {streaming && parts.length === 0 ? (
        <div className="chat-bubble-agent chat-typing" role="status">
          <span className="chat-typing-dots" aria-hidden="true">
            <span />
            <span />
            <span />
          </span>
          <span>{t('chat.writing')}</span>
        </div>
      ) : null}
    </Stack>
  )
}

function ToolCard({ name, state }: { name: string; state: ToolState }) {
  const t = useT()
  const [open, setOpen] = useState(false)
  const output = toolOutput(state)
  const result = useMemo(() => parseJson(output), [output])
  const isKite = /^kite[_.:-]/.test(name)
  const tool = name.replace(/^kite[_.:-]/, '')
  const summary = toolSummary(tool, state.input)
  const color = state.status === 'error' ? 'red' : state.status === 'completed' ? 'teal' : 'blue'
  return (
    <Paper withBorder p={8} radius="md">
      <Group gap={8} wrap="nowrap" className="clickable" onClick={() => setOpen((o) => !o)} style={{ borderRadius: 6 }}>
        {state.status === 'completed' ? (
          <IconCheck size={16} color={`var(--mantine-color-${color}-5)`} />
        ) : state.status === 'error' ? (
          <IconAlertTriangle size={16} color="var(--mantine-color-red-5)" />
        ) : (
          <span className="chat-tool-dot" role="img" aria-label={t('common.loading')} />
        )}
        <IconTool size={14} color="var(--mantine-color-dimmed)" />
        <Text size="sm" fw={600}>
          {toolLabel(name, t)}
        </Text>
        <Text size="sm" c="dimmed" truncate style={{ flex: 1 }}>
          {summary}
        </Text>
        {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
      </Group>
      {state.status === 'error' && state.error ? (
        <Text size="sm" c="red" mt={4}>
          {state.error.message}
        </Text>
      ) : null}
      {isKite && result ? <KiteActions tool={tool} result={result} /> : null}
      <Collapse expanded={open}>
        <Stack gap={6} mt={6}>
          {state.input !== undefined ? (
            <>
              <Text size="xs" c="dimmed">
                {t('chat.tool-input')}
              </Text>
              <JsonView data={state.input} maxHeight={220} />
            </>
          ) : null}
          {output ? (
            <>
              <Text size="xs" c="dimmed">
                {t('chat.tool-output')}
              </Text>
              <JsonView data={result ?? output} maxHeight={320} />
            </>
          ) : null}
        </Stack>
      </Collapse>
    </Paper>
  )
}

function toolSummary(tool: string, input: any): string {
  if (!input || typeof input !== 'object') return typeof input === 'string' ? short(input, 90) : ''
  if (tool === 'start_task') return short(`${input.goal ?? ''}${input.repo ? ` · ${input.repo}` : ''}`, 110)
  if (input.command) return short(input.command, 110)
  if (input.task_id) return input.task_id
  if (input.repo) return input.repo
  if (input.questions?.[0]?.question) return short(input.questions[0].question, 110)
  return short(JSON.stringify(input), 110)
}

// Apply/commit clicks use the shared ConfirmButton (V4-10): one busy
// standard app-wide — confirm disabled with the running action as its
// label ("Đang áp…"/"Đang commit…"), never a spinning circle.
/** Buttons under Kite's tool results: open the task; apply and commit are the owner's clicks. */
function KiteActions({ tool, result }: { tool: string; result: any }) {
  const t = useT()
  const taskId: string | undefined = result?.task_id
  if (!taskId) return null
  const ready = tool === 'task_result' && result.ready && result.patch
  const applied = tool === 'apply_result' && result.applied
  return (
    <Group gap="xs" mt={6}>
      <Button size="compact-xs" variant="light" onClick={() => go(`/tasks/${encodeURIComponent(taskId)}`)}>
        {t('chat.open-task')}
      </Button>
      {ready ? (
        <ConfirmButton
          size="compact-xs"
          color="teal"
          label={t('chat.apply-patch')}
          title={t('chat.apply-patch-title')}
          message={<Text size="sm">{t('chat.apply-patch-message', { task: taskId })}</Text>}
          confirmLabel={t('chat.apply')}
          busyLabel={t('chat.applying')}
          onConfirm={() => attempt(() => post(`/api/tasks/${encodeURIComponent(taskId)}/apply`), t('chat.applied'))}
        />
      ) : null}
      {ready || applied ? (
        <ConfirmButton
          size="compact-xs"
          variant="light"
          label={t('chat.commit')}
          title={t('chat.commit-title')}
          askText
          textLabel={t('chat.commit-message-label')}
          message={<Text size="sm">{t('chat.commit-explain')}</Text>}
          confirmLabel={t('chat.tool.commit-result')}
          busyLabel={t('chat.committing')}
          onConfirm={(message) => attempt(() => post(`/api/tasks/${encodeURIComponent(taskId)}/commit`, { message }), t('chat.committed'))}
        />
      ) : null}
    </Group>
  )
}

export function PermissionCard({ permission: p, onAnswer }: { permission: Permission; onAnswer: (p: Permission, d: 'once' | 'reject') => void }) {
  const t = useT()
  return (
    <Alert color="yellow" title={p.action === 'shell' ? t('chat.permission-shell') : t('chat.permission-other', { action: p.action })}>
      <Stack gap="xs">
        {p.message ? <Text size="sm">{p.message}</Text> : null}
        <Code block>{p.resources.join('\n')}</Code>
        <Group gap="xs">
          <Button size="xs" color="yellow" onClick={() => onAnswer(p, 'once')}>
            {t('chat.allow-once')}
          </Button>
          <Button size="xs" variant="default" onClick={() => onAnswer(p, 'reject')}>
            {t('chat.reject')}
          </Button>
        </Group>
      </Stack>
    </Alert>
  )
}

export function FormCard({ form, sessionId, onDone }: { form: Form; sessionId: string; onDone: () => void }) {
  const t = useT()
  const [answer, setAnswer] = useState<Record<string, string | string[]>>({})
  const [custom, setCustom] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const complete = form.fields.every((f) => {
    const v = custom[f.key]?.trim() || answer[f.key]
    return Array.isArray(v) ? v.length > 0 : !!v
  })
  return (
    <Card withBorder>
      <Text fw={600} mb="xs">
        {t('chat.agent-asks')}
      </Text>
      <Stack gap="md">
        {form.fields.map((f) => (
          <Stack key={f.key} gap={6}>
            <Text size="sm" fw={500}>
              {f.description || f.title}
            </Text>
            {f.options?.length ? (
              f.multiple || f.type === 'array' ? (
                <Checkbox.Group value={(answer[f.key] as string[]) ?? []} onChange={(v) => setAnswer((a) => ({ ...a, [f.key]: v }))}>
                  <Stack gap={4}>
                    {f.options.map((o) => (
                      <Checkbox key={o.value} value={o.value} label={o.label ?? o.value} description={o.description} />
                    ))}
                  </Stack>
                </Checkbox.Group>
              ) : (
                <Radio.Group value={(answer[f.key] as string) ?? ''} onChange={(v) => setAnswer((a) => ({ ...a, [f.key]: v }))}>
                  <Stack gap={4}>
                    {f.options.map((o) => (
                      <Radio key={o.value} value={o.value} label={o.label ?? o.value} description={o.description} />
                    ))}
                  </Stack>
                </Radio.Group>
              )
            ) : null}
            {f.custom || !f.options?.length ? (
              <TextInput
                size="sm"
                placeholder={f.options?.length ? t('chat.answer-custom') : t('chat.answer-placeholder')}
                value={custom[f.key] ?? ''}
                onChange={(e) => {
                  const value = e.currentTarget.value
                  setCustom((c) => ({ ...c, [f.key]: value }))
                }}
              />
            ) : null}
          </Stack>
        ))}
        <Group>
          <Button
            size="xs"
            disabled={!complete || busy}
            aria-busy={busy}
            onClick={async () => {
              setBusy(true)
              const body: Record<string, string | string[]> = {}
              for (const f of form.fields) body[f.key] = custom[f.key]?.trim() || answer[f.key]
              const ok = await attempt(() => post(`${OC}/session/${sessionId}/form/${form.id}/reply`, { answer: body }))
              setBusy(false)
              if (ok !== undefined) onDone()
            }}
          >
            {t('chat.answer')}
          </Button>
        </Group>
      </Stack>
    </Card>
  )
}
