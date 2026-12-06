import { Button, Card, Group, Modal, NumberInput, Progress, SegmentedControl, Select, SimpleGrid, Stack, Text, TextInput } from '@mantine/core'
import { IconRefresh } from '@tabler/icons-react'
import { useEffect, useRef, useState } from 'react'
import RadarChart from '../components/RadarChart'
import { ConfirmButton, Empty, Loading, Page } from '../components/common'
import { useLanguage, useT, type DictKey, type Language } from '../i18n'
import { benchAddDraftKey } from '../formDraft'
import { useFormDraft } from '../useFormDraft'
import { en as EN_DICT } from '../i18n/en'
import { vi as VI_DICT } from '../i18n/vi'
import { attempt, notifyError, notifyOk, toDate, useLoad } from '../util'
import {
  AXES,
  SET_KITE,
  SET_NAME_VI,
  SET_SWE_BENCH,
  SET_TERMINAL_BENCH,
  checkoutBenchSet,
  createBenchSet,
  deleteBenchSet,
  firstIdleKaggleWorker,
  formatPct,
  inferSuiteFromFile,
  listWorkers,
  loadBenchPage,
  loadBenchRuns,
  loadBenchSetTasks,
  loadBenchSets,
  runBenchSet,
  type AddedSet,
  type BenchHistoryEntry,
  type BenchSet,
  type BenchSetTask,
  type HistoryResult,
  type InferredSuite,
} from './Bench.api'
import './Bench.css'

// Chuỗi mới của trang (không sửa file i18n dùng chung): tiếng Việt là chuẩn
// demo đã duyệt, tiếng Anh đi kèm cho chế độ EN.
const STR: Record<Language, Record<string, string>> = {
  vi: {
    axesTitle: 'Năng lực theo 8 trục',
    scoreTitle: 'Điểm tổng & cấp độ',
    addBtn: '+ Thêm bench mới',
    listTitle: 'Danh sách bench',
    reload: 'Tải lại',
    reloading: 'Đang tải lại…',
    reloadSetsLabel: 'Tải lại danh sách bench',
    reloadRunsLabel: 'Tải lại lịch sử chạy bench',
    tasksCount: 'task',
    kindKite: 'Nội bộ Kite',
    kindExternal: 'Bộ đề bên ngoài',
    kindCustom: 'Bộ tự thêm',
    kindNoteKite: 'Đo đủ 8 tiêu chí (%)',
    kindNoteExternal: 'Chỉ ghi % task đúng',
    originFile: 'tải file lên',
    originLink: 'link ngoài',
    setNameKite: 'Bench nội bộ Kite',
    datasetWord: 'bộ gốc',
    fileWord: 'trong file nhập',
    runnableTasks: 'task chạy được',
    scenariosWord: 'kịch bản nội bộ',
    v1Word: 'bài v1',
    sourceLabel: 'Nguồn',
    sourceKite: 'Bộ task nội bộ của Kite trên sandbox',
    sourceSwe: 'swebench.com · dataset trên Hugging Face',
    runBtn: 'Chạy bench',
    running: 'Đang chạy…',
    runningPre: 'Đang chạy',
    runningFor: 'cho',
    runningOn: 'trên GPU Kaggle —',
    runningTasks: 'task trên sandbox…',
    kaggleIdle: 'Đo trên worker Kaggle đang rảnh',
    noKaggle: 'Chưa có worker Kaggle rảnh.',
    reasonNoWorker: 'Cần worker Kaggle đang rảnh — tạo hoặc khởi động worker Kaggle rồi chạy.',
    reasonNoTasks: 'Chưa nạp task nào chạy được — nạp task bằng “+ Thêm bench mới”.',
    reasonPending: 'Đang chờ checkout repo — hoàn tất checkout ở dưới rồi mới chạy được.',
    reasonOtherRunning: 'Đang có bench khác đang chạy — chờ lần đo đó xong.',
    reasonThisRunning: 'Bộ này đang chạy — chờ lần đo xong.',
    reasonInvalidTasks: 'Có {n} bài chưa hợp lệ trên đĩa — mở “Danh sách task” xem lý do, sửa task.yaml rồi chạy.',
    reasonBrokenDirs: 'Có {n} thư mục bài hỏng trên đĩa (thiếu task.yaml) — khôi phục hoặc xóa thư mục hỏng rồi chạy.',
    historyTitle: 'Lịch sử chạy bench',
    historyExternalNote: 'Dòng bộ ngoài chỉ hiện % đạt của bộ đó — không quy ra 8 trục, không có cấp độ Dreyfus.',
    historyLegacyNote: 'chưa có điểm 8 trục',
    resultLabel: 'Kết quả',
    tasksDone: 'task đúng',
    achieved: 'đạt',
    benchmarkLabel: 'Điểm chuẩn Kite',
    totalLabel: 'Tổng',
    insufficient: 'Chưa đủ dữ liệu',
    overallAxes: 'trên {n}/8 trục',
    overallAxesNote: 'Trung bình trên {n}/8 trục có dữ liệu',
    radarGapNote: 'Trục chưa đủ dữ liệu không có điểm trên radar',
    tasksBtn: 'Danh sách task',
    tasksEmpty: 'Bộ này chưa nạp task nào.',
    taskInvalid: 'chưa hợp lệ — không chạy được',
    tasksEmptyKite: 'Chưa có bài v1 nào trên đĩa — kịch bản nội bộ của bộ Kite không nằm trong danh sách này.',
    migratedFrom: 'di trú từ',
    noAxis: 'Chưa khai trục',
    addTitle: 'Thêm bench mới',
    addIntroPre: 'Thêm một bộ bench để đo worker Kaggle',
    addIntroPost:
      'bằng cách tải file từ máy hoặc dán link bên ngoài để Kite tự tải về. Thêm xong bench xuất hiện trong Danh sách bench, bấm “Chạy bench” kế bên để chạy.',
    addName: 'Tên bench',
    addNamePlaceholder: 'vd: Bench sửa lỗi giỏ hàng — tự điền từ file/link nếu để trống',
    addMethod: 'Cách thêm bộ đề',
    addFile: 'Tải file từ máy',
    addUrl: 'Dán link bên ngoài',
    dropLead: 'Kéo thả file bộ đề vào đây, hoặc ',
    dropPick: 'chọn file từ máy',
    dropSub: 'Chấp nhận .zip, .json, .md — file bộ đề được tải lên Kite',
    autoDetect: 'Tự nhận',
    inferNoteSwe: 'file JSON chứa instance SWE-bench',
    inferNoteJsonList: 'file JSON chứa danh sách task',
    inferNoteJsonUncountable: 'file JSON không đếm được số task — BE đếm sau khi tải lên',
    inferNoteJsonUnreadable: 'file JSON đọc không được — BE kiểm tra khi tải lên',
    inferNoteZip: 'file .zip — loại và số task do BE nhận diện sau khi tải lên',
    inferNoteMd: 'file .md — mỗi bài là một mục ##, BE đếm sau khi tải lên',
    inferNoteUnknownFormat: 'định dạng chưa nhận diện được — BE kiểm tra khi tải lên',
    autoNote: 'Loại bộ bench và số task tự nhận từ file tải lên / link dán vào — không cần nhập tay.',
    downloading: 'Đang tải…',
    runStarted: 'Đã bắt đầu chạy bench ở nền.',
    pickFileFirst: 'Chọn file bộ đề trước đã.',
    pasteUrlFirst: 'Dán link bộ đề trước đã.',
    badUrl: 'Link chưa đúng dạng URL.',
    addedLoadedTasks: '{n} task chạy được',
    addedLoadedTasksOne: '{n} task chạy được',
    addedFileTasks: 'trong file {n} task',
    addedFileTasksOne: 'trong file {n} task',
    addSubmit: 'Thêm vào danh sách bench',
    adding: 'Đang thêm…',
    addCancel: 'Hủy',
    axisLabel: 'Trục chính của các bài nhập vào',
    axisAuto: 'Theo bảng map/mặc định',
    parLabel: 'Par (giây)',
    parError: 'Trục Tốc độ cần par là số giây dương.',
    budgetLabel: 'Ngân sách',
    budgetGpu: 'Phút GPU',
    budgetUsd: 'USD',
    budgetError: 'Trục Chi phí cần một ngân sách dương (phút GPU hoặc USD).',
    expectedFilesLabel: 'File kỳ vọng (expected_files)',
    expectedFilesPlaceholder: 'vd: out/report.txt, out/chart.png',
    expectedFilesHint:
      'Tùy chọn ghi đè: để trống = suy từ gold patch của từng instance SWE-bench. Điền vào thì danh sách này áp cho mọi bài trong lô. Bài Terminal-Bench không có gold patch: để trống sẽ bị bỏ qua kèm lý do.',
    lessonRefLabel: 'Bài học tham chiếu (lesson_ref)',
    lessonRefPlaceholder: 'vd: lessons/hello-world',
    lessonRefHint: 'Một bài học áp cho mọi bài Trí nhớ trong lô này.',
    lessonRefError: 'Trục Trí nhớ cần bài học tham chiếu.',
    reportWarnings: 'Cảnh báo khi nhập',
    reportSkipped: 'Bài bị bỏ qua',
    reportAxes: 'Trục đã gán',
    axisSourceDefault: 'trục mặc định',
    axisSourceCategory: 'theo bảng map category',
    axisSourceTag: 'theo bảng map tag',
    axisSourceDowngraded: 'hạ cấp vì thiếu par',
    axisSourceOverride: 'trục đã chọn',
    axisSourceTaskYaml: 'khai trong task.yaml',
    closeBtn: 'Đóng',
    externalLabel: 'Kết quả ngoài',
    checkoutBtn: 'Checkout',
    checkingOut: 'Đang checkout…',
    checkoutPathLabel: 'Đường dẫn checkout của repo',
    checkoutPathPlaceholder: 'vd: /home/han/repos/django',
    checkoutDeclared: 'Khai báo trục đã lưu',
    checkoutPending: '{n} instance đang chờ checkout',
    checkoutPendingOne: '{n} instance đang chờ checkout',
    pendingNote:
      'Đã nhận {n} instance SWE-bench nhưng chưa nhập được: cần đường dẫn checkout của repo ở base_commit để giải test_patch thành file test. Hoàn tất bằng checkout để áp khai báo trục đã lưu, không cần khai lại.',
    checkoutNeedPath: 'Nhập đường dẫn checkout trước đã.',
    deleteBtn: 'Xóa',
    deleting: 'Đang xóa…',
    deleteTitle: 'Xóa bộ bench?',
    deleteBody: 'Xóa bộ "{name}" ({n} task)? Lịch sử chạy của bộ sẽ mất.',
    deleteBodyOne: 'Xóa bộ "{name}" ({n} task)? Lịch sử chạy của bộ sẽ mất.',
    deletePending: '{n} instance đang chờ checkout cũng sẽ mất.',
    deletePendingOne: '{n} instance đang chờ checkout cũng sẽ mất.',
    deletedOk: 'Đã xóa {name}.',
  },
  en: {
    axesTitle: 'Capability across 8 axes',
    scoreTitle: 'Overall score & level',
    addBtn: '+ Add a new bench',
    listTitle: 'Bench suites',
    reload: 'Reload',
    reloading: 'Reloading…',
    reloadSetsLabel: 'Reload bench list',
    reloadRunsLabel: 'Reload bench run history',
    tasksCount: 'tasks',
    kindKite: 'Kite internal',
    kindExternal: 'External suite',
    kindCustom: 'Custom suite',
    kindNoteKite: 'Measures all 8 criteria (%)',
    kindNoteExternal: 'Only records % of tasks passed',
    originFile: 'file upload',
    originLink: 'external link',
    setNameKite: 'Kite internal bench',
    datasetWord: 'original suite:',
    fileWord: 'in the imported file:',
    runnableTasks: 'runnable tasks',
    scenariosWord: 'internal scenarios',
    v1Word: 'v1 tasks',
    sourceLabel: 'Source',
    sourceKite: 'Kite internal task suite on the sandbox',
    sourceSwe: 'swebench.com · dataset on Hugging Face',
    runBtn: 'Run bench',
    running: 'Running…',
    runningPre: 'Running',
    runningFor: 'for',
    runningOn: 'on GPU Kaggle —',
    runningTasks: 'tasks in the sandbox…',
    kaggleIdle: 'Runs on the idle Kaggle worker',
    noKaggle: 'No idle Kaggle worker.',
    reasonNoWorker: 'Needs an idle Kaggle worker — create or start a Kaggle worker, then run.',
    reasonNoTasks: 'No runnable tasks loaded yet — load tasks with “+ Add a new bench”.',
    reasonPending: 'Waiting for a repo checkout — finish the checkout below, then run.',
    reasonOtherRunning: 'Another bench is running — wait for that run to finish.',
    reasonThisRunning: 'This suite is running — wait for the run to finish.',
    reasonInvalidTasks: '{n} task(s) on disk are invalid — open “Task list” for the reason, fix task.yaml, then run.',
    reasonBrokenDirs: '{n} broken task folder(s) on disk (missing task.yaml) — restore or delete them, then run.',
    historyTitle: 'Bench run history',
    historyExternalNote: 'External-suite rows only show that suite’s pass rate — never converted to 8 axes, no Dreyfus level.',
    historyLegacyNote: 'no 8-axis scores yet',
    resultLabel: 'Result',
    tasksDone: 'tasks passed',
    achieved: 'reached',
    benchmarkLabel: 'Kite benchmark',
    totalLabel: 'Total',
    insufficient: 'Not enough data',
    overallAxes: 'over {n}/8 axes',
    overallAxesNote: 'Average over {n}/8 axes with data',
    radarGapNote: 'Axes without enough data have no point on the radar',
    tasksBtn: 'Task list',
    tasksEmpty: 'No tasks loaded for this suite yet.',
    taskInvalid: 'invalid — cannot run',
    tasksEmptyKite: 'No v1 tasks on disk — the Kite suite’s internal scenarios are not part of this list.',
    migratedFrom: 'migrated from',
    noAxis: 'No axis declared',
    addTitle: 'Add a new bench',
    addIntroPre: 'Add a bench suite to measure the Kaggle worker',
    addIntroPost:
      'by uploading a file from your machine or pasting an external link for Kite to download. Once added, the bench shows up in the bench list — press “Run bench” next to it to run it.',
    addName: 'Bench name',
    addNamePlaceholder: 'e.g. Cart-fix bench — auto-filled from the file/link if left empty',
    addMethod: 'How to add the suite',
    addFile: 'Upload a file',
    addUrl: 'Paste an external link',
    dropLead: 'Drop the suite file here, or ',
    dropPick: 'choose a file',
    dropSub: 'Accepts .zip, .json, .md — the suite file is uploaded to Kite',
    autoDetect: 'Detected',
    inferNoteSwe: 'JSON file with SWE-bench instances',
    inferNoteJsonList: 'JSON file with a task list',
    inferNoteJsonUncountable: 'task count not readable from this JSON — the back end counts after upload',
    inferNoteJsonUnreadable: 'JSON file could not be read — the back end checks it on upload',
    inferNoteZip: '.zip file — the back end identifies the kind and counts tasks after upload',
    inferNoteMd: '.md file — each task is a ## section; the back end counts after upload',
    inferNoteUnknownFormat: 'format not recognized yet — the back end checks it on upload',
    autoNote: 'The suite kind and task count are detected from the uploaded file / pasted link — no manual entry needed.',
    downloading: 'Downloading…',
    runStarted: 'Bench started in the background.',
    pickFileFirst: 'Choose a suite file first.',
    pasteUrlFirst: 'Paste a suite link first.',
    badUrl: 'That does not look like a URL.',
    addedLoadedTasks: '{n} runnable tasks',
    addedLoadedTasksOne: '{n} runnable task',
    addedFileTasks: 'of {n} tasks in the file',
    addedFileTasksOne: 'of {n} task in the file',
    addSubmit: 'Add to the bench list',
    adding: 'Adding…',
    addCancel: 'Cancel',
    axisLabel: 'Primary axis for the imported tasks',
    axisAuto: 'From the mapping table / default',
    parLabel: 'Par (seconds)',
    parError: 'The Speed axis needs a positive par in seconds.',
    budgetLabel: 'Budget',
    budgetGpu: 'GPU minutes',
    budgetUsd: 'USD',
    budgetError: 'The Cost axis needs one positive budget (GPU minutes or USD).',
    expectedFilesLabel: 'Expected files (expected_files)',
    expectedFilesPlaceholder: 'e.g. out/report.txt, out/chart.png',
    expectedFilesHint:
      'Optional override: leave empty to derive from each SWE-bench instance’s gold patch. Filled in, this list applies to every task in the batch. Terminal-Bench tasks have no gold patch: left empty they are skipped with a reason.',
    lessonRefLabel: 'Lesson reference (lesson_ref)',
    lessonRefPlaceholder: 'e.g. lessons/hello-world',
    lessonRefHint: 'One lesson applies to every Memory task in this batch.',
    lessonRefError: 'The Memory axis needs a lesson reference.',
    reportWarnings: 'Import warnings',
    reportSkipped: 'Skipped tasks',
    reportAxes: 'Assigned axes',
    axisSourceDefault: 'default axis',
    axisSourceCategory: 'category mapping',
    axisSourceTag: 'tag mapping',
    axisSourceDowngraded: 'downgraded, no par',
    axisSourceOverride: 'chosen axis',
    axisSourceTaskYaml: 'declared in task.yaml',
    closeBtn: 'Close',
    externalLabel: 'External result',
    checkoutBtn: 'Checkout',
    checkingOut: 'Checking out…',
    checkoutPathLabel: 'Repo checkout path',
    checkoutPathPlaceholder: 'e.g. /home/han/repos/django',
    checkoutDeclared: 'Stored axis declaration',
    checkoutPending: '{n} instances waiting for a checkout',
    checkoutPendingOne: '{n} instance waiting for a checkout',
    pendingNote:
      'Received {n} SWE-bench instances but they are not imported yet: the repo checkout path at base_commit is needed to resolve test_patch into test files. Complete the checkout to apply the stored axis declaration — no need to declare it again.',
    checkoutNeedPath: 'Enter the checkout path first.',
    deleteBtn: 'Delete',
    deleting: 'Deleting…',
    deleteTitle: 'Delete this bench suite?',
    deleteBody: 'Delete suite "{name}" ({n} tasks)? Its run history will be lost.',
    deleteBodyOne: 'Delete suite "{name}" ({n} task)? Its run history will be lost.',
    deletePending: '{n} instances waiting for a checkout will also be lost.',
    deletePendingOne: '{n} instance waiting for a checkout will also be lost.',
    deletedOk: 'Deleted {name}.',
  },
}

// Tên bậc Dreyfus dự phòng từ khóa i18n bench.level.* (khóa do BE đặt,
// chuỗi trùng bảng BE) — chỉ dùng khi GET /api/bench/levels không tải
// được; bảng BE tải được thì tên bậc lấy từ bảng đó.
const LEVEL_NAMES_FALLBACK: { level: number; vi: string; en: string }[] = [1, 2, 3, 4, 5].map((n) => ({
  level: n,
  vi: (VI_DICT as Record<string, string>)[`bench.level.${n}.name`] ?? '',
  en: (EN_DICT as Record<string, string>)[`bench.level.${n}.name`] ?? '',
}))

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

/** Nguồn của bộ ngoài có sẵn theo demo §8 — dùng khi BE không trả origin
 * thật. Nguồn là câu chữ nên lấy từ chuỗi theo ngôn ngữ trang
 * (sourceKite/sourceSwe); chỉ địa chỉ kho mã của Terminal-Bench là
 * không đổi theo ngôn ngữ. */
const SET_SOURCE: Record<string, string> = {
  [SET_TERMINAL_BENCH]: 'github.com/laude-institute/terminal-bench',
}

/** Tên hiển thị của bộ: tên chuẩn demo cho 3 bộ có sẵn (theo ngôn ngữ), tên BE cho bộ tự thêm. */
function displaySetName(id: string, name: string, s: Record<string, string>): string {
  if (id === SET_KITE) return s.setNameKite
  return SET_NAME_VI[id] ?? name
}

/** Ngày lịch sử theo demo: "25/11/2026" (không giờ, không "10:00 25-11");
 * thứ tự ngày/tháng theo ngôn ngữ trang. */
function fmtHistoryDate(value: unknown, language: string): string {
  const d = toDate(value)
  if (!d) return '—'
  return d.toLocaleDateString(language === 'en' ? 'en-US' : 'vi-VN', {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
  })
}

export default function Bench() {
  const t = useT()
  const { language } = useLanguage()
  const s = STR[language === 'en' ? 'en' : 'vi']
  const page = useLoad(loadBenchPage, [], 30000)
  const workers = useLoad(listWorkers, [])

  const [runningSet, setRunningSet] = useState<string | null>(null)
  // Lần đo đang chạy (D12): BE không có endpoint tiến độ theo task
  // (chỉ có 409 khi đã có lần đo giữ lock) nên thanh tiến độ là ước lượng
  // như demo (tăng dần rồi dừng ở 96%) cho tới khi lịch sử có thêm entry.
  const [runningInfo, setRunningInfo] = useState<{
    setId: string
    setName: string
    taskCount: number
    entriesAtStart: number
  } | null>(null)
  const [runPct, setRunPct] = useState(2)
  const [urlError, setUrlError] = useState('')
  // Trạng thái đang tải của từng nút "Tải lại" (C5/E3): mỗi nút chỉ tải
  // lại dữ liệu của thẻ mình, hiện spinner trên chính nút đó, không tải
  // lại toàn trang và không chạm tới thẻ còn lại.
  const [refreshingSets, setRefreshingSets] = useState(false)
  const [refreshingRuns, setRefreshingRuns] = useState(false)
  const [addOpen, setAddOpen] = useState(false)
  // Bản nháp form thêm bộ (fix-draft-language): đóng modal/rời trang đổi
  // ngôn ngữ rồi mở lại là còn nguyên, kể cả File đã chọn (kho giữ trong
  // bộ nhớ nên giữ được File); thêm thành công mới xóa nháp.
  const { initial: draftInitial, save: saveDraft, clear: clearDraft } = useFormDraft(benchAddDraftKey(), {
    addName: '',
    addMethod: 'file' as 'file' | 'url',
    addFile: null as File | null,
    inferred: null as InferredSuite | null,
    addUrl: '',
    addAxis: '',
    addPar: '' as number | string,
    addBudgetGpu: '' as number | string,
    addBudgetUsd: '' as number | string,
    addExpectedFiles: '',
    addLessonRef: '',
  })
  const [addName, setAddName] = useState(draftInitial.addName)
  const [addMethod, setAddMethod] = useState<'file' | 'url'>(draftInitial.addMethod)
  const [addFile, setAddFile] = useState<File | null>(draftInitial.addFile)
  const [inferred, setInferred] = useState<InferredSuite | null>(draftInitial.inferred)
  const [addUrl, setAddUrl] = useState(draftInitial.addUrl)
  const [addBusy, setAddBusy] = useState(false)
  const [dragActive, setDragActive] = useState(false)
  // Khai báo trục chính lúc nhập (chuẩn v2): '' = theo bảng map/mặc
  // định của importer; chọn trục thì trường bắt buộc của trục đó hiện.
  const [addAxis, setAddAxis] = useState(draftInitial.addAxis)
  const [addPar, setAddPar] = useState<number | string>(draftInitial.addPar)
  const [addBudgetGpu, setAddBudgetGpu] = useState<number | string>(draftInitial.addBudgetGpu)
  const [addBudgetUsd, setAddBudgetUsd] = useState<number | string>(draftInitial.addBudgetUsd)
  const [addExpectedFiles, setAddExpectedFiles] = useState(draftInitial.addExpectedFiles)
  const [addLessonRef, setAddLessonRef] = useState(draftInitial.addLessonRef)
  useEffect(() => {
    saveDraft({ addName, addMethod, addFile, inferred, addUrl, addAxis, addPar, addBudgetGpu, addBudgetUsd, addExpectedFiles, addLessonRef })
  }, [addName, addMethod, addFile, inferred, addUrl, addAxis, addPar, addBudgetGpu, addBudgetUsd, addExpectedFiles, addLessonRef, saveDraft])
  // Báo cáo nhập của bộ vừa thêm (chỉ giữ modal mở khi có cảnh báo/bài
  // bị bỏ qua để chủ đọc được quyết định trục của importer).
  const [addReport, setAddReport] = useState<AddedSet | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  // Danh sách task của từng bộ (mở khi bấm "Danh sách task"): task kèm
  // trục chính + ghi nhận di trú, tải riêng theo bộ và nhớ lại.
  const [openTasksSetId, setOpenTasksSetId] = useState<string | null>(null)
  const [tasksBySet, setTasksBySet] = useState<Record<string, BenchSetTask[]>>({})
  const [tasksLoadingSetId, setTasksLoadingSetId] = useState<string | null>(null)
  // Hoàn tất bộ pending_checkout: đường dẫn checkout gõ theo từng bộ,
  // lỗi checkout hiện ngay dưới ô nhập (bộ giữ nguyên pending).
  const [checkoutPaths, setCheckoutPaths] = useState<Record<string, string>>({})
  const [checkoutErrors, setCheckoutErrors] = useState<Record<string, string>>({})
  const [checkoutBusySetId, setCheckoutBusySetId] = useState<string | null>(null)
  const [checkoutReports, setCheckoutReports] = useState<Record<string, AddedSet>>({})
  // Xóa bộ tự thêm (Việc 5): bộ đang xóa (busy V4-10 trên nút) và lý do
  // BE từ chối (409) hiện ngay trên thẻ của bộ đó.
  const [deleteBusySetId, setDeleteBusySetId] = useState<string | null>(null)
  const [deleteErrors, setDeleteErrors] = useState<Record<string, string>>({})

  const sets: BenchSet[] = page.data?.sets ?? []
  const brokenTaskDirs: string[] = page.data?.brokenTaskDirs ?? []
  const mode = page.data?.mode ?? 'new'
  const entries: BenchHistoryEntry[] = page.data?.entries ?? []
  const latestKite = entries.find((e) => e.result.kind === 'kite')
  const latestResult = latestKite?.result.kind === 'kite' ? latestKite.result : null
  // Điểm tổng + bậc lấy thẳng từ tem criteria của BE (cùng giá trị dòng
  // lịch sử của lần chạy đó hiện) — không tính lại từ các trục ở FE: tính
  // lại bằng float đã lệch 0,1 và lật bậc ở biên (vd trung bình đúng
  // 19,95 thành 19,9 bậc 1 thay vì 20,0 bậc 2).
  const latestOverall = latestResult?.overall ?? null
  const latestLevel = latestResult?.level ?? null
  const kaggleWorker = workers.data ? firstIdleKaggleWorker(workers.data.workers) : null

  // Bảng 5 bậc để hiện tên: bảng BE (/api/bench/levels) trước, khóa i18n
  // bench.level.* dự phòng khi bảng BE không tải được.
  const levelDisplay: { level: number; vi: string; en: string }[] = page.data?.levels?.levels.length
    ? page.data.levels.levels.map((lv) => ({ level: lv.level, vi: lv.nameVi, en: lv.nameEn }))
    : LEVEL_NAMES_FALLBACK
  const minTasksPerAxis = page.data?.levels?.minTasksPerAxis ?? null

  /** Tên bậc (VI · EN) của một số bậc: bảng BE, rồi tem của lần chạy. */
  function levelName(level: number | null, result?: Extract<HistoryResult, { kind: 'kite' }> | null) {
    if (level == null) return null
    const fromTable = levelDisplay.find((lv) => lv.level === level)
    if (fromTable?.vi) return fromTable
    if (result?.levelNameVi) return { level, vi: result.levelNameVi, en: result.levelNameEn ?? '' }
    return fromTable ?? null
  }

  /** Trục chưa đủ dữ liệu: trạng thái BE insufficient/no_tasks hoặc không có điểm. */
  function axisInsufficient(result: Extract<HistoryResult, { kind: 'kite' }>, axis: string): boolean {
    return result.axes[axis] == null || result.axesStatus[axis] !== 'ok'
  }

  /** Giá trị hiện cho một trục: điểm % hoặc "Chưa đủ dữ liệu (2/3 task)". */
  function axisValueLabel(result: Extract<HistoryResult, { kind: 'kite' }>, axis: string): string {
    const score = result.axes[axis] ?? null
    if (!axisInsufficient(result, axis) && score != null) return fmtPctSmart(score)
    const counts = result.axesCounts?.[axis]
    if (counts && minTasksPerAxis != null) return `${s.insufficient} (${counts.total}/${minTasksPerAxis} ${s.tasksCount})`
    if (counts) return `${s.insufficient} (${counts.total} ${s.tasksCount})`
    return s.insufficient
  }

  /** Nhãn trục hiển thị theo ngôn ngữ (tên chuẩn BE -> khóa i18n). */
  function axisLabel(axis: string): string {
    const key = AXIS_LABEL_BY_NAME[axis]
    return key ? t(key) : axis
  }

  /** Cách trục của một bài được quyết định, theo axis_source của BE. */
  function axisSourceLabel(source: string | null): string {
    if (source === 'default') return s.axisSourceDefault
    if (source === 'category_map') return s.axisSourceCategory
    if (source === 'tag_map') return s.axisSourceTag
    if (source === 'downgraded_no_par') return s.axisSourceDowngraded
    if (source === 'task_yaml') return s.axisSourceTaskYaml
    if (source && source.startsWith('override')) return s.axisSourceOverride
    return source ?? ''
  }

  /** Nguồn chuẩn của bộ có sẵn theo ngôn ngữ trang (khi BE không trả origin). */
  function builtinSource(setId: string): string | undefined {
    if (setId === SET_KITE) return s.sourceKite
    if (setId === SET_SWE_BENCH) return s.sourceSwe
    return SET_SOURCE[setId]
  }

  /** Nguồn của bộ ngoài (origin BE trước, nguồn chuẩn của bộ có sẵn sau). */
  function setSourceText(setId: string): string | null {
    const set = sets.find((candidate) => candidate.id === setId)
    const origin = set?.origin?.type === 'link' && set.origin.url ? set.origin.url : set?.origin?.filename
    return origin ?? builtinSource(setId) ?? null
  }

  /** Từ đếm task đúng số ít/số nhiều của ngôn ngữ trang ("1 task", không "1 tasks"). */
  function tasksWord(n: number): string {
    return language === 'en' && n === 1 ? 'task' : s.tasksCount
  }

  function runnableTasksWord(n: number): string {
    return language === 'en' && n === 1 ? 'runnable task' : s.runnableTasks
  }

  /**
   * Giải thích bộ đang chờ checkout, dựng từ trường có cấu trúc
   * (pending_count) theo ngôn ngữ trang — không hiện nguyên văn ghi
   * chú tiếng Việt của BE. Khai báo trục đã lưu hiện ở dòng riêng
   * (checkoutDeclared) nên ghi chú này không lặp lại nó.
   */
  function pendingNoteText(count: number): string {
    return s.pendingNote.replace('{n}', String(count))
  }

  // Thanh tiến độ ước lượng trong lúc chạy (như demo: 2% → 96%).
  useEffect(() => {
    if (!runningInfo) return
    const id = window.setInterval(() => {
      setRunPct((p) => Math.min(96, p + 9 + Math.random() * 10))
    }, 1500)
    return () => window.clearInterval(id)
  }, [runningInfo])

  // Hỏi lại lịch sử mỗi 10s trong lúc chạy (tối đa 10 phút); lần đo xong
  // thì lịch sử dài thêm 1 entry → tắt trạng thái đang chạy.
  const reloadRef = useRef(page.reload)
  reloadRef.current = page.reload
  useEffect(() => {
    if (!runningInfo) return
    if (entries.length > runningInfo.entriesAtStart) {
      setRunningInfo(null)
      return
    }
    let polls = 0
    const id = window.setInterval(() => {
      polls += 1
      if (polls > 60) {
        window.clearInterval(id)
        return
      }
      void reloadRef.current()
    }, 10000)
    return () => window.clearInterval(id)
  }, [runningInfo, entries.length])

  function kindLabel(set: BenchSet): string {
    if (set.kind === 'kite') return s.kindKite
    if (set.kind === 'external') return s.kindExternal
    const origin = set.origin?.type === 'link' ? ` · ${s.originLink}` : set.origin?.type === 'file' ? ` · ${s.originFile}` : ''
    return `${s.kindCustom}${origin}`
  }

  /**
   * Số task chạy được THẬT của một bộ (BE tính từ đĩa/mã ở trường
   * ``runnable``). BE cũ chưa có trường này thì suy từ imported/v1 —
   * không bao giờ lấy dataset_total (cỡ danh nghĩa của bộ gốc) làm số
   * task đã có.
   */
  function runnableCount(set: BenchSet): number {
    if (typeof set.runnable === 'number') return set.runnable
    if (set.kind === 'kite') return set.task_count + (set.v1_task_count ?? set.imported ?? 0)
    return set.imported ?? set.task_count
  }

  function countLabel(set: BenchSet): string {
    // Số chính luôn là số task đã nạp chạy được thật ("X task"). Cỡ bộ
    // gốc (dataset_total 89/500, hay số bài trong file nhập của bộ tự
    // thêm) chỉ hiện dạng phụ "(bộ gốc Y task)" khi khác số đã nạp —
    // không hiện "89 task" như thể đã có khi chưa nạp bài nào (mâu
    // thuẫn cũ: thẻ ghi 89 task mà danh sách task trống).
    const runnable = runnableCount(set)
    if (set.kind === 'kite') {
      const v1 = set.v1_task_count ?? set.imported ?? 0
      if (v1 > 0) return `${runnable} ${runnableTasksWord(runnable)} (${set.task_count} ${s.scenariosWord} + ${v1} ${s.v1Word})`
      return `${runnable} ${runnableTasksWord(runnable)}`
    }
    if (set.kind === 'external') {
      const total = set.dataset_total
      if (total != null && total !== runnable) return `${runnable} ${tasksWord(runnable)} (${s.datasetWord} ${total} ${tasksWord(total)})`
      return `${runnable} ${tasksWord(runnable)}`
    }
    if (runnable < set.task_count) return `${runnable} ${runnableTasksWord(runnable)} (${s.fileWord} ${set.task_count} ${tasksWord(set.task_count)})`
    return `${runnable} ${runnableTasksWord(runnable)}`
  }

  /**
   * Các lý do nút "Chạy bench" của một bộ đang bị khóa ([] = bấm được).
   * Mỗi lý do một dòng chữ ngắn hiện ngay dưới nút, không giấu trong
   * tooltip: bench chỉ chạy trên worker Kaggle đang rảnh, cần ít nhất
   * 1 task chạy được, và mỗi lúc chỉ một lần đo giữ worker.
   */
  function runDisabledReasons(set: BenchSet): string[] {
    // Chính bộ này đang chạy (kể cả khoảnh khắc đang gửi lệnh chạy):
    // đó là lý do duy nhất đúng — worker bận chính vì lần đo này nên
    // không thêm lý do "cần worker rảnh" gây hiểu nhầm.
    if (runningInfo?.setId === set.id || runningSet === set.id) return [s.reasonThisRunning]
    const reasons: string[] = []
    if (set.status === 'pending_checkout') reasons.push(s.reasonPending)
    else if ((set.invalid_task_count ?? 0) > 0) {
      // Cổng BE từ chối bộ có bài invalid trên đĩa (đo sẽ thiếu bài lặng
      // lẽ): khóa kèm số bài hỏng, khớp invalid_task_count của BE.
      reasons.push(s.reasonInvalidTasks.replace('{n}', String(set.invalid_task_count)))
    } else if (runnableCount(set) === 0) reasons.push(s.reasonNoTasks)
    if (brokenTaskDirs.length > 0) {
      reasons.push(s.reasonBrokenDirs.replace('{n}', String(brokenTaskDirs.length)))
    }
    if (!kaggleWorker) reasons.push(s.reasonNoWorker)
    if (runningInfo) reasons.push(s.reasonOtherRunning)
    return reasons
  }

  /** "24 task · Nguồn: <url/file>" — origin BE trước, nguồn chuẩn demo sau, không bịa. */
  function descLine(set: BenchSet): string {
    const origin = set.origin?.type === 'link' && set.origin.url ? set.origin.url : set.origin?.filename
    const source = origin ?? builtinSource(set.id)
    return source ? `${countLabel(set)} · ${s.sourceLabel}: ${source}` : countLabel(set)
  }

  async function onPickFile(file: File | undefined | null) {
    if (!file) return
    setAddFile(file)
    setInferred(await inferSuiteFromFile(file))
    if (!addName.trim()) setAddName(file.name.replace(/\.(zip|json|md)$/i, ''))
  }

  async function onRunSet(set: BenchSet) {
    if (runningSet !== null) return
    if (!kaggleWorker) {
      notifyError(new Error(s.noKaggle))
      return
    }
    setRunningSet(set.id)
    try {
      const res = await attempt(() => runBenchSet(set, kaggleWorker, mode), s.runStarted)
      if (res) {
        setRunPct(2)
        setRunningInfo({
          setId: set.id,
          setName: displaySetName(set.id, set.name, s),
          taskCount: runnableCount(set),
          entriesAtStart: entries.length,
        })
        window.setTimeout(() => void page.reload(), 5000)
      }
    } finally {
      setRunningSet(null)
    }
  }

  /** C5 — "Tải lại" thẻ "Danh sách bench": chỉ GET /api/bench/sets, vá
      đúng phần sets trong dữ liệu trang (lịch sử + điểm tổng giữ nguyên). */
  async function onReloadSets() {
    if (refreshingSets || !page.data) return
    setRefreshingSets(true)
    try {
      const fresh = await loadBenchSets()
      // Chỉ vá sets; giữ nguyên mode của lần tải trang (tránh lật chế độ
      // chạy khi một đầu endpoint trả 404 nhất thời trong lúc tải lại).
      page.setData((prev) => (prev ? { ...prev, sets: fresh.sets, brokenTaskDirs: fresh.brokenTaskDirs } : { mode: fresh.mode, sets: fresh.sets, brokenTaskDirs: fresh.brokenTaskDirs, entries: [], levels: null }))
      // Danh sách task đã nhớ theo bộ có thể cũ hơn danh sách bench vừa
      // tải (task trên đĩa đổi ngoài trang): bỏ nhớ + đóng danh sách đang
      // mở để lần mở sau tải lại từ BE, không hiện danh sách cũ.
      setTasksBySet({})
      setOpenTasksSetId(null)
    } catch (error) {
      notifyError(error)
    } finally {
      setRefreshingSets(false)
    }
  }

  /** E3 — "Tải lại" thẻ "Lịch sử chạy bench": chỉ GET /api/bench/runs, vá
      đúng phần entries (điểm tổng + radar suy từ lần chạy Kite mới nhất nên
      cập nhật theo cùng dữ liệu này; danh sách bench giữ nguyên). */
  async function onReloadRuns() {
    if (refreshingRuns || !page.data) return
    setRefreshingRuns(true)
    try {
      const fresh = await loadBenchRuns()
      page.setData((prev) =>
        prev ? { ...prev, entries: fresh.entries, levels: fresh.levels } : { mode: fresh.mode, sets: [], brokenTaskDirs: [], entries: fresh.entries, levels: fresh.levels },
      )
    } catch (error) {
      notifyError(error)
    } finally {
      setRefreshingRuns(false)
    }
  }

  function resetAddFields() {
    setAddName('')
    setAddFile(null)
    setInferred(null)
    setAddUrl('')
    setUrlError('')
    setAddAxis('')
    setAddPar('')
    setAddBudgetGpu('')
    setAddBudgetUsd('')
    setAddExpectedFiles('')
    setAddLessonRef('')
  }

  function resetAddForm() {
    resetAddFields()
    setAddReport(null)
  }

  /** Số dương từ ô nhập số; null khi trống/không phải số dương. */
  function positiveNumber(value: number | string): number | null {
    const n = typeof value === 'number' ? value : Number(value)
    return Number.isFinite(n) && n > 0 ? n : null
  }

  /**
   * Trường bắt buộc còn thiếu của trục đã chọn (null = gửi được).
   * expected_files không nằm ở đây: nó là tùy chọn ghi đè — để trống
   * thì BE suy từ gold patch từng instance SWE-bench, bài không suy
   * được (Terminal-Bench) bị bỏ qua kèm lý do trong báo cáo nhập.
   */
  function axisFieldError(): string | null {
    if (addAxis === 'Tốc độ' && positiveNumber(addPar) == null) return s.parError
    if (addAxis === 'Chi phí' && positiveNumber(addBudgetGpu) == null && positiveNumber(addBudgetUsd) == null) {
      return s.budgetError
    }
    if (addAxis === 'Trí nhớ' && !addLessonRef.trim()) return s.lessonRefError
    return null
  }

  /** Khai báo trục gửi kèm createBenchSet (chỉ trường của trục đã chọn). */
  function axisInput() {
    if (!addAxis) return {}
    return {
      axis: addAxis,
      parSeconds: addAxis === 'Tốc độ' ? positiveNumber(addPar) : null,
      costBudgetGpuMinutes: addAxis === 'Chi phí' ? positiveNumber(addBudgetGpu) : null,
      costBudgetUsd: addAxis === 'Chi phí' ? positiveNumber(addBudgetUsd) : null,
      expectedFiles: addAxis === 'Phân tích' || addAxis === 'Đúng việc' ? addExpectedFiles.trim() : '',
      lessonRef: addAxis === 'Trí nhớ' ? addLessonRef.trim() : '',
    }
  }

  /**
   * Số task trong thông báo "đã thêm": số chính là bài đã nạp chạy được
   * ngay (task_count_loaded); tổng bài trong file chỉ là phụ khi khác
   * (có bài bị bỏ qua / đang chờ checkout) — không báo tổng file như
   * thể đã có đủ task chạy được.
   */
  function addedSummary(added: AddedSet): string {
    const loaded = (added.task_count_loaded === 1 ? s.addedLoadedTasksOne : s.addedLoadedTasks).replace(
      '{n}',
      String(added.task_count_loaded),
    )
    return added.source_total !== added.task_count_loaded
      ? `${loaded}, ${(added.source_total === 1 ? s.addedFileTasksOne : s.addedFileTasks).replace('{n}', String(added.source_total))}`
      : loaded
  }

  /** Sau khi thêm: có cảnh báo/bài bị bỏ qua thì giữ modal hiện báo cáo.
   * Thêm thành công là xóa nháp + reset trường ở cả hai nhánh (nhánh báo
   * cáo giữ addReport để đọc, đóng báo cáo xong mở lại là form trống). */
  function afterAdded(added: AddedSet) {
    // Danh sách task đã nhớ theo bộ có thể thiếu bài vừa nhập: bỏ nhớ.
    setTasksBySet({})
    setOpenTasksSetId(null)
    page.reload()
    clearDraft()
    if (added.warnings.length || added.skipped.length) {
      setAddReport(added)
      resetAddFields()
      return
    }
    notifyOk(
      language === 'en'
        ? `Added ${added.name} (${addedSummary(added)}).${added.status === 'pending_checkout' ? ` ${pendingNoteText(added.pending_count)}` : ''}`
        : `Đã thêm ${added.name} (${addedSummary(added)}).${added.status === 'pending_checkout' ? ` ${pendingNoteText(added.pending_count)}` : ''}`,
    )
    resetAddForm()
    setAddOpen(false)
  }

  async function onAddFile() {
    if (!addFile) {
      notifyError(new Error(s.pickFileFirst))
      return
    }
    setAddBusy(true)
    try {
      const added = await createBenchSet({ name: addName.trim(), file: addFile, ...axisInput() })
      afterAdded(added)
    } catch (error) {
      notifyError(error)
    } finally {
      setAddBusy(false)
    }
  }

  async function onAddUrl() {
    const url = addUrl.trim()
    if (!url) {
      // Lỗi hiện inline dưới ô link (D15), không đẩy ra toast.
      setUrlError(s.pasteUrlFirst)
      return
    }
    try {
      // eslint-disable-next-line no-new
      new URL(url)
    } catch {
      setUrlError(s.badUrl)
      return
    }
    setUrlError('')
    setAddBusy(true)
    try {
      const added = await createBenchSet({ name: addName.trim(), link: url, ...axisInput() })
      afterAdded(added)
    } catch (error) {
      notifyError(error)
    } finally {
      setAddBusy(false)
    }
  }

  /** "kaggle-han · qwen3.6 · GPU Kaggle" — chỉ phần BE trả thật. */
  function runLine(entry: BenchHistoryEntry): string {
    const parts = [entry.worker, entry.model].filter((p): p is string => !!p && p !== '—')
    return parts.length ? `${parts.join(' · ')} · GPU Kaggle` : ''
  }

  /** Mở/đóng danh sách task của một bộ; lần mở đầu tải từ BE rồi nhớ lại. */
  async function onToggleTasks(set: BenchSet) {
    if (openTasksSetId === set.id) {
      setOpenTasksSetId(null)
      return
    }
    setOpenTasksSetId(set.id)
    if (tasksBySet[set.id]) return
    setTasksLoadingSetId(set.id)
    try {
      const tasks = await loadBenchSetTasks(set.id, mode)
      setTasksBySet((prev) => ({ ...prev, [set.id]: tasks }))
    } catch (error) {
      notifyError(error)
      setOpenTasksSetId(null)
    } finally {
      setTasksLoadingSetId(null)
    }
  }

  /** Khai báo trục đã lưu của bộ pending, một dòng (chỉ phần đã khai). */
  function declarationSummary(set: BenchSet): string | null {
    const d = set.axis_declaration
    if (!d) return null
    const parts: string[] = [d.axis?.trim() ? d.axis.trim() : s.axisAuto]
    if (d.par_seconds != null) parts.push(`par ${d.par_seconds}s`)
    if (d.cost_budget_gpu_minutes != null) parts.push(`${d.cost_budget_gpu_minutes} ${s.budgetGpu}`)
    if (d.cost_budget_usd != null) parts.push(`$${d.cost_budget_usd}`)
    if (d.expected_files?.length) parts.push(`expected_files: ${d.expected_files.join(', ')}`)
    if (d.lesson_ref) parts.push(`lesson_ref: ${d.lesson_ref}`)
    return parts.join(' · ')
  }

  /** Checkout bộ pending: BE áp khai báo đã lưu; lỗi thì bộ giữ pending. */
  async function onCheckout(set: BenchSet) {
    if (checkoutBusySetId === set.id) return
    const path = (checkoutPaths[set.id] ?? '').trim()
    if (!path) {
      setCheckoutErrors((prev) => ({ ...prev, [set.id]: s.checkoutNeedPath }))
      return
    }
    setCheckoutBusySetId(set.id)
    setCheckoutErrors((prev) => ({ ...prev, [set.id]: '' }))
    try {
      const done = await checkoutBenchSet(set.id, path)
      setTasksBySet({})
      setOpenTasksSetId(null)
      if (done.warnings.length || done.skipped.length) {
        setCheckoutReports((prev) => ({ ...prev, [set.id]: done }))
      }
      notifyOk(
        language === 'en'
          ? `Checkout done: ${done.name} imported ${done.importReport.length}/${done.task_count} ${tasksWord(done.task_count)}.`
          : `Đã checkout ${done.name}: nhập ${done.importReport.length}/${done.task_count} task.`,
      )
      page.reload()
    } catch (error) {
      setCheckoutErrors((prev) => ({
        ...prev,
        [set.id]: error instanceof Error ? error.message : String(error),
      }))
    } finally {
      setCheckoutBusySetId(null)
    }
  }

  /** Nội dung hộp xác nhận xóa: tên bộ + số task của bộ + lịch sử chạy
      sẽ mất (bộ pending thì instance chờ checkout cũng mất). */
  function deleteMessage(set: BenchSet): string {
    // Bộ pending chưa nạp task nào (task_ids rỗng) — số task nêu trong
    // hộp là số task trong file nhập (task_count), khớp dòng thẻ
    // "0 task chạy được (trong file nhập N task)", không ghi "(0 task)".
    const n = set.pending_count ? set.task_count : (set.task_ids?.length ?? runnableCount(set))
    const body = (n === 1 ? s.deleteBodyOne : s.deleteBody)
      .replace('{name}', displaySetName(set.id, set.name, s))
      .replace('{n}', String(n))
    if (!set.pending_count) return body
    const pending = (set.pending_count === 1 ? s.deletePendingOne : s.deletePending).replace(
      '{n}',
      String(set.pending_count),
    )
    return `${body} ${pending}`
  }

  /** Xóa bộ tự thêm: BE xóa thư mục bài + lịch sử chạy của bộ. Xong thì
      thẻ và các dòng lịch sử của bộ rời trang ngay kèm toast; BE từ chối
      (409 đang có lần đo chạy…) thì lý do thật hiện trên thẻ. */
  async function onDeleteSet(set: BenchSet) {
    if (deleteBusySetId === set.id) return
    setDeleteBusySetId(set.id)
    setDeleteErrors((prev) => ({ ...prev, [set.id]: '' }))
    try {
      await deleteBenchSet(set.id)
      page.setData((prev) =>
        prev
          ? {
              ...prev,
              sets: prev.sets.filter((candidate) => candidate.id !== set.id),
              entries: prev.entries.filter((entry) => entry.setId !== set.id),
            }
          : prev,
      )
      setTasksBySet((prev) => {
        const next = { ...prev }
        delete next[set.id]
        return next
      })
      if (openTasksSetId === set.id) setOpenTasksSetId(null)
      notifyOk(s.deletedOk.replace('{name}', displaySetName(set.id, set.name, s)))
      void page.reload()
    } catch (error) {
      setDeleteErrors((prev) => ({
        ...prev,
        [set.id]: error instanceof Error ? error.message : String(error),
      }))
      notifyError(error)
    } finally {
      setDeleteBusySetId(null)
    }
  }

  /** Phần giá trị của "Kết quả: 17/24 task đúng · đạt 70,8%"
      (dòng Kite chưa có đúng/tổng thì hiện điểm tổng + bậc). */
  function resultLine(entry: BenchHistoryEntry): string {
    const r = entry.result
    if (r.kind === 'kite') {
      if (r.passed != null && r.total != null && r.pct != null) {
        return `${r.passed}/${r.total} ${s.tasksDone} · ${s.achieved} ${fmtPctSmart(r.pct)}`
      }
      if (r.overall == null) return s.insufficient
      const name = levelName(r.level, r)
      return name ? `${formatPct(r.overall, 1)} · ${name.vi}` : formatPct(r.overall, 1)
    }
    if (r.kind === 'external' || r.kind === 'legacy') {
      const tail = r.kind === 'legacy' ? ` (${s.historyLegacyNote})` : ''
      return `${r.passed}/${r.total} ${s.tasksDone} · ${s.achieved} ${r.pct == null ? '—' : fmtPctSmart(r.pct)}${tail}`
    }
    return '—'
  }

  const addIntroTarget =
    kaggleWorker && latestKite?.model ? ` (${kaggleWorker.id} · ${latestKite.model} · GPU Kaggle)` : ''

  return (
    <Page
      title={t('bench.title')}
      actions={
        <Button variant="default" className="bench-header-btn" disabled={runningInfo != null} title={runningInfo != null ? s.reasonOtherRunning : undefined} onClick={() => setAddOpen(true)}>
          {s.addBtn}
        </Button>
      }
    >
      <div className="bench-page">
        {/* Lưới trên theo demo (.bench-layout): radar 5 phần, điểm tổng 4 phần. */}
        <div className="bench-top-grid">
          <Card withBorder className="bench-card bench-radar-card">
            <Group justify="space-between" mb="md" wrap="nowrap">
              <Text fw={600} className="bench-axes-head-title">
                {s.axesTitle}
              </Text>
              {latestKite?.model ? (
                <Text size="sm" c="dimmed" truncate style={{ flexShrink: 1, minWidth: 0 }}>
                  {latestKite.model} · GPU Kaggle
                </Text>
              ) : null}
            </Group>
            {/* Khung chỉ còn lưới radar (Thuận, 03/12/2026: bỏ bảng thanh
                điểm 8 trục dưới radar; danh sách trục vẫn ở thẻ "Điểm
                tổng & cấp độ"). Radar giãn lấp phần khung còn lại —
                .bench-radar-wrap giữ chiều cao thẻ như trước. */}
            {/* --with-note khi có dòng ghi chú ngay dưới radar (trạng thái
                trống hoặc trục thiếu dữ liệu): khung radar nhường đúng
                chiều cao dòng đó để hai thẻ trên cùng hàng giữ nguyên
                chiều cao như nhau. */}
            <div
              className={
                (!page.loading && !page.error && !latestResult) ||
                (latestResult && AXES.some((name) => axisInsufficient(latestResult, name)))
                  ? 'bench-radar-wrap bench-radar-wrap--with-note'
                  : 'bench-radar-wrap'
              }
            >
              {/* Trục chưa đủ dữ liệu truyền null: radar bỏ điểm của trục đó
                  (đa giác nối thẳng qua các trục có điểm, không vẽ về 0);
                  ghi chú ngay dưới nêu tên các trục bị bỏ điểm. */}
              <RadarChart
                axes={AXES.map((name) => t(AXIS_LABEL_BY_NAME[name]))}
                showLegend={false}
                series={
                  latestResult
                    ? [
                        {
                          label: `${latestKite?.setName ?? ''} · ${latestKite?.model ?? ''}`,
                          values: AXES.map((name) =>
                            axisInsufficient(latestResult, name) ? null : (latestResult.axes[name] ?? null),
                          ),
                        },
                      ]
                    : []
                }
              />
            </div>
            {/* Trạng thái trống: chưa có lần chạy Kite nào — lưới radar
                trống + dòng này ngay dưới radar (khung radar nhường đúng
                chiều cao dòng này nên thẻ không đổi kích thước). */}
            {!page.loading && !page.error && !latestResult ? (
              <Text size="sm" c="dimmed" ta="center" mt="xs" className="bench-radar-empty-note">
                {t('bench.radar.empty')}
              </Text>
            ) : null}
            {latestResult && AXES.some((name) => axisInsufficient(latestResult, name)) ? (
              <Text size="xs" c="dimmed" ta="center" mt="xs">
                {s.radarGapNote}: {AXES.filter((name) => axisInsufficient(latestResult, name)).map(axisLabel).join(', ')}
              </Text>
            ) : null}
            {/* Trạng thái đang chạy (D12, demo #benchRunStatus): dòng chữ + thanh tiến độ dưới radar. */}
            {runningInfo ? (
              <div className="bench-run-status">
                <div className="bench-run-status-text">
                  {s.runningPre} <b>{runningInfo.setName}</b>
                  {latestKite?.model ? (
                    <>
                      {' '}
                      {s.runningFor} {latestKite.model}
                    </>
                  ) : null}{' '}
                  {s.runningOn} {runningInfo.taskCount} {s.runningTasks}
                </div>
                <div className="bench-run-bar">
                  <div className="bench-run-bar-fill" style={{ width: `${runPct}%` }} />
                </div>
              </div>
            ) : null}
          </Card>

          {/* Thẻ riêng "Điểm tổng & cấp độ" (demo §8): số lớn + chip cấp độ + 5 ô Dreyfus + danh sách 8 trục. */}
          <Card withBorder className="bench-card">
            <Text fw={600} mb="xs">
              {s.scoreTitle}
            </Text>
            {page.loading && !page.data ? (
              <Loading variant="detail" rows={5} />
            ) : page.error && !page.data ? (
              <Loading error={page.error} onRetry={page.reload} />
            ) : latestOverall != null ? (
              <div className="bench-score-head">
                <Text className="bench-score-big">{formatPct(latestOverall, 1)}</Text>
                {levelName(latestLevel, latestResult) ? (
                  <span className="bench-level-chip">
                    {levelName(latestLevel, latestResult)?.vi} · {levelName(latestLevel, latestResult)?.en}
                  </span>
                ) : null}
                {latestResult && latestResult.overallAxes < AXES.length ? (
                  <Text size="xs" c="dimmed" mt={6}>
                    {s.overallAxesNote.replace('{n}', String(latestResult.overallAxes))}
                  </Text>
                ) : null}
              </div>
            ) : latestResult ? (
              <Text size="sm" c="dimmed" mb="md">
                {s.insufficient}
              </Text>
            ) : (
              <Text size="sm" c="dimmed" mb="md">
                {t('bench.score.empty')}
              </Text>
            )}
            {/* 5 ô bậc Dreyfus, 1 hàng; tên bậc + mốc chia đều 20 từ BE
                (/api/bench/levels). Ô đang chọn (theo bậc BE của lần chạy
                mới nhất) viền accent, nền #26264a. Chỉ hiển thị, không phải bộ chọn. */}
            <SimpleGrid cols={5} spacing={5} mb="md">
              {levelDisplay.map((lv) => (
                <div key={lv.level} className="bench-level-box" data-selected={latestLevel === lv.level}>
                  <div className="bench-level-box-vi">{lv.vi}</div>
                  <div className="bench-level-box-en">{lv.en}</div>
                </div>
              ))}
            </SimpleGrid>
            <Stack gap="xs">
              {AXES.map((name) => {
                const insufficient = latestResult ? axisInsufficient(latestResult, name) : true
                return (
                  <Group key={name} gap="sm" wrap="nowrap">
                    <span className="bench-axis-dot" data-insufficient={insufficient} />
                    <Text size="sm" style={{ flex: 1, minWidth: 0 }}>
                      {t(AXIS_LABEL_BY_NAME[name])}
                    </Text>
                    <Text size="sm" fw={insufficient ? 400 : 600} c={insufficient ? 'dimmed' : undefined} className="bench-mono bench-axis-value">
                      {latestResult ? axisValueLabel(latestResult, name) : '—'}
                    </Text>
                  </Group>
                )
              })}
            </Stack>
          </Card>
        </div>

        <SimpleGrid cols={{ base: 1, lg: 2 }} mt="md">
          <Card withBorder className="bench-card">
            <Group justify="space-between" mb="xs">
              <Text fw={600}>{s.listTitle}</Text>
              <Group gap="xs">
                {page.data ? (
                  <Text size="sm" c="dimmed">
                    {`${sets.length} bench`}
                  </Text>
                ) : (
                  <span className="kite-skel-line" style={{ display: 'inline-block', width: 64, height: 12 }} aria-hidden="true" />
                )}
                {/* C5 — nút làm mới danh sách (mẫu "Tải lại" trang Kiến thức):
                    chỉ tải lại GET /api/bench/sets, không tải lại toàn trang. */}
                <Button
                  variant="default"
                  size="sm"
                  className="bench-reload-btn"
                  leftSection={<IconRefresh size={15} />}
                  disabled={refreshingSets || !page.data}
                  aria-busy={refreshingSets}
                  aria-label={s.reloadSetsLabel}
                  onClick={() => void onReloadSets()}
                >
                  {refreshingSets ? s.reloading : s.reload}
                </Button>
              </Group>
            </Group>
            <Text size="xs" c="dimmed" mb="sm">
              {kaggleWorker ? `${s.kaggleIdle}: ${kaggleWorker.id}` : s.noKaggle}
            </Text>
            {!page.data ? (
              <Loading error={page.error} variant="cards" rows={2} onRetry={page.reload} />
            ) : (
              <Stack gap="sm">
                {sets.map((set) => {
                  const running = runningSet === set.id || runningInfo?.setId === set.id
                  const blocked = runnableCount(set) === 0 || set.status === 'pending_checkout'
                    || (set.invalid_task_count ?? 0) > 0 || brokenTaskDirs.length > 0
                  const runReasons = runDisabledReasons(set)
                  const runReasonId = `bench-run-reason-${set.id}`
                  return (
                    <div key={set.id} className="bench-set-item">
                      <Group justify="space-between" gap="sm" wrap="nowrap">
                        <Text size="sm" fw={600} truncate title={displaySetName(set.id, set.name, s)}>
                          {displaySetName(set.id, set.name, s)}
                        </Text>
                        <span className="bench-kind-chip">{kindLabel(set)}</span>
                      </Group>
                      <Text size="xs" c="dimmed" mt={2} style={{ overflowWrap: 'anywhere' }}>
                        {descLine(set)}
                      </Text>
                      <Group gap="sm" mt="sm" wrap="nowrap">
                        <Button
                          size="sm"
                          className="bench-run-btn"
                          color="#6c6ce5"
                          disabled={runningSet === set.id || !kaggleWorker || blocked || runningInfo != null}
                          aria-busy={runningSet === set.id}
                          title={runReasons.length ? runReasons.join(' ') : undefined}
                          aria-describedby={runReasons.length ? runReasonId : undefined}
                          onClick={() => onRunSet(set)}
                        >
                          {running ? s.running : s.runBtn}
                        </Button>
                        <Text size="xs" c="dimmed">
                          {set.kind === 'kite' ? s.kindNoteKite : s.kindNoteExternal}
                        </Text>
                      </Group>
                      {runReasons.length ? (
                        <div id={runReasonId}>
                          {runReasons.map((reason, i) => (
                            <Text key={reason} size="xs" c="dimmed" mt={i === 0 ? 6 : 2} className="bench-run-reason">
                              {reason}
                            </Text>
                          ))}
                        </div>
                      ) : null}
                      {set.status === 'pending_checkout' ? (
                        <Text size="xs" c="dimmed" mt={2}>
                          {pendingNoteText(set.pending_count ?? 0)}
                        </Text>
                      ) : null}
                      {set.status === 'pending_checkout' ? (
                        <div>
                          {declarationSummary(set) ? (
                            <Text size="xs" c="dimmed" mt={2}>
                              {s.checkoutDeclared}: {declarationSummary(set)}
                            </Text>
                          ) : null}
                          {set.pending_count ? (
                            <Text size="xs" c="dimmed" mt={2}>
                              {(set.pending_count === 1 ? s.checkoutPendingOne : s.checkoutPending).replace(
                                '{n}',
                                String(set.pending_count),
                              )}
                            </Text>
                          ) : null}
                          <Group gap="sm" mt="sm" wrap="nowrap" align="flex-end">
                            <TextInput
                              label={s.checkoutPathLabel}
                              placeholder={s.checkoutPathPlaceholder}
                              value={checkoutPaths[set.id] ?? ''}
                              onChange={(e) => {
                                const value = e.currentTarget.value
                                setCheckoutPaths((prev) => ({ ...prev, [set.id]: value }))
                                if (checkoutErrors[set.id]) {
                                  setCheckoutErrors((prev) => ({ ...prev, [set.id]: '' }))
                                }
                              }}
                              error={checkoutErrors[set.id] || undefined}
                              style={{ flex: 1, minWidth: 0 }}
                            />
                            <Button
                              size="sm"
                              className="bench-accent-btn"
                              color="#6c6ce5"
                              disabled={checkoutBusySetId === set.id}
                              aria-busy={checkoutBusySetId === set.id}
                              onClick={() => void onCheckout(set)}
                            >
                              {checkoutBusySetId === set.id ? s.checkingOut : s.checkoutBtn}
                            </Button>
                          </Group>
                        </div>
                      ) : null}
                      {checkoutReports[set.id] ? (
                        <div>
                          {checkoutReports[set.id].warnings.map((warning) => (
                            <Text key={warning} size="xs" c="dimmed" mt={2} style={{ overflowWrap: 'anywhere' }}>
                              {warning}
                            </Text>
                          ))}
                          {checkoutReports[set.id].skipped.map((row) => (
                            <Text key={row.taskId} size="xs" c="dimmed" mt={2} style={{ overflowWrap: 'anywhere' }}>
                              {row.taskId}: {row.reason}
                            </Text>
                          ))}
                        </div>
                      ) : null}
                      <Group gap="sm" mt="sm" wrap="nowrap">
                        <Button
                          size="sm"
                          variant="default"
                          className="bench-tasks-btn"
                          aria-expanded={openTasksSetId === set.id}
                          onClick={() => void onToggleTasks(set)}
                        >
                          {s.tasksBtn}
                        </Button>
                        {/* Việc 5: chỉ bộ TỰ THÊM mới có nút Xóa — 3 bộ có
                            sẵn (kind kite/external) không bao giờ hiện nút. */}
                        {mode === 'new' && set.kind === 'custom' ? (
                          <ConfirmButton
                            size="sm"
                            variant="default"
                            color="red"
                            className="bench-delete-btn"
                            label={deleteBusySetId === set.id ? s.deleting : s.deleteBtn}
                            title={s.deleteTitle}
                            message={deleteMessage(set)}
                            confirmLabel={s.deleteBtn}
                            busyLabel={s.deleting}
                            disabled={deleteBusySetId === set.id}
                            aria-busy={deleteBusySetId === set.id}
                            onConfirm={() => onDeleteSet(set)}
                          />
                        ) : null}
                      </Group>
                      {deleteErrors[set.id] ? (
                        <Text size="xs" c="red" mt={6} className="bench-delete-error">
                          {deleteErrors[set.id]}
                        </Text>
                      ) : null}
                      {openTasksSetId === set.id ? (
                        tasksLoadingSetId === set.id ? (
                          <div style={{ marginTop: 12 }}>
                            {/* Một role="status" duy nhất của Loading (aria-label
                                "Đang tải…"): bọc thêm status ngoài làm AT nghe
                                trạng thái chờ hai lần (Pha 2 Việc 4). */}
                            <Loading rows={3} />
                          </div>
                        ) : tasksBySet[set.id]?.length ? (
                          <div className="bench-task-list">
                            {tasksBySet[set.id].map((task) => (
                              <div key={task.id} className="bench-task-row">
                                <Text size="sm" className="bench-mono bench-task-id">
                                  {task.id}
                                </Text>
                                {task.axis ? (
                                  <span className="bench-axis-chip">{axisLabel(task.axis)}</span>
                                ) : (
                                  <span className="bench-axis-chip" data-empty="true">
                                    {s.noAxis}
                                  </span>
                                )}
                                {!task.ok ? (
                                  <span className="bench-axis-chip" data-invalid="true">
                                    {s.taskInvalid}
                                  </span>
                                ) : null}
                                {task.goal ? (
                                  <Text size="xs" c="dimmed" className="bench-task-goal" title={task.goal}>
                                    {task.goal}
                                  </Text>
                                ) : null}
                                {task.migratedFromAxes.length > 1 ? (
                                  <Text size="xs" c="dimmed" className="bench-task-migrated">
                                    {s.migratedFrom}: {task.migratedFromAxes.map(axisLabel).join(', ')}
                                  </Text>
                                ) : null}
                                {!task.ok && task.errorText ? (
                                  <Text size="xs" c="red" className="bench-task-error">
                                    {task.errorText}
                                  </Text>
                                ) : null}
                              </div>
                            ))}
                          </div>
                        ) : (
                          <Text size="xs" c="dimmed" mt="sm">
                            {set.kind === 'kite' ? s.tasksEmptyKite : s.tasksEmpty}
                          </Text>
                        )
                      ) : null}
                    </div>
                  )
                })}
              </Stack>
            )}
          </Card>

          <Card withBorder className="bench-card">
            <Group justify="space-between" mb="xs">
              <Text fw={600}>{s.historyTitle}</Text>
              {/* E3 — nút làm mới lịch sử (mẫu "Tải lại" trang Kiến thức):
                  chỉ tải lại GET /api/bench/runs, không tải lại toàn trang. */}
              <Button
                variant="default"
                size="sm"
                className="bench-reload-btn"
                leftSection={<IconRefresh size={15} />}
                disabled={refreshingRuns || !page.data}
                aria-busy={refreshingRuns}
                aria-label={s.reloadRunsLabel}
                onClick={() => void onReloadRuns()}
              >
                {refreshingRuns ? s.reloading : s.reload}
              </Button>
            </Group>
            {!page.data ? (
              <Loading error={page.error} variant="table" rows={5} onRetry={page.reload} />
            ) : entries.length ? (
              <Stack gap="sm">
                {entries.map((entry) => {
                  const r = entry.result
                  const line = runLine(entry)
                  return (
                    <div key={entry.key} className="bench-history-entry">
                      <Group justify="space-between" gap="sm" wrap="nowrap">
                        <Text size="sm" fw={600} style={{ overflowWrap: 'anywhere', minWidth: 0 }}>
                          {displaySetName(entry.setId, entry.setName, s)}
                          {line ? (
                            <Text span size="xs" c="dimmed" fw={400}>
                              {' '}
                              {line}
                            </Text>
                          ) : null}
                        </Text>
                        <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
                          {fmtHistoryDate(entry.started, language)}
                        </Text>
                      </Group>
                      <Text size="sm" mt={4}>
                        <span className="bench-muted">{s.resultLabel}: </span>
                        <b>{resultLine(entry)}</b>
                        {r.kind === 'external' ? (
                          <>
                            {' '}
                            <span className="bench-axis-chip">{s.externalLabel}</span>
                          </>
                        ) : null}
                      </Text>
                      {r.kind === 'external' && setSourceText(entry.setId) ? (
                        <Text size="xs" c="dimmed" mt={2}>
                          {s.sourceLabel}: {setSourceText(entry.setId)}
                        </Text>
                      ) : null}
                      {r.kind === 'kite' ? (
                        <Text size="sm" mt={2}>
                          <span className="bench-muted">{s.benchmarkLabel}: </span>
                          {r.overall != null ? (
                            <>
                              <b>
                                {s.totalLabel} {formatPct(r.overall, 1)}
                              </b>
                              {r.overallAxes < AXES.length ? (
                                <span className="bench-muted"> ({s.overallAxes.replace('{n}', String(r.overallAxes))})</span>
                              ) : null}
                              {levelName(r.level, r) ? (
                                <span className="bench-muted">
                                  {' '}
                                  · {levelName(r.level, r)?.vi} · {levelName(r.level, r)?.en}
                                </span>
                              ) : null}
                            </>
                          ) : (
                            <span className="bench-muted">{s.insufficient}</span>
                          )}
                        </Text>
                      ) : null}
                      {r.kind === 'kite' ? (
                        <div className="bench-axes-row">
                          {AXES.map((name) => {
                            const insufficient = axisInsufficient(r, name)
                            return (
                              <span key={name} className="bench-axes-item">
                                <span className="bench-muted">{t(AXIS_LABEL_BY_NAME[name])} </span>
                                {insufficient ? (
                                  <span className="bench-muted">{axisValueLabel(r, name)}</span>
                                ) : (
                                  <b>{axisValueLabel(r, name)}</b>
                                )}
                              </span>
                            )
                          })}
                        </div>
                      ) : null}
                      {entry.note ? (
                        <Text size="xs" c="dimmed" mt={2}>
                          {entry.note}
                        </Text>
                      ) : null}
                    </div>
                  )
                })}
                {/* Ghi chú này chỉ nói về dòng bộ ngoài: chỉ hiện khi lịch
                    sử thật có dòng bộ ngoài, không treo chữ giải thích
                    cho thứ không có trên trang. */}
                {entries.some((entry) => entry.result.kind === 'external') ? (
                  <Text size="xs" c="dimmed" mt="xs">
                    {s.historyExternalNote}
                  </Text>
                ) : null}
              </Stack>
            ) : (
              <Empty>{t('bench.history.empty')}</Empty>
            )}
          </Card>
        </SimpleGrid>
      </div>

      {/* Modal "Thêm bench mới" (demo §8) — nội dung y hệt card inline cũ, chỉ đổi dạng trình bày. */}
      <Modal
        opened={addOpen}
        onClose={() => {
          // Đóng modal giữ nháp form (fix-draft-language): mở lại là còn
          // nguyên; chỉ báo cáo nhập đã xong mới bỏ khi đóng.
          if (addReport) setAddReport(null)
          setAddOpen(false)
        }}
        title={s.addTitle}
        size={535}
        centered
      >
        <Stack gap="sm">
          {!addReport ? (
            <>
              <Text size="sm">
                {s.addIntroPre}
                {addIntroTarget} {s.addIntroPost}
              </Text>
              <TextInput
                label={s.addName}
                data-autofocus
            value={addName}
            onChange={(e) => setAddName(e.currentTarget.value)}
            placeholder={s.addNamePlaceholder}
          />
          <div>
            <Text size="sm" fw={500} mb={4}>
              {s.addMethod} <span style={{ color: '#e03131' }}>*</span>
            </Text>
            <SegmentedControl
              fullWidth
              className="bench-seg"
              value={addMethod}
              onChange={(v) => {
                setAddMethod(v as 'file' | 'url')
                if (urlError) setUrlError('')
              }}
              color="#6c6ce5"
              data={[
                { label: s.addFile, value: 'file' },
                { label: s.addUrl, value: 'url' },
              ]}
            />
          </div>
          {addMethod === 'file' ? (
            <>
              <div
                className="bench-dropzone"
                data-active={dragActive}
                role="button"
                tabIndex={0}
                onClick={() => fileInputRef.current?.click()}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    fileInputRef.current?.click()
                  }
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
                {addFile ? (
                  <Text size="sm">{addFile.name}</Text>
                ) : (
                  <>
                    <Text size="sm" fw={600}>
                      {s.dropLead}
                      <span style={{ color: '#6c6ce5' }}>{s.dropPick}</span>
                    </Text>
                    <Text size="xs" c="dimmed">
                      {s.dropSub}
                    </Text>
                  </>
                )}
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
                  {/* Chỉ nêu phần suy được thật (loại/số task) + ghi chú;
                      chưa suy được thì ghi chú đã nói BE xử lý khi tải
                      lên — không lặp lại cùng một ý ba lần. */}
                  {s.autoDetect}:{' '}
                  {[
                    inferred.kind !== 'unknown' ? (SET_NAME_VI[inferred.kind] ?? inferred.kind) : null,
                    inferred.taskCount != null ? `${inferred.taskCount} ${tasksWord(inferred.taskCount)}` : null,
                    s[inferred.note],
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </Text>
              ) : null}
            </>
          ) : (
            <>
              <TextInput
                label={s.addUrl}
                placeholder="https://github.com/… / https://huggingface.co/…"
                value={addUrl}
                onChange={(e) => {
                  setAddUrl(e.currentTarget.value)
                  if (urlError) setUrlError('')
                }}
                required
                error={urlError || undefined}
              />
              {addBusy ? <Progress size="sm" striped animated value={100} /> : null}
              {addBusy ? (
                <Text size="sm" c="dimmed">
                  {s.downloading}
                </Text>
              ) : null}
            </>
          )}
              {/* Ghi chú tự nhận loại/số task (demo §8): ngay dưới vùng
                  tải file/dán link mà nó nói tới, trước khối khai báo
                  trục. */}
              <Text size="sm" c="dimmed">
                {s.autoNote}
              </Text>
            </>
          ) : null}
          {addReport ? (
            <>
              <Text size="sm" fw={600}>
                {language === 'en'
                  ? `Added ${addReport.name} (${addedSummary(addReport)}).`
                  : `Đã thêm ${addReport.name} (${addedSummary(addReport)}).`}
              </Text>
              {addReport.warnings.length ? (
                <div>
                  <Text size="sm" fw={500}>
                    {s.reportWarnings}
                  </Text>
                  {addReport.warnings.map((warning) => (
                    <Text key={warning} size="sm" c="dimmed" style={{ overflowWrap: 'anywhere' }}>
                      {warning}
                    </Text>
                  ))}
                </div>
              ) : null}
              {addReport.importReport.some(
                (row) => row.axisSource === 'default' || row.axisSource === 'downgraded_no_par' || row.axisSource?.startsWith('override'),
              ) ? (
                <div>
                  <Text size="sm" fw={500}>
                    {s.reportAxes}
                  </Text>
                  {addReport.importReport
                    .filter(
                      (row) =>
                        row.axisSource === 'default' || row.axisSource === 'downgraded_no_par' || row.axisSource?.startsWith('override'),
                    )
                    .map((row) => (
                      <Text key={row.taskId} size="sm" c="dimmed">
                        {row.taskId} — {row.axis ? axisLabel(row.axis) : '—'} ({axisSourceLabel(row.axisSource)})
                      </Text>
                    ))}
                </div>
              ) : null}
              {addReport.skipped.length ? (
                <div>
                  <Text size="sm" fw={500}>
                    {s.reportSkipped}
                  </Text>
                  {addReport.skipped.map((row) => (
                    <Text key={row.taskId} size="sm" c="dimmed" style={{ overflowWrap: 'anywhere' }}>
                      {row.taskId}: {row.reason}
                    </Text>
                  ))}
                </div>
              ) : null}
              <Group justify="flex-end" mt="sm">
                <Button
                  className="bench-accent-btn"
                  color="#6c6ce5"
                  onClick={() => {
                    resetAddForm()
                    setAddOpen(false)
                  }}
                >
                  {s.closeBtn}
                </Button>
              </Group>
            </>
          ) : (
            <>
              <Select
                label={s.axisLabel}
                value={addAxis}
                onChange={(value) => setAddAxis(value ?? '')}
                data={[
                  { value: '', label: s.axisAuto },
                  ...AXES.map((axis) => ({ value: axis, label: axisLabel(axis) })),
                ]}
                allowDeselect={false}
                // Dropdown phải nằm trong DOM của modal (không portal ra body):
                // ở bề rộng điện thoại, dropdown portal bị Floating UI giấu
                // (display:none dù aria-expanded=true) nên chạm vào Select
                // không hiện danh sách trục (UAT V5-6, 390×844).
                comboboxProps={{ withinPortal: false }}
              />
              {addAxis === 'Tốc độ' ? (
                <NumberInput
                  label={s.parLabel}
                  value={addPar}
                  onChange={setAddPar}
                  min={0}
                  required
                  error={axisFieldError() ?? undefined}
                />
              ) : null}
              {addAxis === 'Chi phí' ? (
                <div>
                  <Text size="sm" fw={500} mb={4}>
                    {s.budgetLabel} <span style={{ color: '#e03131' }}>*</span>
                  </Text>
                  <Group grow>
                    <NumberInput label={s.budgetGpu} value={addBudgetGpu} onChange={setAddBudgetGpu} min={0} />
                    <NumberInput label={s.budgetUsd} value={addBudgetUsd} onChange={setAddBudgetUsd} min={0} />
                  </Group>
                  {axisFieldError() ? (
                    <Text size="xs" c="red" mt={4}>
                      {axisFieldError()}
                    </Text>
                  ) : null}
                </div>
              ) : null}
              {addAxis === 'Phân tích' || addAxis === 'Đúng việc' ? (
                <TextInput
                  label={s.expectedFilesLabel}
                  description={s.expectedFilesHint}
                  placeholder={s.expectedFilesPlaceholder}
                  value={addExpectedFiles}
                  onChange={(e) => setAddExpectedFiles(e.currentTarget.value)}
                />
              ) : null}
              {addAxis === 'Trí nhớ' ? (
                <TextInput
                  label={s.lessonRefLabel}
                  description={s.lessonRefHint}
                  placeholder={s.lessonRefPlaceholder}
                  value={addLessonRef}
                  onChange={(e) => setAddLessonRef(e.currentTarget.value)}
                  required
                  error={axisFieldError() ?? undefined}
                />
              ) : null}
              <Group justify="flex-end" mt="sm">
                <Button
                  variant="default"
                  className="bench-cancel-btn"
                  onClick={() => {
                    // Hủy giữ nháp (fix-draft-language): mở lại là còn nguyên.
                    setAddOpen(false)
                  }}
                >
                  {s.addCancel}
                </Button>
                <Button
                  className="bench-accent-btn"
                  color="#6c6ce5"
                  disabled={addBusy || (addMethod === 'file' ? !addFile : !addUrl.trim()) || axisFieldError() != null}
                  title={
                    addBusy
                      ? undefined
                      : axisFieldError()
                        ? (axisFieldError() ?? undefined)
                        : addMethod === 'file'
                          ? !addFile
                            ? s.pickFileFirst
                            : undefined
                          : !addUrl.trim()
                            ? s.pasteUrlFirst
                            : undefined
                  }
                  aria-busy={addBusy}
                  onClick={addMethod === 'file' ? onAddFile : onAddUrl}
                >
                  {addBusy ? s.adding : s.addSubmit}
                </Button>
              </Group>
            </>
          )}
        </Stack>
      </Modal>
    </Page>
  )
}
