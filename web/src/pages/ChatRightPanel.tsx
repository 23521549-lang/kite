// Chat page — the right rail: Kế hoạch (plans and their schedules) and
// Báo cáo (secretary reports) tabs. Split out of Chat.tsx.
import { ActionIcon, Box, Button, Card, Group, Stack, Text, TextInput, Textarea } from '@mantine/core'
import { IconChevronRight, IconFileText, IconList, IconX } from '@tabler/icons-react'
import { useState } from 'react'
import {
  WEEKDAYS,
  createPlan,
  createPlanSchedule,
  deletePlan,
  deletePlanSchedule,
  getPlan,
  loadSecretaryReport,
  scheduleSummary,
  updatePlanSchedule,
  type PlanRow,
  type ScheduleRow,
  type SecretaryReport,
} from './Chat.api'
import { planFileName, planTitle } from './planName'
import { Markdown } from '../components/common'
import { useLanguage, useT, type DictKey } from '../i18n'
import { attempt, notifyError } from '../util'

// ---------------------------------------------------------------- report dates
// Ngày báo cáo thư ký (YYYY-MM-DD) hiển thị theo ngôn ngữ, không qua Date
// để tránh lệch múi giờ: VI dd/mm/yyyy, EN mm/dd/yyyy.
function fmtReportDate(iso: string, language: string): string {
  const [y, m, d] = iso.split('-')
  if (!y || !m || !d) return iso
  return language === 'en' ? `${m}/${d}/${y}` : `${d}/${m}/${y}`
}

// ---------------------------------------------------------------- right rail
export function RightStrip({ planCount, reportCount, onOpen }: { planCount: number; reportCount: number; onOpen: (tab: 'plans' | 'reports') => void }) {
  const t = useT()
  return (
    <Box className="chat-right-strip">
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('plans')} title={t('chat.plans')} aria-label={t('chat.plans')}>
        <IconList size={18} />
        {planCount > 0 ? <span className="chat-strip-count">{planCount}</span> : null}
      </button>
      <button type="button" className="chat-strip-btn" onClick={() => onOpen('reports')} title={t('chat.reports')} aria-label={t('chat.reports')}>
        <IconFileText size={18} />
        {reportCount > 0 ? <span className="chat-strip-count">{reportCount}</span> : null}
      </button>
    </Box>
  )
}

export function RightPanel({
  width,
  tab,
  onTab,
  plans,
  reports,
  onSchedulesChanged,
  onClose,
  mobile,
}: {
  width: number
  tab: 'plans' | 'reports'
  onTab: (tab: 'plans' | 'reports') => void
  plans: PlanRow[]
  reports: SecretaryReport[]
  onSchedulesChanged: () => void
  onClose: () => void
  mobile?: boolean
}) {
  const t = useT()
  return (
    <Box className={`chat-right${mobile ? ' mobile-open' : ''}`} style={{ width }}>
      <Box className="chat-right-head">
        <div className="chat-right-title-row">
          <span className="chat-right-title">{t('chat.right-title')}</span>
          <ActionIcon variant="subtle" size="sm" onClick={onClose} aria-label={t('chat.right-collapse')}>
            <IconX size={16} />
          </ActionIcon>
        </div>
        <div className="chat-pill-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === 'plans'} className={`chat-pill-tab${tab === 'plans' ? ' active' : ''}`} onClick={() => onTab('plans')}>
            <IconList size={16} />
            {t('chat.plans')}
            <span className="chat-pill-count">{plans.length}</span>
          </button>
          <span className="chat-pill-sep" aria-hidden="true" />
          <button type="button" role="tab" aria-selected={tab === 'reports'} className={`chat-pill-tab${tab === 'reports' ? ' active' : ''}`} onClick={() => onTab('reports')}>
            <IconFileText size={16} />
            {t('chat.reports')}
            <span className="chat-pill-count">{reports.length}</span>
          </button>
        </div>
      </Box>
      <Box className="chat-right-body">
        {tab === 'plans' ? <PlansTab plans={plans} onChanged={onSchedulesChanged} /> : <ReportsTab reports={reports} />}
      </Box>
    </Box>
  )
}

// ---------------------------------------------------------------- Kế hoạch tab
const WEEKDAY_KEYS: Record<number, DictKey> = {
  1: 'chat.weekday.mon',
  2: 'chat.weekday.tue',
  3: 'chat.weekday.wed',
  4: 'chat.weekday.thu',
  5: 'chat.weekday.fri',
  6: 'chat.weekday.sat',
  7: 'chat.weekday.sun',
}

function WeekdayPicker({ value, onChange }: { value: number[]; onChange: (v: number[]) => void }) {
  const t = useT()
  return (
    <div className="chat-weekdays">
      {WEEKDAYS.map((d) => (
        <button
          key={d.value}
          type="button"
          className="chat-weekday"
          aria-pressed={value.includes(d.value)}
          onClick={() => onChange(value.includes(d.value) ? value.filter((v) => v !== d.value) : [...value, d.value].sort())}
        >
          {t(WEEKDAY_KEYS[d.value])}
        </button>
      ))}
    </div>
  )
}

function PlansTab({ plans, onChanged }: { plans: PlanRow[]; onChanged: () => void }) {
  const t = useT()
  const [editing, setEditing] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [openDraft, setOpenDraft] = useState<string | null>(null)
  // Nội dung .md đọc từ máy chủ (/api/chat/plans/{name}), không còn bản nháp localStorage.
  const [contents, setContents] = useState<Record<string, string>>({})
  const openPlan = async (name: string) => {
    setOpenDraft((o) => (o === name ? null : name))
    if (contents[name] === undefined) {
      try {
        const got = await getPlan(name)
        setContents((c) => ({ ...c, [name]: got.content }))
      } catch (e) {
        notifyError(e, t('chat.plan-load-error'))
      }
    }
  }

  // C15(b): xóa hẳn kế hoạch (DELETE /api/chat/plans/{name} đã có từ BE,
  // xóa luôn lịch chạy của nó) — khác "Xóa lịch" trong form Sửa (chỉ gỡ lịch).
  const deletePlanRow = async (plan: PlanRow) => {
    if (!confirm(t('chat.delete-plan-confirm', { name: plan.name }))) return
    const res = await attempt(() => deletePlan(plan.name), t('chat.plan-deleted'))
    if (res !== undefined) {
      setContents((c) => {
        const next = { ...c }
        delete next[plan.name]
        return next
      })
      setOpenDraft((o) => (o === plan.name ? null : o))
      onChanged()
    }
  }

  return (
    <Stack gap={0}>
      {plans.length === 0 && !adding ? (
        <Text size="sm" c="dimmed">
          {t('chat.plans-empty')}
        </Text>
      ) : null}
      {plans.map((plan) => {
        const file = plan.plan_path.split('/').pop() ?? plan.plan_path
        return (
          <Box key={plan.plan_path} className="chat-plan-row">
            <Group justify="space-between" wrap="nowrap">
              {/* C15(a): tiêu đề là nút bấm thật (trước đây chỉ là Text có
                  onClick — probe tìm button theo tên file không thấy, bàn
                  phím cũng không bấm được); bấm để mở/đóng nội dung đọc. */}
              <button
                type="button"
                className="chat-plan-title"
                aria-expanded={openDraft === plan.name}
                onClick={() => void openPlan(plan.name)}
              >
                {planTitle(plan.name)}
              </button>
              <Group gap={8} wrap="nowrap">
                {editing === plan.plan_path ? null : (
                  <button type="button" className="chat-link-btn" onClick={() => setEditing(plan.plan_path)}>
                    {t('chat.plan-edit')}
                  </button>
                )}
                <button type="button" className="chat-link-btn danger" onClick={() => void deletePlanRow(plan)}>
                  {t('chat.plan-delete')}
                </button>
              </Group>
            </Group>
            <div className="chat-plan-meta">
              <span className="chat-plan-file">{file}</span>
              <span className="chat-plan-sched">{plan.schedule ? scheduleSummary(plan.schedule) : t('chat.plan-no-schedule')}</span>
            </div>
            {editing === plan.plan_path ? (
              <ScheduleEditor
                planPath={plan.plan_path}
                schedule={plan.schedule}
                onDone={() => {
                  setEditing(null)
                  onChanged()
                }}
                onCancel={() => setEditing(null)}
              />
            ) : null}
            {openDraft === plan.name ? (
              contents[plan.name] === undefined ? (
                // Nội dung kế hoạch đang nạp: thanh mờ đúng hình đoạn văn
                // sắp hiện (mẫu .chat-skel của trang), không chữ chờ trơ.
                <div role="status" aria-label={t('common.loading')} style={{ marginTop: 6 }}>
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '92%' }} aria-hidden="true" />
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '78%' }} aria-hidden="true" />
                  <div className="chat-skel chat-skel-ctx-line" style={{ width: '64%' }} aria-hidden="true" />
                </div>
              ) : (
                <Text size="sm" c="dimmed" mt={6} style={{ whiteSpace: 'pre-wrap' }}>
                  {contents[plan.name] || `(${t('chat.plan-empty')})`}
                </Text>
              )
            ) : null}
          </Box>
        )
      })}
      {adding ? (
        <AddPlanForm onDone={() => { setAdding(false); onChanged() }} onCancel={() => setAdding(false)} />
      ) : (
        <button type="button" className="chat-plan-add" onClick={() => setAdding(true)}>
          + {t('chat.plan-add')}
        </button>
      )}
    </Stack>
  )
}

// Compact schedule editor: one line by default, the edit form only opens
// on "Sửa" / "Đặt lịch", and collapses again after save or delete.
function ScheduleEditor({ planPath, schedule, onDone, onCancel }: { planPath: string; schedule: ScheduleRow | null; onDone: () => void; onCancel: () => void }) {
  const t = useT()
  const { language } = useLanguage()
  const [weekdays, setWeekdays] = useState<number[]>(schedule?.weekdays ?? [1, 3, 5])
  const [runAt, setRunAt] = useState(schedule?.run_at ?? '08:00')
  const [busy, setBusy] = useState(false)
  const valid = /^\d{2}:\d{2}$/.test(runAt) && weekdays.length > 0
  return (
    <Stack gap={6} mt={8}>
      <WeekdayPicker value={weekdays} onChange={setWeekdays} />
      <Group gap={6} wrap="nowrap">
        <TextInput type="time" lang={language === 'en' ? 'en-US' : 'vi-VN'} value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label={t('chat.plan-run-time')} />
        <Button
          size="xs"
          disabled={!valid || busy}
          aria-busy={busy}
          onClick={async () => {
            setBusy(true)
            const res = schedule
              ? await attempt(() => updatePlanSchedule(schedule.id, { run_at: runAt, weekdays }), t('chat.plan-schedule-saved'))
              : await attempt(() => createPlanSchedule({ plan_path: planPath, run_at: runAt, weekdays }), t('chat.plan-schedule-set'))
            setBusy(false)
            if (res) onDone()
          }}
        >
          {t('chat.plan-save')}
        </Button>
        <button type="button" className="chat-link-btn" onClick={onCancel}>
          {t('chat.plan-cancel')}
        </button>
      </Group>
      {schedule ? (
        <Box>
          <button
            type="button"
            className="chat-link-btn danger"
            onClick={async () => {
              const done = await attempt(() => deletePlanSchedule(schedule.id), t('chat.plan-schedule-deleted'))
              if (done !== undefined) onDone()
            }}
          >
            {t('chat.plan-schedule-delete')}
          </button>
        </Box>
      ) : null}
    </Stack>
  )
}

function AddPlanForm({ onDone, onCancel }: { onDone: () => void; onCancel: () => void }) {
  const t = useT()
  const { language } = useLanguage()
  const [name, setName] = useState('')
  const [content, setContent] = useState('')
  // Lịch chạy là tùy chọn (demo có kế hoạch "Chưa đặt lịch"; BE nhận
  // schedule vắng mặt): mặc định không chọn thứ nào = chưa đặt lịch,
  // không tự gán lịch T2/4/6 khi người dùng không chọn.
  const [weekdays, setWeekdays] = useState<number[]>([])
  const [runAt, setRunAt] = useState('08:00')
  const [busy, setBusy] = useState(false)
  // Tên gõ tự nhiên được slugify thành tên file ASCII máy chủ nhận
  // (planName.ts); slug rỗng (tên toàn ký tự lạ) là lỗi trường, không
  // để máy chủ trả 400 thành toast khó hiểu.
  const fileName = planFileName(name)
  const valid = fileName !== null && (weekdays.length === 0 || /^\d{2}:\d{2}$/.test(runAt))
  return (
    <Card withBorder p="sm" mt={8}>
      <Stack gap="xs">
        <Text fw={600} size="sm">
          {t('chat.plan-add')}
        </Text>
        <TextInput label={t('chat.plan-name')} placeholder={t('chat.plan-name-placeholder')} value={name} onChange={(e) => setName(e.currentTarget.value)} required error={name.trim() && fileName === null ? t('chat.plan-name-invalid') : undefined} />
        <Textarea label={t('chat.plan-content')} placeholder={t('chat.plan-content-placeholder')} autosize minRows={3} maxRows={8} value={content} onChange={(e) => setContent(e.currentTarget.value)} />
        <Text size="xs" fw={500}>
          {t('chat.plan-schedule-repeat')}
        </Text>
        <WeekdayPicker value={weekdays} onChange={setWeekdays} />
        {weekdays.length === 0 ? (
          <Text size="xs" c="dimmed">
            {t('chat.plan-no-schedule')}
          </Text>
        ) : (
          <TextInput type="time" lang={language === 'en' ? 'en-US' : 'vi-VN'} value={runAt} onChange={(e) => setRunAt(e.currentTarget.value)} w={110} size="xs" aria-label={t('chat.plan-run-time')} />
        )}
        <Group justify="flex-end">
          <Button variant="default" size="xs" onClick={onCancel}>
            {t('chat.plan-cancel')}
          </Button>
          <Button
            size="xs"
            disabled={!valid || busy}
            aria-busy={busy}
            onClick={async () => {
              const planPath = fileName as string
              setBusy(true)
              // Một lệnh tạo file .md trên máy chủ (/api/chat/plans), kèm
              // lịch chạy chỉ khi người dùng đã chọn thứ.
              const res = await attempt(
                () => createPlan({ name: planPath, content, ...(weekdays.length > 0 ? { schedule: { weekdays, run_at: runAt } } : {}) }),
                t('chat.plan-added'),
              )
              setBusy(false)
              if (res) onDone()
            }}
          >
            {t('chat.plan-add')}
          </Button>
        </Group>
      </Stack>
    </Card>
  )
}

// ---------------------------------------------------------------- Báo cáo tab
function ReportsTab({ reports }: { reports: SecretaryReport[] }) {
  const t = useT()
  const { language } = useLanguage()
  const [current, setCurrent] = useState<{ date: string; markdown: string } | null>(null)
  if (current)
    return (
      <Stack gap="xs">
        <Group gap="xs">
          <button type="button" className="chat-link-btn" onClick={() => setCurrent(null)}>
            ← {t('chat.reports')}
          </button>
          <Text size="sm" fw={600}>
            {fmtReportDate(current.date, language)}
          </Text>
        </Group>
        <Markdown text={current.markdown} />
      </Stack>
    )
  return (
    <Stack gap={6}>
      {reports.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t('chat.reports-empty')}
        </Text>
      ) : (
        reports.map((r) => (
          <button
            key={r.date}
            type="button"
            className="chat-env-row"
            onClick={async () => {
              const data = await attempt(() => loadSecretaryReport(r.date))
              if (data) setCurrent(data)
            }}
          >
            <Box style={{ flex: 1, minWidth: 0 }}>
              <span className="chat-env-name">{r.title || t('chat.report-title', { date: fmtReportDate(r.date, language) })}</span>
              {/* Dòng phụ như demo: tên file + giờ ghi 00:00, không lặp
                  ngày ISO thô đã có trong tiêu đề. */}
              <span className="chat-env-path">{r.date}.md · 00:00</span>
            </Box>
            <IconChevronRight size={15} />
          </button>
        ))
      )}
    </Stack>
  )
}
