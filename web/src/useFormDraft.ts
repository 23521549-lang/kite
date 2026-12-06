// Hook nối form với kho bản nháp (formDraft.ts): seed giá trị đầu từ nháp
// khi mount, ghi nháp khi trường đổi, xóa nháp khi gửi thành công.
//
// Cách dùng trong một form:
//   const { initial, hasDraft, save, clear } = useFormDraft(key, defaults)
//   const [name, setName] = useState(initial.name)
//   useEffect(() => { save({ name, ... }) }, [name, ..., save])
//   // trong đường gửi thành công: clear()
//
// `hasDraft` cho form sửa biết nháp đang thắng giá trị server (bỏ qua
// effect seed từ server); form tạo mới dùng nó để bỏ qua mặc định theo hãng.
import { useCallback, useState } from 'react'
import { formDrafts, seedFromDraft } from './formDraft'

export function useFormDraft<T extends object>(
  key: string,
  defaults: T,
): {
  /** Giá trị đầu đã trộn nháp trên mặc định (ổn định suốt vòng đời mount). */
  initial: T
  /** Có nháp từ lần mở trước không (quyết định trước khi ghi nháp mới). */
  hasDraft: boolean
  /** Ghi snapshot hiện tại làm nháp (gọi trong effect theo trường). */
  save: (snapshot: T) => void
  /** Xóa nháp — chỉ gọi khi gửi thành công. */
  clear: () => void
} {
  const [initial] = useState<T>(() => seedFromDraft(defaults, formDrafts.get<Partial<T>>(key)))
  const [hasDraft] = useState<boolean>(() => formDrafts.has(key))
  const save = useCallback((snapshot: T) => formDrafts.set(key, snapshot), [key])
  const clear = useCallback(() => formDrafts.clear(key), [key])
  return { initial, hasDraft, save, clear }
}
