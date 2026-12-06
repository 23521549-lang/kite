// Static gate for Luật 8 (Pha 4 Usability): the pages fixed by the i18n
// loop-fix lane must not carry hardcoded Vietnamese display strings —
// every visible string goes through the vi/en dictionary (useT/t()) or
// the BE-error translation layer (beError.i18n.ts, which legitimately
// holds Vietnamese patterns and is therefore not scanned here; neither
// is i18n/vi.ts, the dictionary itself).
//
// Run: `node --test web/tests/i18n-hardcoded.test.ts` from the worktree root.
//
// Allowlisted leftovers (each is not display text):
// - Connect.tsx: substring matches against raw BE error text used to
//   branch (isSourcePathError / isPackageSpecError / version field) —
//   these must stay Vietnamese because the BE contract is Vietnamese.
// - Knowledge.tsx: 'Kiến thức' / 'Bài học' are BE tree path identifiers
//   compared/looked up in code; the rendered labels go through t().
// - KnowledgePending.ts: EXPIRED_SEARCH_WORDS is a search-matching
//   keyword set, never rendered; /đ/ is a regex literal.
// - Workers.api.ts: fmtHours picks the unit word by UI language
//   ('giờ' only on the VI branch); the /còn\s*…/ regex parses BE detail
//   text, it is not rendered.
// - Monitor.tsx: FALLBACK_EDGES is a verbatim copy of the BE edge list;
//   edge label/evidence are never rendered (the maps use from/to geometry
//   only). `status === 'lỗi'` branches on the BE doctor status value.
// - Monitor.api.ts: SERVICE_DEFS fallback labels for kaggle-browser /
//   knowledge are overridden by nodeLabel() -> translate(monitor.node.*);
//   doctorStatus(doctor, '…') arguments are BE doctor check names used as
//   lookup keys (rendered via translateCheckName).
// - Overview.tsx: the /chưa|cảnh báo|lỗi|chờ duyệt/ regex classifies BE
//   outcome text to pick a color; it is not rendered.
// - connectLogic.ts / planName.ts: /đ/ /Đ/ regex literals for diacritic
//   folding of slugs.
// - Comments are stripped before scanning.
//
// Reviewed but intentionally NOT scanned (Pha 4 loop-fix, Luật 8):
// - Bench.tsx / Bench.api.ts: own vi/en STR dictionary + bilingual axis
//   map keyed by BE axis names; a line scan cannot tell the VI branch
//   from a leak. EN cleanliness is covered by the live EN page scan.
// - Monitor.i18n.ts: BE-text translation layer (same class as
//   beError.i18n.ts) — legitimately holds Vietnamese patterns.
// - metaLoginLogic.ts: pure logic (imports nothing at runtime); its
//   classifyMetaError substring matches are BE-contract matching, and
//   its message/notice strings are never rendered — WorkerForm
//   recomposes display text from the error kind via t() plus
//   translateBeError(detail).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const FILES = [
  'Settings.tsx',
  'Settings.api.ts',
  'Environments.tsx',
  'Environments.api.ts',
  'Knowledge.tsx',
  'Knowledge.api.ts',
  'KnowledgePending.ts',
  'Connect.tsx',
  'Connect.api.ts',
  'Workers.tsx',
  'WorkerForm.tsx',
  'Workers.api.ts',
  // Pha 4 loop-fix (Luật 8): the Monitor 3D aria-label leak lived in a
  // file this gate did not scan. Every page file that is clean (or
  // clean outside the documented allowlist) is now covered.
  'MonitorMap3D.tsx',
  'MonitorMap.tsx',
  'MonitorMap2D.tsx',
  'MonitorAlerts.tsx',
  'Monitor.tsx',
  'Monitor.api.ts',
  'Browser.tsx',
  'Chat.tsx',
  'Login.tsx',
  'loginMissing.ts',
  'Repos.tsx',
  'TaskDetail.tsx',
  'TaskJournal.tsx',
  'Tasks.tsx',
  'Workspace.tsx',
  'Overview.tsx',
  'useMetaLogin.ts',
  'metaPostLoginLogic.ts',
  'connectLogic.ts',
  'planName.ts',
]

const VN = /[àáâãèéêìíòóôõùúýăđơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i

const ALLOW: [RegExp, string][] = [
  [/\.includes\('[^']*'/, 'BE substring match (branching, not display)'],
  [/'(Kiến thức|Bài học)'/, 'BE tree path identifier (label rendered via t())'],
  [/EXPIRED_SEARCH_WORDS/, 'search-matching keywords (not rendered)'],
  [/\.replace\(\/đ\/g/, 'regex literal for diacritic folding'],
  [/\.replace\(\/Đ\/g/, 'regex literal for diacritic folding'],
  [/\.replace\(\/\[đĐ\]\/g/, 'regex literal for diacritic folding'],
  [/toLocaleString\('vi-VN'.*giờ/, 'fmtHours VI-branch unit word (language-conditional)'],
  [/còn\\s\*\(\[\\d\.,\]\+\)/, 'regex parsing BE detail text (not rendered)'],
  [/^\s*\{ from: '/, 'FALLBACK_EDGES verbatim BE copy (edge label/evidence never rendered)'],
  [/status === 'lỗi'/, 'BE doctor status value (branching, label via t())'],
  [/id: '(kaggle-browser|knowledge)', label:/, 'SERVICE_DEFS fallback label (overridden by nodeLabel -> translate)'],
  [/doctorStatus\(doctor, '/, 'BE doctor check name (lookup key, label via translateCheckName)'],
  [/\/chưa\|cảnh báo\|lỗi\|chờ duyệt\//, 'regex classifying BE outcome text (not rendered)'],
]

function stripComments(src: string): string {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, ' '))
    .replace(/(^|\s)\/\/.*$/gm, '$1')
}

describe('no hardcoded Vietnamese display strings (Luật 8)', () => {
  for (const file of FILES) {
    it(`${file} is clean outside the allowlist`, () => {
      const src = stripComments(readFileSync(new URL(`../src/pages/${file}`, import.meta.url), 'utf-8'))
      const offenders: string[] = []
      src.split('\n').forEach((line, i) => {
        if (!VN.test(line)) return
        if (ALLOW.some(([re]) => re.test(line))) return
        offenders.push(`${file}:${i + 1}: ${line.trim()}`)
      })
      assert.deepEqual(offenders, [], `hardcoded Vietnamese found:\n${offenders.join('\n')}`)
    })
  }
})
