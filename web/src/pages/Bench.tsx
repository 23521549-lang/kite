import { Badge, Button, Card, Group, Progress, Radio, SimpleGrid, Stack, Text, TextInput } from '@mantine/core'
import { useRef, useState } from 'react'
import RadarChart from '../components/RadarChart'
import { Empty, Loading, Page } from '../components/common'
import { useLanguage, useT, type DictKey, type Language } from '../i18n'
import { attempt, fmtTime, notifyError, notifyOk, useLoad } from '../util'
import {
  AXES,
  SET_KITE,
  SET_NAME_VI,
  createBenchSet,
  firstIdleKaggleWorker,
  formatPct,
  inferSuiteFromFile,
  listWorkers,
  loadBenchPage,
  runBenchSet,
  type BenchHistoryEntry,
  type BenchSet,
  type InferredSuite,
} from './Bench.api'
import './Bench.css'

// Chuỗi mới của trang (không sửa file i18n dùng chung): tiếng Việt là chuẩn
// demo đã duyệt, tiếng Anh đi kèm cho chế độ EN.
const STR: Record<Language, Record<string, string>> = {
  vi: {
    axesTitle: 'Năng lực theo 8 trục',
    axesNote: '100% = làm đúng hết task kiểm tra trục đó',
    latestRun: 'Lần chạy mới nhất',
    noRuns: 'Chưa có lần chạy nào.',
    suite: 'Bộ bench',
    date: 'Ngày',
    workerK: 'Worker Kaggle',
    model: 'Model',
    result: 'Kết quả',
    overall: 'Điểm tổng',
    level: 'Cấp độ',
    listTitle: 'Danh sách bench',
    tasksCount: 'task',
    kindKite: 'Nội bộ Kite',
    kindExternal: 'Bộ ngoài',
    kindCustom: 'Bộ tự thêm',
    originFile: 'tải file lên',
    originLink: 'link ngoài',
    importedOf: 'đã nhập',
    runBtn: 'Chạy bench',
    running: 'Đang chạy…',
    kaggleIdle: 'Đo trên worker Kaggle đang rảnh',
    noKaggle: 'Chưa có worker Kaggle rảnh.',
    noTasksRun: 'Chưa có task — thêm bench trước đã.',
    historyTitle: 'Lịch sử chạy bench',
    historyExternalNote: 'Dòng bộ ngoài chỉ hiện % đạt của bộ đó — không quy ra 8 trục, không có cấp độ Dreyfus.',
    historyLegacyNote: 'chưa có điểm 8 trục',
    addTitle: 'Thêm bench mới',
    addName: 'Tên bench',
    addMethod: 'Cách thêm bộ đề',
    addFile: 'Tải file từ máy',
    addUrl: 'Dán link bên ngoài',
    dropHint: 'Kéo-thả file .zip / .json / .md vào đây, hoặc bấm để chọn file',
    autoDetect: 'Tự nhận',
    autoUnknownKind: 'chưa rõ loại — BE nhận diện khi tải lên',
    autoUnknownCount: 'chưa đếm được — BE đếm sau khi tải lên',
    uploadBtn: 'Tải lên',
    fetchBtn: 'Tải về',
    downloading: 'Đang tải…',
    runStarted: 'Đã bắt đầu chạy bench ở nền.',
    pickFileFirst: 'Chọn file bộ đề trước đã.',
    pasteUrlFirst: 'Dán link bộ đề trước đã.',
    badUrl: 'Link chưa đúng dạng URL.',
  },
  en: {
    axesTitle: 'Capability across 8 axes',
    axesNote: '100% = all tasks checking that axis passed',
    latestRun: 'Latest run',
    noRuns: 'No runs yet.',
    suite: 'Bench suite',
    date: 'Date',
    workerK: 'Kaggle worker',
    model: 'Model',
    result: 'Result',
    overall: 'Overall',
    level: 'Level',
    listTitle: 'Bench suites',
    tasksCount: 'tasks',
    kindKite: 'Kite internal',
    kindExternal: 'External suite',
    kindCustom: 'Custom suite',
    originFile: 'file upload',
    originLink: 'external link',
    importedOf: 'imported',
    runBtn: 'Run bench',
    running: 'Running…',
    kaggleIdle: 'Runs on the idle Kaggle worker',
    noKaggle: 'No idle Kaggle worker.',
    noTasksRun: 'No tasks yet — add a bench first.',
    historyTitle: 'Bench run history',
    historyExternalNote: 'External-suite rows only show that suite’s pass rate — never converted to 8 axes, no Dreyfus level.',
    historyLegacyNote: 'no 8-axis scores yet',
    addTitle: 'Add a new bench',
    addName: 'Bench name',
    addMethod: 'How to add the suite',
    addFile: 'Upload a file',
    addUrl: 'Paste an external link',
    dropHint: 'Drop a .zip / .json / .md file here, or click to choose one',
    autoDetect: 'Detected',
    autoUnknownKind: 'unknown kind — the back end identifies it on upload',
    autoUnknownCount: 'not counted yet — the back end counts after upload',
    uploadBtn: 'Upload',
    fetchBtn: 'Download',
    downloading: 'Downloading…',
    runStarted: 'Bench started in the background.',
    pickFileFirst: 'Choose a suite file first.',
    pasteUrlFirst: 'Paste a suite link first.',
    badUrl: 'That does not look like a URL.',
  },
}

// Tên trục hiển thị (khóa i18n có sẵn, không thêm khóa mới).
const AXIS_LABEL_BY_NAME: Record<string, DictKey> = {
  Coding: 'bench.axis.coding',
  'Phân tích': 'bench.axis.phan-tich',
  'Suy luận': 'bench.axis.suy-luan',
  'Tốc độ': 'bench.axis.toc-do',
  'Đúng việc': 'bench.axis.dung-viec',
  'Chi phí': 'bench.axis.chi-phi',
  'Ổn định': 'bench.axis.on-dinh',
  'Trí nhớ': 'bench.axis.tri-nho',
}

/** "70%" cho trục; "69,8%" cho điểm tổng. */
function fmtPctSmart(value: number): string {
  return Number.isInteger(value) ? formatPct(value, 0) : formatPct(value, 1)
}

function levelName(t: ReturnType<typeof useT>, level: number | null): string {
  if (level == null) return '—'
  return t(`bench.level.${level}.name` as DictKey)
}

export default function Bench() {
  const t = useT()
  const { language } = useLanguage()
  const s = STR[language === 'en' ? 'en' : 'vi']
  const page = useLoad(loadBenchPage, [], 30000)
  const workers = useLoad(listWorkers, [])

  const [runningSet, setRunningSet] = useState<string | null>(null)
  const [addName, setAddName] = useState('')
  const [addMethod, setAddMethod] = useState<'file' | 'url'>('file')
  const [addFile, setAddFile] = useState<File | null>(null)
  const [inferred, setInferred] = useState<InferredSuite | null>(null)
  const [addUrl, setAddUrl] = useState('')
  const [addBusy, setAddBusy] = useState(false)
  const [dragActive, setDragActive] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const sets: BenchSet[] = page.data?.sets ?? []
  const mode = page.data?.mode ?? 'new'
  const entries: BenchHistoryEntry[] = page.data?.entries ?? []
  const latestKite = entries.find((e) => e.result.kind === 'kite')
  const latest = entries[0] ?? null
  const latestAxes = latestKite?.result.kind === 'kite' ? latestKite.result.axes : null
  // Điểm tổng + cấp độ lấy thẳng từ tem criteria của BE (cùng giá trị dòng
  // lịch sử của lần chạy đó hiện) — không tính lại từ 8 trục ở FE: tính lại
  // bằng float đã lệch 0,1 và lật cấp độ ở biên (vd trung bình đúng 19,95
  // thành 19,9 L1 thay vì 20,0 L2).
  const latestOverall = latestKite?.result.kind === 'kite' ? latestKite.result.overall : null
  const latestLevel = latestKite?.result.kind === 'kite' ? latestKite.result.level : null
  const kaggleWorker = workers.data ? firstIdleKaggleWorker(workers.data.workers) : null

  function kindLabel(set: BenchSet): string {
    if (set.kind === 'kite') return s.kindKite
    if (set.kind === 'external') return s.kindExternal
    const origin = set.origin?.type === 'link' ? ` · ${s.originLink}` : set.origin?.type === 'file' ? ` · ${s.originFile}` : ''
    return `${s.kindCustom}${origin}`
  }

  function countLabel(set: BenchSet): string {
    if (set.dataset_total != null) return `${s.importedOf} ${set.task_count}/${set.dataset_total} ${s.tasksCount}`
    return `${set.task_count} ${s.tasksCount}`
  }

  async function onPickFile(file: File | undefined | null) {
    if (!file) return
    setAddFile(file)
    setInferred(await inferSuiteFromFile(file))
    if (!addName.trim()) setAddName(file.name.replace(/\.(zip|json|md)$/i, ''))
  }

  async function onRunSet(set: BenchSet) {
    if (!kaggleWorker) {
      notifyError(new Error(s.noKaggle))
      return
    }
    setRunningSet(set.id)
    try {
      const res = await attempt(() => runBenchSet(set, kaggleWorker, mode), s.runStarted)
      if (res) window.setTimeout(() => page.reload(), 5000)
    } finally {
      setRunningSet(null)
    }
  }

  function resetAddForm() {
    setAddName('')
    setAddFile(null)
    setInferred(null)
    setAddUrl('')
  }

  async function onAddFile() {
    if (!addFile) {
      notifyError(new Error(s.pickFileFirst))
      return
    }
    setAddBusy(true)
    try {
      const added = await createBenchSet({ name: addName.trim(), file: addFile })
      notifyOk(
        language === 'en'
          ? `Added ${added.name} (${added.task_count} tasks).${added.status !== 'ready' && added.note ? ` ${added.note}` : ''}`
          : `Đã thêm ${added.name} (${added.task_count} task).${added.status !== 'ready' && added.note ? ` ${added.note}` : ''}`,
      )
      resetAddForm()
      page.reload()
    } catch (error) {
      notifyError(error)
    } finally {
      setAddBusy(false)
    }
  }

  async function onAddUrl() {
    const url = addUrl.trim()
    if (!url) {
      notifyError(new Error(s.pasteUrlFirst))
      return
    }
    try {
      // eslint-disable-next-line no-new
      new URL(url)
    } catch {
      notifyError(new Error(s.badUrl))
      return
    }
    setAddBusy(true)
    try {
      const added = await createBenchSet({ name: addName.trim(), link: url })
      notifyOk(
        language === 'en'
          ? `Download finished: ${added.name} (${added.task_count} tasks).${added.status !== 'ready' && added.note ? ` ${added.note}` : ''}`
          : `Đã tải xong: ${added.name} (${added.task_count} task).${added.status !== 'ready' && added.note ? ` ${added.note}` : ''}`,
      )
      resetAddForm()
      page.reload()
    } catch (error) {
      notifyError(error)
    } finally {
      setAddBusy(false)
    }
  }

  function resultText(entry: BenchHistoryEntry): string {
    const r = entry.result
    if (r.kind === 'kite') return `${formatPct(r.overall, 1)} · ${levelName(t, r.level)}`
    if (r.kind === 'external') return `${r.pct == null ? '—' : fmtPctSmart(r.pct)} · ${r.passed}/${r.total} ${s.tasksCount}`
    if (r.kind === 'legacy') return `${r.pct == null ? '—' : fmtPctSmart(r.pct)} · ${r.passed}/${r.total} ${s.tasksCount} (${s.historyLegacyNote})`
    return '—'
  }

  return (
    <Page title={t('bench.title')}>
      <div className="bench-page">
        {/* Viền trên khung đầu tiên cách tiêu đề "Bench" 18px:
            Page xếp các con bằng Stack gap md (16px) + mt 2px ở đây. */}
        <SimpleGrid cols={{ base: 1, lg: 2 }} mt={2}>
          <Card withBorder className="bench-card">
            <Text fw={600} mb={4}>
              {s.axesTitle}
            </Text>
            <Text size="xs" c="dimmed" mb="md">
              {s.axesNote}
            </Text>
            {latestOverall != null ? (
              <Group gap="md" align="baseline" mb="md">
                <Text size="32px" fw={700} className="bench-mono">
                  {formatPct(latestOverall, 1)}
                </Text>
                <Badge color="indigo" size="lg" variant="light">
                  {levelName(t, latestLevel)}
                </Badge>
                <Text size="sm" c="dimmed">
                  {s.overall} · {s.level}
                </Text>
              </Group>
            ) : (
              <Text size="sm" c="dimmed" mb="md">
                {t('bench.radar.empty')}
              </Text>
            )}
            <div style={{ display: 'flex', justifyContent: 'center' }}>
              <RadarChart
                axes={AXES.map((name) => t(AXIS_LABEL_BY_NAME[name]))}
                series={
                  latestAxes
                    ? [
                        {
                          label: `${latestKite?.setName ?? ''} · ${latestKite?.model ?? ''}`,
                          values: AXES.map((name) => latestAxes[name] ?? null),
                        },
                      ]
                    : []
                }
              />
            </div>
            {/* Bảng thanh điểm 8 trục, ngay dưới radar, trong cùng khung. */}
            <Stack gap="xs" mt="md">
              {AXES.map((name) => {
                const score = latestAxes?.[name] ?? null
                return (
                  <Group key={name} gap="sm" wrap="nowrap">
                    <Text size="sm" w={92} style={{ flexShrink: 0 }}>
                      {t(AXIS_LABEL_BY_NAME[name])}
                    </Text>
                    <div className="bench-axis-track">
                      <div className="bench-axis-fill" style={{ width: `${score == null ? 0 : Math.max(0, Math.min(100, score))}%` }} />
                    </div>
                    <Text size="sm" w={52} ta="right" className="bench-mono" style={{ flexShrink: 0 }}>
                      {score == null ? '—' : fmtPctSmart(score)}
                    </Text>
                  </Group>
                )
              })}
            </Stack>
          </Card>

          <Card withBorder className="bench-card">
            <Text fw={600} mb="xs">
              {s.latestRun}
            </Text>
            {!latest ? (
              <Empty>{s.noRuns}</Empty>
            ) : (
              <Stack gap="xs">
                <Group gap="xs" wrap="nowrap" align="flex-start">
                  <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
                    {s.suite}
                  </Text>
                  <Text size="sm">{latest.setName}</Text>
                </Group>
                <Group gap="xs" wrap="nowrap" align="flex-start">
                  <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
                    {s.date}
                  </Text>
                  <Text size="sm">{fmtTime(latest.started)}</Text>
                </Group>
                <Group gap="xs" wrap="nowrap" align="flex-start">
                  <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
                    {s.workerK}
                  </Text>
                  <Text size="sm" className="bench-mono">
                    {latest.worker ?? '—'}
                  </Text>
                </Group>
                <Group gap="xs" wrap="nowrap" align="flex-start">
                  <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
                    {s.model}
                  </Text>
                  <Text size="sm" className="bench-mono">
                    {latest.model}
                  </Text>
                </Group>
                <Group gap="xs" wrap="nowrap" align="flex-start">
                  <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>
                    {s.result}
                  </Text>
                  <Text size="sm" fw={600}>
                    {resultText(latest)}
                  </Text>
                </Group>
                {latest.note ? (
                  <Text size="xs" c="dimmed">
                    {latest.note}
                  </Text>
                ) : null}
              </Stack>
            )}
          </Card>
        </SimpleGrid>

        <SimpleGrid cols={{ base: 1, lg: 2 }} mt="md">
          <Stack gap="md">
            <Card withBorder className="bench-card">
              <Group justify="space-between" mb="xs">
                <Text fw={600}>{s.listTitle}</Text>
                <Button size="xs" variant="subtle" onClick={page.reload}>
                  {t('bench.tasks.refresh')}
                </Button>
              </Group>
              <Text size="xs" c="dimmed" mb="sm">
                {kaggleWorker ? `${s.kaggleIdle}: ${kaggleWorker.id}` : s.noKaggle}
              </Text>
              {!page.data ? (
                <Loading error={page.error} />
              ) : (
                <Stack gap="sm">
                  {sets.map((set) => {
                    const running = runningSet === set.id
                    const blocked = set.task_count === 0 || set.status === 'pending_checkout'
                    return (
                      <Stack key={set.id} gap={0}>
                        <Group gap="sm" wrap="nowrap" align="center">
                          <Stack gap={0} style={{ flex: 1, minWidth: 0 }}>
                            <Text size="sm" fw={600} truncate>
                              {set.id === SET_KITE && mode === 'legacy' ? SET_NAME_VI[SET_KITE] : set.name}
                            </Text>
                            <Text size="xs" c="dimmed">
                              {kindLabel(set)} · {countLabel(set)}
                            </Text>
                          </Stack>
                          <Button
                            size="xs"
                            loading={running}
                            disabled={!kaggleWorker || blocked}
                            title={set.status === 'pending_checkout' ? set.note : set.task_count === 0 ? s.noTasksRun : undefined}
                            onClick={() => onRunSet(set)}
                          >
                            {running ? s.running : s.runBtn}
                          </Button>
                        </Group>
                        {set.note ? (
                          <Text size="xs" c="dimmed" mt={2}>
                            {set.note}
                          </Text>
                        ) : null}
                      </Stack>
                    )
                  })}
                </Stack>
              )}
            </Card>

            <Card withBorder className="bench-card">
              <Text fw={600} mb="xs">
                {s.addTitle}
              </Text>
              <Stack gap="sm">
                <TextInput
                  label={s.addName}
                  value={addName}
                  onChange={(e) => setAddName(e.currentTarget.value)}
                  placeholder={SET_NAME_VI[SET_KITE]}
                />
                <Radio.Group label={s.addMethod} value={addMethod} onChange={(v) => setAddMethod(v as 'file' | 'url')}>
                  <Stack gap="xs" mt={4}>
                    <Radio value="file" label={s.addFile} />
                    <Radio value="url" label={s.addUrl} />
                  </Stack>
                </Radio.Group>
                {addMethod === 'file' ? (
                  <>
                    <div
                      className="bench-dropzone"
                      data-active={dragActive}
                      role="button"
                      tabIndex={0}
                      onClick={() => fileInputRef.current?.click()}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') fileInputRef.current?.click()
                      }}
                      onDragOver={(e) => {
                        e.preventDefault()
                        setDragActive(true)
                      }}
                      onDragLeave={() => setDragActive(false)}
                      onDrop={(e) => {
                        e.preventDefault()
                        setDragActive(false)
                        onPickFile(e.dataTransfer.files?.[0])
                      }}
                    >
                      <Text size="sm">{addFile ? addFile.name : s.dropHint}</Text>
                    </div>
                    <input
                      ref={fileInputRef}
                      type="file"
                      accept=".zip,.json,.md"
                      style={{ display: 'none' }}
                      onChange={(e) => {
                        onPickFile(e.target.files?.[0])
                        e.target.value = ''
                      }}
                    />
                    {inferred ? (
                      <Text size="sm" c="dimmed">
                        {s.autoDetect}: {inferred.kind === 'unknown' ? s.autoUnknownKind : (SET_NAME_VI[inferred.kind] ?? inferred.kind)} ·{' '}
                        {inferred.taskCount == null ? s.autoUnknownCount : `${inferred.taskCount} ${s.tasksCount}`} · {inferred.note}
                      </Text>
                    ) : null}
                    <Group>
                      <Button loading={addBusy} disabled={!addFile} onClick={onAddFile}>
                        {s.uploadBtn}
                      </Button>
                    </Group>
                  </>
                ) : (
                  <>
                    <TextInput
                      label={s.addUrl}
                      placeholder="https://github.com/… / https://huggingface.co/…"
                      value={addUrl}
                      onChange={(e) => setAddUrl(e.currentTarget.value)}
                      required
                    />
                    {addBusy ? <Progress size="sm" striped animated value={100} /> : null}
                    {addBusy ? (
                      <Text size="sm" c="dimmed">
                        {s.downloading}
                      </Text>
                    ) : null}
                    <Group>
                      <Button loading={addBusy} disabled={!addUrl.trim()} onClick={onAddUrl}>
                        {s.fetchBtn}
                      </Button>
                    </Group>
                  </>
                )}
              </Stack>
            </Card>
          </Stack>

          <Card withBorder className="bench-card">
            <Group justify="space-between" mb="xs">
              <Text fw={600}>{s.historyTitle}</Text>
              <Button size="xs" variant="subtle" onClick={page.reload}>
                {t('bench.history.refresh')}
              </Button>
            </Group>
            {!page.data ? (
              <Loading error={page.error} />
            ) : entries.length ? (
              <Stack gap="sm">
                {entries.map((entry) => (
                  <Stack key={entry.key} gap={2}>
                    <Group justify="space-between" gap="sm" wrap="nowrap">
                      <Text size="sm" fw={600}>
                        {entry.setName}
                      </Text>
                      <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
                        {fmtTime(entry.started)}
                      </Text>
                    </Group>
                    <Text size="xs" c="dimmed">
                      {s.workerK}: {entry.worker ?? '—'} · {entry.model}
                    </Text>
                    <Text size="sm">{resultText(entry)}</Text>
                    {entry.note ? (
                      <Text size="xs" c="dimmed">
                        {entry.note}
                      </Text>
                    ) : null}
                  </Stack>
                ))}
                <Text size="xs" c="dimmed" mt="xs">
                  {s.historyExternalNote}
                </Text>
              </Stack>
            ) : (
              <Empty>{t('bench.history.empty')}</Empty>
            )}
          </Card>
        </SimpleGrid>
      </div>
    </Page>
  )
}
