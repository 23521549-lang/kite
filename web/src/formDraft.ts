// Kho bản nháp form (fix-draft-language, Pha 3 Việc 3-B).
//
// Lỗi gốc: đổi ngôn ngữ VI↔EN buộc rời trang form sang Cài đặt; trang form
// bị unmount nên state cục bộ (useState) của form mất hết. Kho này giữ
// snapshot bản nháp theo khóa form ở cấp module — ngoài vòng đời component
// — nên form mount lại (quay về trang, mở lại modal) seed đúng giá trị đã
// nhập dở. Form ghi nháp mỗi lần trường đổi và xóa nháp khi gửi thành công;
// đóng modal/đổi trang không xóa nháp (đường đổi ngôn ngữ phải đóng modal
// mới sang được Cài đặt).
//
// Chỉ giữ trong bộ nhớ của phiên SPA, không ghi web storage: nháp chứa
// API key/PAT/token nên không để secret nằm trong storage của trình duyệt;
// đổi ngôn ngữ không tải lại trang nên bộ nhớ là đủ. Tải lại trang (F5)
// thì nháp mất như mọi form chưa gửi thông thường.
//
// File này không import gì lúc chạy (logic thuần) để test node nạp trực
// tiếp bằng type-stripping, cùng mẫu workerFormValidation.ts. Hook React
// nằm ở useFormDraft.ts.

export type DraftStore = {
  get<T>(key: string): T | undefined
  set(key: string, draft: object): void
  has(key: string): boolean
  clear(key: string): void
}

export function createDraftStore(): DraftStore {
  const drafts = new Map<string, object>()
  return {
    get<T>(key: string): T | undefined {
      return drafts.get(key) as T | undefined
    },
    set(key: string, draft: object): void {
      // Bản sao nông: snapshot là object trạng thái của React (bất biến
      // theo quy ước setState tạo object mới) nhưng sao chép để sửa object
      // gốc bên ngoài không đổi nháp đã lưu. Giá trị lồng nhau (values của
      // WorkerForm, File của Bench) giữ nguyên tham chiếu.
      drafts.set(key, { ...draft })
    },
    has(key: string): boolean {
      return drafts.has(key)
    },
    clear(key: string): void {
      drafts.delete(key)
    },
  }
}

/** Kho dùng chung của phiên: một instance cho mọi form. */
export const formDrafts: DraftStore = createDraftStore()

// --- Khóa nháp theo form -------------------------------------------------
// Mỗi form một khóa riêng để nháp không rò giữa các hãng/worker/môi
// trường/phiên chat; form sửa khóa theo id của thực thể đang sửa.

export function workerDraftKey(mode: 'new' | 'edit', brandOrId: string): string {
  return `worker:${mode}:${brandOrId}`
}

export function envCreateDraftKey(): string {
  return 'env:create'
}

export function envPatDraftKey(envId: string | number): string {
  return `env:pat:${envId}`
}

export function envDescDraftKey(envId: string | number): string {
  return `env:desc:${envId}`
}

export function benchAddDraftKey(): string {
  return 'bench:add'
}

export function taskNewDraftKey(): string {
  return 'task:new'
}

export function chatComposerDraftKey(sessionId: string): string {
  return `chat:composer:${sessionId}`
}

export function knowledgeDraftKey(kind: 'file' | 'lesson', id: string): string {
  return `knowledge:${kind}:${id}`
}

export function connectDraftKey(kind: 'mcp' | 'skill' | 'platform', id: string): string {
  return `connect:${kind}:${id}`
}

export function settingsDraftKey(section: string, id?: string): string {
  return id ? `settings:${section}:${id}` : `settings:${section}`
}

/**
 * Giá trị đầu của form: trường có trong nháp thắng mặc định (mặc định theo
 * hãng hoặc giá trị server), trường thiếu lấy mặc định. Giá trị `undefined`
 * trong nháp coi như chưa khai; `null` là giá trị thật (vd trần đã xóa).
 */
export function seedFromDraft<T extends object>(defaults: T, draft: Partial<T> | undefined): T {
  if (!draft) return defaults
  const seeded: T = { ...defaults }
  for (const key of Object.keys(defaults) as (keyof T)[]) {
    const value = draft[key]
    if (value !== undefined) seeded[key] = value
  }
  return seeded
}
