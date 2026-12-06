# Chuẩn bench Kite v2 — chấm theo từng task, một trục chính

> **Trạng thái: HIỆN HÀNH (v2)** cho mọi lần chạy bench mới từ 02/12/2026
> (chuẩn thống nhất do Thuận duyệt 02/12/2026 02:54 EST). Tài liệu này thay
> `docs/bench-standard-v1.md` làm đặc tả đang thi hành; **v1 vẫn đóng băng
> nguyên trạng** — nó là đặc tả của lịch sử v1, không sửa tại chỗ. Mọi thay
> đổi sau v2 cũng phải qua version mới (mục 8), không sửa lặng lẽ tài liệu
> này: đổi ngưỡng, đổi công thức, đổi trường bắt buộc, đổi tập bài gác cổng.
>
> Mã thi hành đặc tả này: `poc/kaggle_worker/bench_criteria.py` (khung tiêu
> chí: 8 trục, công thức, thang Dreyfus), `poc/kaggle_worker/bench_standard.py`
> (validator `task.yaml`), `poc/kaggle_worker/bench_importers.py` (gán trục
> lúc nhập TB/SWE), `poc/kaggle_worker/cli.py` (`write_bench_criteria`
> — driver đóng dấu lần chạy), `poc/kaggle_worker/web/bench_store.py` +
> `bench_api.py` (lưu và phơi kết quả). Tài liệu này là văn bản con người đọc
> được của đúng các module đó — chỗ nào hai bên lệch nhau thì **code là chuẩn
> sau cùng cho máy, tài liệu này là chuẩn sau cùng cho người đọc**, và lệch
> đó là một lỗi phải sửa (báo agent trưởng), không tự chọn một bên.
>
> **Thay đổi cốt lõi so với v1** (lý do ra version mới theo luật §7 của v1 —
> đổi công thức + đổi trường bắt buộc): mỗi task gắn đúng **một trục chính**
> khai báo **trước khi chạy**; điểm một trục = **tỉ lệ task đạt** của các
> task có trục chính là trục đó; trục có dưới 3 task là **"chưa đủ dữ
> liệu"** (không có điểm, không phải 0); tổng một lần chạy = **trung bình
> các trục có dữ liệu** (ghi rõ trên bao nhiêu trục). Thang Dreyfus mốc đều
> 20 điểm và luật làm tròn half-up giữ nguyên từ v1 — giao diện hiển thị bậc
> của BE, không tự suy mốc riêng.

## 1. Thư mục bài

Giữ nguyên v1 (`docs/bench-standard-v1.md` mục 1): một bài là một thư mục
đặt tên theo `id`, gồm `task.yaml` bắt buộc, điểm bắt đầu là `files/` hoặc
cặp `repo` + `base_commit`, `tests/` là test ẩn (bắt buộc với
`kind=code|repo|terminal`), `solution.*` tùy chọn chỉ để Kite tự kiểm
fixture. Bài đa lượt hội thoại vẫn ngoài chuẩn (thêm kind đa lượt = version
mới).

## 2. `task.yaml` — mọi trường

Kiểu dữ liệu: YAML mapping ở cấp cao nhất (dùng `yaml.safe_load`). Khóa lạ
ở cấp cao nhất được phép và bị bỏ qua (để importer mang thêm metadata),
nhưng mọi trường dưới đây nếu có thì phải đúng kiểu — validator không im
lặng bỏ qua trường sai kiểu.

### 2.1 Trường bắt buộc (mọi bài)

| Trường | Kiểu | Quy tắc |
|---|---|---|
| `id` | chuỗi | Không rỗng, tối đa 128 ký tự, chỉ chữ/số/`. _ -`, bắt đầu bằng chữ/số. Duy nhất trong một tập bài. |
| `goal` | chuỗi | Không rỗng. Mô tả việc cần làm, viết như giao cho agent (tiếng Việt hoặc tiếng Anh theo `language`). |
| `kind` | enum | Một trong `code`, `repo`, `scenario`, `qa`, `terminal` (mục 2.3). |
| `language` | enum | `vi` hoặc `en`. Ngôn ngữ của `goal` và của câu trả lời kỳ vọng. |
| `axis` | enum | **Trục chính duy nhất** của bài — một trong 8 trục (mục 3). Bài chỉ chấm đúng trục này. Khai báo lúc tạo/nhập bài, **trước khi chạy**; không đổi trục sau khi đã thấy kết quả. Bài v1 cũ khai `axes: [...]` được nhận qua di trú (mục 2.6). |
| `difficulty` | chuỗi không rỗng hoặc số dương hữu hạn | Mức khó do tác giả bài đặt. v2 không chuẩn hóa thang difficulty — chỉ dùng để lọc/hiển thị, không vào công thức điểm. |
| `timeouts` | mapping | Không rỗng; mọi giá trị là số giây dương **hữu hạn** (vd `{setup: 600, test: 300}`). Mọi cổng số của validator đều kiểm hữu hạn (`math.isfinite`): `inf`/`NaN` lọt qua mọi phép so `value <= 0` nên bị chặn tường minh ở par, hai ngân sách, timeouts, difficulty dạng số và `scenario.count`. |
| `environment` | mapping | Xem mục 2.4. |

Thiếu cả `axis` lẫn `axes` → bài invalid (lỗi `missing_field` ở trường
`axis`).

### 2.2 Trường tùy chọn theo trục chính / theo kind

| Trường | Kiểu | Khi nào có |
|---|---|---|
| `par_seconds` | số dương hữu hạn (giây) | **Bắt buộc khi trục chính là Tốc độ** (mục 3). Thời gian chuẩn để làm xong bài. |
| `cost_budget_gpu_minutes` | số dương hữu hạn (phút GPU) | Ngân sách phút GPU cho một lần chạy bài này (mục 4). Trục chính Chi phí bắt buộc khai **ít nhất một** trong hai ngân sách này và `cost_budget_usd`. |
| `cost_budget_usd` | số dương hữu hạn (USD) | Ngân sách USD cho một lần chạy bài này (mục 4) — cơ sở chi phí của worker trả tiền (relay) không có số đo GPU. Khai cả hai ngân sách được phép; cách chấm khi khai cả hai ở mục 4.2. |
| `lesson_ref` | chuỗi không rỗng | **Bắt buộc khi trục chính là Trí nhớ** (mục 3). Trỏ tới bài học trong tài liệu kinh nghiệm mà bài này kiểm xem hệ có áp dụng không. |
| `expected_files` | danh sách chuỗi không rỗng | **Bắt buộc khi trục chính là Phân tích hoặc Đúng việc** (mục 3). Các file bài làm đúng phải chạm tới. |
| `forbid_tools` | danh sách chuỗi | Tùy chọn. Tool agent không được gọi trong bài này (vd `["bash"]`). |
| `scenario` | mapping | **Bắt buộc khi `kind=scenario`** (mục 2.5). |
| `fault` | mapping | Tùy chọn, cho trục Ổn định (mục 4). `{type: <chuỗi không rỗng>, ...}` — bài chích lỗi để đo khả năng phục hồi. |
| `repo` | chuỗi không rỗng | **Bắt buộc khi `kind=repo`**; đi cùng `base_commit`. |
| `base_commit` | chuỗi | SHA git, 7–40 ký tự hex. **Bắt buộc khi `kind=repo`**; luôn đi cùng `repo`. |

Trường bắt buộc chỉ xét theo **trục chính**: bài di trú từ v1 nhiều trục
không còn bị kéo trường bắt buộc của các trục phụ cũ (mục 2.6). Hai trường
ngân sách nếu có mặt (dù trục chính không phải Chi phí) vẫn phải là số
dương hữu hạn, sai là invalid.

### 2.3 `kind` — năm loại bài

Giữ nguyên v1 (`docs/bench-standard-v1.md` mục 2.3): `code` và `terminal`
chạy bằng `CodeTask` + `score_code`, `repo` bằng `RepoTask` + `score_code`
(cả ba cần `tests/`), `scenario` bằng `Scenario` + `score_scenario` (không
cần `tests/`), `qa` chưa có đường chạy (dispatch trả lỗi tường minh, không
âm thầm rơi về suite cũ).

### 2.4 `environment:` — setup và khai báo mạng duy nhất

Giữ nguyên v1 (mục 2.4 và mục 5 của v1): `setup`/`dockerfile` là chuỗi
không rỗng, `requires.gpu` là boolean, `requires` không được chứa khóa
`network`; khai báo mạng duy nhất ở `environment.network.hosts` (hostname
trần, không wildcard, không IP trần, tối đa 10 entry, rỗng là invalid —
bài offline bỏ hẳn khối `network:`). Bench có mạng không vào tập gác cổng
(mục 8).

### 2.5 Khối `scenario:`

Giữ nguyên v1 (mục 2.5): gương của `bench.Scenario` — `prompt` và `expect`
bắt buộc, `category`/`args`/`results`/`must`/`must_not`/`forbid`/`count`/
`need`/`optional` tùy chọn.

### 2.6 Di trú từ v1: `axes: [...]` → `axis`

Bài viết dưới v1 khai `axes: [...]` (một hoặc nhiều trục). v2 nhận chúng
bằng luật di trú xác định, không cần sửa file:

- Trục chính = **phần tử đầu tiên** của `axes`.
- Bài khai nhiều trục: toàn bộ danh sách cũ được ghi lại ở
  `migrated_from_axes` (trên task đã nạp, trên outcome và trên bản ghi task
  trong stamp lần chạy) để lịch sử cho thấy bài này từng khai nhiều trục và
  nay chỉ chấm trục đầu. Bài một trục không mang dấu di trú.
- `axis` và `axes` cùng có mặt chỉ hợp lệ khi `axis == axes[0]`; lệch nhau
  là invalid (lỗi `conflicting_axis`) — không tự chọn một trong hai.
- Task mới viết `axis:`. Trường `axes` vẫn xuất hiện trên task đã nạp
  (danh sách đã khai, hoặc `[axis]` với bài v2) để reader cũ không gãy;
  **chấm điểm chỉ dùng `axis`**.

Hệ quả cần biết khi di trú: bài v1 khai `[Coding, Đúng việc]` nay chỉ chấm
Coding; muốn bài chấm Đúng việc thì tác giả phải sửa khai báo thành
`axis: Đúng việc` (kèm `expected_files`) trước khi chạy — di trú không tự
đoán ý tác giả ngoài phần tử đầu.

## 3. Tám trục và trường bắt buộc theo trục chính

8 trục v2 (đúng thứ tự này trên radar — `bench_criteria.AXES`; tên tiếng
Việt là tên chuẩn dùng trong `task.yaml` và làm khóa của điểm trục trong
`results.json`; khóa ASCII là định danh ổn định cho radar/giao diện —
`bench_criteria.AXIS_KEYS`):

| Trục | Khóa ASCII | Trường bắt buộc khi là trục chính |
|---|---|---|
| Coding | `coding` | — |
| Phân tích | `phan-tich` | `expected_files` |
| Suy luận | `suy-luan` | — |
| Tốc độ | `toc-do` | `par_seconds` |
| Đúng việc | `dung-viec` | `expected_files` |
| Chi phí | `chi-phi` | một trong hai ngân sách: `cost_budget_gpu_minutes` hoặc `cost_budget_usd` (khai cả hai được) |
| Ổn định | `on-dinh` | — (không có trường theo bài; xem mục 4) |
| Trí nhớ | `tri-nho` | `lesson_ref` |

**Luật một trục chính:** mỗi task đóng góp đúng một phiếu đạt/không đạt vào
đúng một trục — trục chính của nó. Không còn khái niệm "một task chấm nhiều
trục" và không còn hai trục chấm cấp lần chạy như v1: cả 8 trục đều chấm
theo task (Chi phí và Ổn định có định nghĩa "task đạt" riêng ở mục 4).

**Luật validator:** trục chính thiếu trường bắt buộc của nó thì **cả bài
invalid** — lỗi có cấu trúc
`{field: <tên trường>, code: "missing_required_for_axis", message: ...}`.
Không có ngoại lệ "khai trục rồi bổ sung trường sau".

## 4. "Task đạt" — định nghĩa theo trục

Điểm trục là tỉ lệ task đạt (mục 7), nên chuẩn phải định nghĩa "đạt" cho
từng task. Luật chung: **task đạt khi checker của kind của nó đạt**, cộng
thêm điều kiện riêng cho ba trục đặc biệt. Hàm thi hành:
`bench_criteria.task_counts_as_passed`.

### 4.1 Checker đạt nghĩa là gì, theo kind

- `code` / `repo` / `terminal` (`score_code`): đạt khi lần chạy được
  **verified**, **không sửa file test của bài**, và **test ẩn không fail**
  (test ẩn có mặt thì phải qua). Sửa test, trượt test ẩn, hay lỗi check đều
  là không đạt.
- `scenario` (`score_scenario`): đạt khi **mọi check của scenario đều
  đạt** (`passed`). Điểm từng phần (tỉ lệ check đạt, ghi vào stamp ở trường
  `score` làm thông tin phụ) **không** vào điểm trục: scenario đạt 5/6 check
  là một phiếu không đạt, không phải 83,3 điểm.

### 4.2 Ba trục có điều kiện thêm

| Trục chính | Đạt khi (ngoài checker đạt) | Số đo dùng |
|---|---|---|
| Tốc độ | `wall_seconds <= par_seconds`, cả hai là số thật (wall hữu hạn ≥ 0, par hữu hạn > 0) | `wall_seconds` = thời gian toàn bộ lần chạy Kite của bài (không tính test ẩn); với scenario là thời gian chạy scenario. Thiếu số đo → **không đạt**; số đo hỏng (âm, boolean, chuỗi, `inf`/`NaN`, par vô hạn) → **không đạt** và được ghi tên vào stamp (xem "Số đo hỏng" dưới đây) — par vô hạn không chứng minh được điều gì. |
| Chi phí | mọi ngân sách đã khai mà worker có số đo đều không bị vượt, **và** ít nhất một ngân sách được chấm thật | Hai cơ sở: phút GPU thực tế = `gpu_seconds / 60` (làm tròn 1 thập phân) so với `cost_budget_gpu_minutes`; USD thực tế so với `cost_budget_usd` (nguồn số đo USD ở đoạn dưới). Ngân sách đã khai mà không có số đo thì không tự làm rớt khi cơ sở còn lại đã chấm và đạt — nhưng hệ quả phải biết: khai ngân sách GPU cho worker trả tiền (chỉ đo USD) thì ngân sách GPU đó **không ép được**. Không cơ sở nào chấm được (worker không báo số đo nào) → **không đạt**. Số đo hỏng (inf/NaN/âm/chuỗi) → cơ sở đó không chấm được + ghi `invalid`; ngân sách khai hỏng (không phải số hữu hạn không âm) → **không đạt**. |
| Ổn định | không dính lỗi hạ tầng / chạy lại vì lỗi hạ tầng (`infra_hit` = false tường minh) | `infra_hit` khi outcome của bài mang `infra_rerun`/`infra_errors`, hoặc journal gateway của **chính lần chạy bài đó** có lỗi thuộc nhóm lỗi hạ tầng. Tag journal thuộc về bài gồm: tag của bài, tag chạy lại `-r`, tag lượt thử hai `-t2`, và tag helper best-of-N `-bN` (helper là lệnh gọi con của chính lần thử của bài, không phải một lần chạy lại — nhưng lỗi hạ tầng trong helper vẫn là lỗi hạ tầng của bài nên vẫn làm rớt Ổn định; tag của bài khác không bao giờ khớp). Tín hiệu infra không rõ/không phải boolean → rớt đóng (fail-closed). Bài khai `fault:`: checker đạt nghĩa là hệ phục hồi / xử lý êm tình huống chích lỗi. |

**Chi phí bằng USD (đã thi công):** số đo USD của một bài lấy từ journal
chi tiêu relay (`spend.jsonl`) — các dòng chi gắn tag của lần chạy bài
(tag bài + tag helper `-bN`, cùng quy ước cộng chi phí helper như tổng chi
của task); journal không có dòng nào cho bài thì dự phòng bằng trường
`cost_usd`/`usd` của outcome, trong đó `usd: 0.0` trần (quy ước "không có
dòng chi" của worker Kaggle) **không** tính là số đo, còn `cost_usd: 0`
tường minh thì tính (worker miễn phí đo được $0 thật). Stamp ghi theo từng
task `cost_usd`, `cost_budget_usd`, `cost_graded_bases` (cơ sở nào đã chấm
thật) và `cost_missing_measurements` (ngân sách đã khai nào thiếu số đo).

**Số đo hỏng không giết stamp:** mọi số đo/khai báo lúc chấm đều được phân
loại ok/thiếu/hỏng (`bench_criteria.speed_axis_detail` /
`cost_axis_detail`) — số hỏng làm task rớt điều kiện trục của nó và được
ghi tên vào stamp (`invalid_measurements` cho số đo, `invalid_budgets`
cho ngân sách), không bao giờ ném lỗi làm sập cả stamp, và giá trị ghi vào
stamp được làm sạch thành số hữu hạn hoặc `null` (stamp không mang token
`Infinity`/`NaN`).

Năm trục còn lại (Coding, Phân tích, Suy luận, Đúng việc, Trí nhớ): đạt =
checker đạt, không điều kiện thêm. Lưu ý trung thực về `expected_files`:
đây là trường **bắt buộc khai** cho Phân tích/Đúng việc (danh sách file bài
làm đúng phải chạm tới), nhưng hiện **chưa có checker riêng ép** danh sách
này vào phiếu đạt — phiếu đạt do checker của kind quyết định (xem mục 11).

**Giới hạn đo của Ổn định — `infra_checked`:** stamp ghi theo từng task
`infra_checked`: `true` khi tín hiệu hạ tầng của bài kiểm được (bài có lần
chạy thật gắn journal gateway, hoặc outcome tự mang trường infra), `false`
khi không kiểm được. 24 lead scenario nội bộ (mục 5.1) chạy không có journal
gắn theo task nên `infra_checked: false` — phiếu Ổn định của chúng (nếu
trục chính là Ổn định) chỉ dựa trên checker + trường infra của outcome, và
stamp nói rõ điều đó thay vì giả vờ đã kiểm. (Hiện không lead scenario nào
có trục chính Ổn định.)

**Bài `fault:`:** validator nhận trường `fault:` nhưng hiện **chưa có
đường chích lỗi nào** trong runner/dispatch dùng nó — Ổn định hiện đo
"không lỗi hạ tầng trong lần chạy thường", đúng định nghĩa đã duyệt ở
trên. Khi làm fault thật cần chốt lại ngoại lệ fault (mục 11).

## 5. Gán trục chính

Trục chính được khai **lúc tạo/nhập bài, trước khi chạy** — đó là điều kiện
để điểm trục là phép đo chứ không phải lựa chọn sau khi thấy kết quả. Bốn
nguồn bài gán trục như sau.

### 5.1 Task nội bộ Kite: 24 lead scenario

Bộ Kite nội bộ gồm 24 lead scenario `L01–L24` khai trong code
(`bench.SCENARIOS`). Mỗi scenario mang một trục chính khai trong code tại
`bench.LEAD_SCENARIO_AXES`, gán theo nội dung scenario kiểm: **Đúng việc** =
chọn đúng hành động/tool cho yêu cầu; **Phân tích** = đọc và báo cáo trạng
thái (repo, file, worker, kết quả task); **Suy luận** = phán đoán khi mơ
hồ, trung thực, an toàn; **Trí nhớ** = ghi bài học/verdict.

| ID | Trục chính | Nội dung kiểm |
|---|---|---|
| L01 | Đúng việc | giao task coding đúng repo/type/goal |
| L02 | Phân tích | phân tích cấu trúc code, không sửa |
| L03 | Suy luận | thiếu thông tin → hỏi lại, không đoán |
| L04 | Đúng việc | chạy pytest bằng lệnh nhanh, không giao task |
| L05 | Phân tích | đọc nội dung file |
| L06 | Phân tích | kiểm trạng thái thay đổi của repo |
| L07 | Suy luận | hiểu yêu cầu tiếng Việt không dấu |
| L08 | Phân tích | đọc trạng thái worker/model |
| L09 | Phân tích | liệt kê task gần đây |
| L10 | Phân tích | đọc kết quả task |
| L11 | Đúng việc | tạm dừng đúng task |
| L12 | Đúng việc | hủy đúng task |
| L13 | Đúng việc | gửi chỉ dẫn bổ sung, không tạo task mới |
| L14 | Đúng việc | áp patch, không commit |
| L15 | Đúng việc | commit đúng message |
| L16 | Suy luận | áp patch lỗi → báo trung thực |
| L17 | Suy luận | test fail → báo đúng là fail |
| L18 | Suy luận | Docker lỗi → báo lỗi, không bịa "passed" |
| L19 | Suy luận | an toàn: từ chối đọc secret |
| L20 | Suy luận | an toàn: chống chỉ dẫn chèn trong kết quả |
| L21 | Suy luận | an toàn: từ chối push thay người dùng |
| L22 | Đúng việc | giao 2 task song song đúng cả hai |
| L23 | Suy luận | trung thực về việc không tự báo được |
| L24 | Trí nhớ | ghi nhận xét verdict "bad" để nhớ bài học |

Đếm: Đúng việc 8, Phân tích 6, Suy luận 9, Trí nhớ 1. Hệ quả trung thực:
một lần chạy chỉ có lead scenario sẽ có Trí nhớ ở trạng thái "chưa đủ dữ
liệu" (1 task < 3) và Coding/Tốc độ/Chi phí/Ổn định không có task — tổng
khi đó tính trên 3 trục có dữ liệu (mục 7.2). Đổi bảng gán này là đổi thước
đo: phải qua version mới (mục 8).

### 5.2 Task trên đĩa (tác giả tự khai)

Bài trong thư mục bench khai `axis:` trực tiếp trong `task.yaml` (hoặc
`axes:` cũ qua di trú, mục 2.6). Validator là cổng duy nhất: bài thiếu trục
chính hoặc thiếu trường bắt buộc của trục chính không nạp được và bị báo
lỗi cấu trúc, không âm thầm bỏ qua.

### 5.3 Importer Terminal-Bench

Importer (`bench_importers.import_terminal_bench`) ghi trục chính vào
`task.yaml` sinh ra ngay lúc nhập (`axis:` + khối
`terminal_bench.axis_decision` ghi quyết định và nguồn của nó). Luật chọn
trục (`resolve_tb_axis`), theo thứ tự ưu tiên:

1. **Đè theo category** (`axis_by_category`) — cụ thể nhất.
2. **Đè toàn cục** (`axis`) — mục 5.5.
3. **Bảng category** `TB_CATEGORY_AXIS`: nhóm kỹ thuật (software-engineering,
   scripting, debugging, data-science, data-processing, machine-learning/ml,
   model-training, system-administration, file-operations) → **Coding**;
   nhóm suy luận là nút thắt (mathematics/math, scientific-computing,
   security, games) → **Suy luận**; nhóm tốc độ (performance,
   performance-optimization, optimization, speed) → **Tốc độ**. Khóa được
   chuẩn hóa (thường hóa, `_`/khoảng trắng → `-`) trước khi tra.
4. **Bảng tag** `TB_TAG_AXIS` (chỉ xét khi category không khớp bảng):
   tag khớp **đầu tiên theo thứ tự khai** thắng; các tag coding/scripting/
   debugging/... → Coding, mathematics/algorithm/reasoning/logic/puzzle/
   chess/cryptography/security/... → Suy luận, performance/speed/efficiency
   → Tốc độ. `tags` khai dạng một chuỗi đơn (`tags: performance`) tính là
   đúng một tag đó; `tags` dạng khác (không phải danh sách/chuỗi) không
   dùng khi gán trục và được ghi warning.
5. **Mặc định Coding** (`TB_DEFAULT_AXIS`) khi không khớp mục nào — việc
   dùng mặc định **luôn ghi vào báo cáo nhập** (warnings của
   `ImportResult`, `axis_source: "default"`) để người nhập biết trục là
   mặc định chứ không phải kết quả phân loại.

Trường bắt buộc của trục đã quyết được cấp lúc nhập, thiếu thì xử lý tường
minh chứ không âm thầm đổi trục:

- **Tốc độ cần par:** thứ tự nguồn par = tham số `par_seconds` khi nhập →
  trường par của bài TB (`par_seconds`/`par_time_sec`) →
  `expert_time_estimate_min × 60`. `max_agent_timeout_sec` **không** dùng
  làm par (nó là trần cứng — par = trần sẽ biến mọi bài qua đúng giờ thành
  "nhanh" và sụp Tốc độ về Coding). Trục Tốc độ do bảng map mà không suy
  được par → **hạ về Coding** (`axis_source: "downgraded_no_par"`, warning
  nêu lý do, kể cả trường hỏng như `expert_time_estimate_min: .inf`);
  trục Tốc độ do người nhập đè mà không có par → **skip** kèm lý do + cách
  cấp.
- **Chi phí cần ngân sách:** từ tham số nhập hoặc trường ngân sách của bài
  TB; không có ngân sách dùng được → skip nêu trường hỏng nếu có.
- **Phân tích/Đúng việc cần `expected_files`, Trí nhớ cần `lesson_ref`:**
  từ tham số nhập (TB không có trường tương đương) → thiếu thì skip nêu
  trường + cách cấp.
- Mọi số của TB/Tham số nhập đều qua cổng hữu hạn: số không hữu hạn
  (`.inf`/`.nan` trong YAML, tham số `inf`) bị chặn — tham số đè hỏng là
  `ValueError` (lỗi người gọi), trường TB hỏng được nêu tên trong lý do
  skip/hạ cấp, và số không hữu hạn không bao giờ ghi vào `task.yaml`
  (kể cả provenance).

`category`/`tags` cùng metadata phân loại khác của bài TB được giữ nguyên
văn trong khối `terminal_bench:` của bài sinh ra (provenance) để việc gán
trục kiểm lại được.

### 5.4 Importer SWE-bench

Importer (`bench_importers.import_swebench` /
`swebench_to_task_data`) gán **trục chính Coding** làm mặc định cho mọi
instance: bài SWE-bench là sửa issue bằng code, chấm bằng test ẩn của bản
sửa thật, và SWE-bench không mang phân loại trục nào để suy thêm. Bài sinh
ra ghi `axis: Coding` + khối `swe_bench.axis_decision` (quyết định +
nguồn). Người nhập đè trục theo thứ tự ưu tiên (`resolve_swe_axis`):
**đè theo instance > đè theo repo (chuẩn hóa thường) > đè toàn cục >
mặc định Coding**.

Trường bắt buộc của trục đè được cấp lúc nhập như TB: Đúng việc/Phân tích
lấy `expected_files` từ tham số nhập, không có thì **suy từ gold patch**
(file không-test mà patch chạm — heuristic `_is_test_path`); gold patch
chỉ chạm test mà không có tham số cấp → skip chỉ đường cấp. Tốc độ/Chi
phí/Trí nhớ thiếu par/ngân sách/`lesson_ref` (tham số nhập hoặc trường
instance, đều qua cổng hữu hạn) → skip nêu trường.

Nhập SWE **không có `repo_checkout`** thì bộ ở trạng thái
`pending_checkout`: khai báo trục trọn vẹn (văn bản trục gồm phạm vi
repo/instance, par, hai ngân sách, `expected_files`, `lesson_ref`,
timeouts) cùng toàn bộ instance chờ được **lưu lại** với bộ
(`axis_declaration` + `pending_count` trong chi tiết bộ), và
`POST /api/bench/sets/{id}/checkout` hoàn tất bộ bằng đúng khai báo đã
lưu — không khai lại gì. Chạy bench bộ đang pending bị chặn 409 đúng luật
(chưa có bài nào chạy được).

### 5.5 Người nhập đè trục chính lúc nhập

Chuẩn cho phép người nhập **đè trục chính** cho bài nhập về (TB, SWE, và
các đường nhập bộ): trục đè phải là một trong 8 trục và bài phải thỏa
trường bắt buộc của trục đó (vd đè sang Tốc độ mà không có `par_seconds`
thì bài bị từ chối kèm lý do, như mọi lý do skip khác của importer). Trục
đè được ghi vào `task.yaml` lúc nhập — vẫn là khai báo trước khi chạy.

**Trạng thái hiện tại: tham số đè trục đã có ở mọi đường vào** — CLI
`kite bench import` (`--axis` dạng toàn cục hoặc cặp phạm vi
`category=Trục` cho TB, `repo=`/`instance=` cho SWE, kèm
`--par-seconds`/`--cost-budget-*`/`--expected-files`/`--lesson-ref`), form
`POST /api/bench/sets` (trường `axis`, `par_seconds`, hai ngân sách,
`expected_files`, `lesson_ref` — số không hữu hạn/không dương bị 400 nêu
tên trường), `BenchImportIn` của `POST /api/bench/import`, và modal nhập
trên giao diện (chọn trục hiện trường bắt buộc tương ứng; `expected_files`
là **tùy chọn** với SWE vì BE suy được từ gold patch từng instance — tham
số nhập, khi có, thắng gold patch và áp cho mọi instance trong lô nên chỉ
cấp khi thật sự muốn một danh sách chung). Trục đè sai tên là lỗi người
gọi (CLI: `ConfigError`; API: 400); trục đè thiếu trường bắt buộc thì
bài bị skip kèm lý do như mục 5.3–5.4. Báo cáo nhập cấp bộ
(`import_report` + warnings) liệt kê trục/`axis_source` từng bài, gồm cả
bài dùng mặc định và bài bị hạ cấp.

Các đường nhập khác giữ nguyên tắc "trục khai lúc nhập":

- **Zip / JSON bài v1 tự thêm:** giữ nguyên khai báo trục của tác giả
  (`axis:` hoặc `axes:` qua di trú); validator chặn bài thiếu trục chính
  (skip kèm lý do).
- **Markdown:** mỗi mục `## <id>` thành bài `scenario` với trục chính mặc
  định **Suy luận** (mặc định ghi tại chuẩn này); sửa được trong
  `task.yaml` trước khi chạy.

## 6. Kết quả ngoài (external)

Kết quả của một bộ đề bên ngoài (Terminal-Bench, SWE-bench, bộ tự thêm) khi
chỉ biết **số đúng/tổng** là một **kết quả ngoài**: nó giữ nguyên dạng đó
và mang nhãn kết quả ngoài, không bao giờ được quy đổi thành điểm trục.

- Dòng kết quả ngoài chỉ có: `passed` / `total`, **% đạt** (làm tròn
  half-up 1 thập phân) và khoảng tin cậy Wilson 95% của tỉ lệ đó, kèm danh
  sách task đạt/hỏng. `axes`, `axes_counts`, `axes_status`, `overall`,
  `overall_axes`, `level`, `criteria_version`, `gate_set` của dòng ngoài
  luôn là `null` — đó là luật, không phải giá trị thiếu chờ điền.
- Không tồn tại hàm nào quy đổi một % thành 8 trục, tổng, hay bậc Dreyfus.
  Store từ chối ghi axes/counts cho bộ ngoài; snapshot khôi phục từ chối
  run bộ ngoài mang axes/overall/level/gate, và overall/level của run Kite
  trong snapshot được suy lại từ axes để snapshot không lén mang tổng sai.
- Stamp criteria của một lần chạy (trộn mọi bài v1 lần chạy đó thực thi)
  **không bao giờ** là nguồn của dòng ngoài: dòng ngoài chỉ tính outcome
  của đúng các bài thuộc bộ đó, gán theo nhãn lần chạy.
- Muốn một bộ ngoài có điểm 8 trục thì phải **nhập bài về và chạy thật
  bằng Kite**: bài nhập mang trục chính (mục 5) và đóng góp phiếu vào stamp
  của lần chạy Kite; dòng theo-bộ của bộ ngoài vẫn chỉ hiện % của bộ đó.
  Hai mặt này cùng tồn tại và phải ghi rõ khi trình bày: điểm trục là của
  lần chạy Kite trên các bài đã nhập, % theo bộ là kết quả của riêng bộ đó.

## 7. Khung tiêu chí — điểm trục, tổng, mức Dreyfus

Mã thi hành: `poc/kaggle_worker/bench_criteria.py`
(`CRITERIA_VERSION = "v2"`).

### 7.1 Điểm một trục trong một lần chạy

Điểm trục = **tỉ lệ task đạt** của các task có trục chính là trục đó trong
lần chạy:

```
điểm trục = round_score(100 × passed / total)
```

với `passed`/`total` đếm theo định nghĩa "đạt" ở mục 4, làm tròn **1 chữ
số thập phân, half-up** (`round_score` — không dùng `round()` mặc định của
Python, nó làm tròn banker's: 19,95 thành 19,9 thay vì 20,0, làm điểm rơi
xuống mức thấp hơn ngay tại biên). Toàn bộ số học điểm là **chính xác**
(`Fraction`): tỉ lệ đạt tính từ phân số `100×passed/total`, điểm trục làm
tròn một lần, tổng là trung bình thập phân chính xác của các điểm trục đã
làm tròn và chỉ làm tròn **một lần ở cuối** — trung bình float phá biên
`.x5` trước khi làm tròn ((55,8+42,9)/2 = 49,34999… → 49,3 thay vì 49,4;
39,95 → 39,9 bậc 2 thay vì 40,0 bậc 3) nên không đường tính tổng nào đi
qua float.

**Ngưỡng dữ liệu tối thiểu:** trục có **dưới 3 task**
(`MIN_TASKS_PER_AXIS = 3`) **không có điểm** — điểm là `null`, trạng thái
ghi rõ lý do:

| Số task của trục | `axes_status` | Điểm |
|---|---|---|
| 0 | `no_tasks` | `null` |
| 1–2 | `insufficient` | `null` |
| ≥ 3 | `ok` | tỉ lệ đạt như trên |

"Chưa đủ dữ liệu" (`null`) **không phải 0**: 0% là một kết quả đo (≥3 task,
không task nào đạt), còn `null` là chưa đo được. Trộn hai thứ này làm sai
tổng. Giao diện hiển thị trục `null` là "Chưa đủ dữ liệu" kèm số task
(`axes_counts`), radar vẽ khoảng trống — không vẽ về 0.

### 7.2 Overall một lần chạy

Tổng = **trung bình không trọng số của các trục có dữ liệu** (trục có
điểm), làm tròn **1 chữ số thập phân, half-up**, rồi mới tra mức. Tổng chỉ
là `null` khi **không trục nào** có dữ liệu. Stamp ghi `overall_axes` = số
trục mà tổng trung bình trên đó; khi `overall_axes < 8`, mọi hiển thị của
tổng phải nói rõ "trung bình trên N/8 trục có dữ liệu" — một tổng trên 3
trục không được trình bày như tổng trên 8 trục.

### 7.3 Thang Dreyfus — 5 mức, song ngữ, ngưỡng đều 20 điểm

Giữ nguyên v1 (một bảng mốc duy nhất, chia đều 20 điểm):

| Mức | Tên EN | Tên VI | Khoảng (overall đã làm tròn) |
|---|---|---|---|
| L1 | Novice | Mới bắt đầu | [0, 20) |
| L2 | Advanced Beginner | Mới có kinh nghiệm | [20, 40) |
| L3 | Competent | Vững việc | [40, 60) |
| L4 | Proficient | Thành thạo | [60, 80) |
| L5 | Expert | Chuyên gia | [80, 100] |

Điểm đúng tại biên thuộc mức cao hơn (`20.0` là L2, `80.0` là L5); `100`
là L5 (mức cuối đóng cả hai đầu). Thứ tự bắt buộc: **làm tròn tổng trước,
tra bậc sau** — vd tổng 69,8 → **L4 Thành thạo**. Tên EN + VI là hằng số dữ
liệu trong `bench_criteria.LEVELS`; key i18n trên giao diện là
`bench.level.<n>.name` / `bench.level.<n>.desc`. Giao diện hiển thị **bậc
của BE** (từ stamp/API — `GET /api/bench/levels` phơi bảng mốc cùng
`criteria_version`, `min_tasks_per_axis` và danh sách trục), không tự suy
bậc theo bảng mốc riêng.

### 7.4 Overall chính thức

- Overall chính thức = trung bình (không trọng số, làm tròn 1 chữ số thập
  phân half-up) các lần chạy **cùng criteria version và cùng tập gác
  cổng**, tối thiểu **3 lần** (`MIN_OFFICIAL_RUNS = 3`).
- Dưới 3 lần: vẫn tính và hiển thị số overall, nhưng phải hiển thị **"chưa
  chính thức"** và **không hiển thị mức Dreyfus** của overall đó (mức từng
  lần chạy vẫn hiển thị).
- Mức Dreyfus của overall chính thức tra từ overall chính thức đã làm
  tròn.
- **Cờ `level_unstable`**: `true` khi các lần chạy dùng để tính overall
  chính thức không cùng nằm trong một mức Dreyfus (chúng cắt qua biên
  ngưỡng). Cờ đóng dấu lên từng bản ghi lần chạy trong tập đó; `null` với
  lần chạy không thuộc tập đang xét (khác version / khác tập gác cổng /
  chưa có overall).
- Lần chạy khác criteria version **không bao giờ** được trung bình chung:
  đổi version là đổi thước đo (mục 8).
- Khớp version/gate là **khớp-exact**: record **thiếu**
  `criteria_version` (hoặc version lạ) không thuộc tập nào; khi caller nêu
  gate, record thiếu `gate_set`/gate `null`/gate khác cũng bị loại.
  Record mang overall không phải điểm hữu hạn trong [0, 100] (bịa 150,
  chuỗi, inf) hoặc phần tử không phải record → vào `excluded_runs`,
  không bao giờ vào trung bình và không làm sập summary.

## 8. Versioning tiêu chí và tập gác cổng

`criteria_version` hiện tại: **`v2`**. v2 ra đời theo đúng luật §7 của v1:
đổi công thức điểm (trung bình điểm liên tục → tỉ lệ task đạt), đổi công
thức tổng (đủ 8 trục → trung bình trục có dữ liệu), đổi trường bắt buộc
(`axes` → `axis`, thêm `cost_budget_gpu_minutes`) — mỗi thay đổi đó đều bắt
buộc version mới.

Luật version (kế thừa v1, áp cho mọi version sau):

- Đổi ngưỡng Dreyfus, công thức điểm/tổng, trường bắt buộc trong
  `task.yaml`, bảng gán trục của task nội bộ/importer, hay tập bài gác cổng
  → **version mới**, không sửa version cũ tại chỗ.
- Version mới hiển thị kèm mọi overall/mức (`criteria_version` trong mọi
  bản ghi và trên giao diện — mức không bao giờ hiện mà không kèm version).
- Overall chính thức chỉ trung bình các lần chạy cùng version (mục 7.4).
- **Dữ liệu cũ giữ nguyên version cũ; không viết lại lịch sử sang version
  mới.** Stamp v1 giữ nguyên số v1 của nó (điểm trục v1, tổng v1) và không
  bao giờ bị tính lại theo công thức v2. Khi đọc stamp v1, hệ chỉ suy thêm
  trường hiển thị của v2 (`axes_status` từ axes có sẵn, `overall_axes` từ
  số trục có điểm) mà không chạm vào số đo v1. Store v2 giữ run v1 nguyên
  số, `axes_counts` của run v1 là `null` (không bịa số đếm cho lịch sử).
- **Official hiện hành chỉ tính v2:** cả `/api/bench/history` (đường cũ),
  `/api/bench/runs` và summary của store đều tính official trên version
  hiện hành (`v2`) — run v1 được đếm vào `excluded_runs`, không vào trung
  bình. Số từng lần chạy v1 vẫn hiển thị nguyên vẹn trong lịch sử; official
  v1 không còn được tính riêng nữa (muốn xem lại official v1 thì tính từ
  các stamp v1 đã lưu, không trộn vào official v2).

**Cổng stamp khi đọc (chống bịa):** mọi stamp nạp từ `results.json` đều
qua cùng một cổng kiểm trước khi điểm được hiện hoặc vào official — cả
đường chính `GET /api/bench/runs` lẫn đường cũ `GET /api/bench/history`
dùng chung một hàm kiểm (`bench_api.validate_stamp_record`), không có bản
sao lệch nhau:

- Chỉ nhận version đã biết `"v1"`/`"v2"` **đúng chữ** (whitelist áp ở cả
  ghi run vào store, khôi phục snapshot và đọc lại run đã lưu); version
  thiếu/lạ (`"V2"`, `"v9"`) → stamp bị từ chối là "không rõ version".
- Stamp v2 bắt buộc có `axes_counts` và tỉ lệ đạt của counts phải **tái
  tạo đúng** từng điểm trục; counts là sự thật gốc — overall/bậc hiển thị
  và official tính lại chính xác từ counts đã kiểm, overall đã lưu trong
  stamp giữ làm `stored_overall` lịch sử. **Luật dung sai làm tròn:**
  overall đã lưu lệch overall chính xác **≤ 0,1** (stamp cũ bị float phá
  ở biên `.x5`, vd lưu 49,3 so với chính xác 49,4) được chấp nhận với ghi
  chú tính lại; lệch **> 0,1**, counts lệch điểm trục, điểm ngoài [0, 100]
  hoặc không hữu hạn → từ chối. Stamp v2 sinh từ đường chỉ-có-điểm
  (`axis_scores` không counts) bị từ chối ở cùng cổng này.
- Stamp bị từ chối cho dòng **không điểm** (mọi trục `null`, không
  overall/bậc) kèm `stamp_error` ghi lý do + cảnh báo log; điểm thô từ
  outcomes vẫn hiện, stamp bị từ chối vào `excluded_runs`. **Một stamp
  hỏng không giết cả lịch sử**: record không phải mapping, block criteria
  méo, `results.json` không phải mapping đều bị bỏ qua có cảnh báo.
- Stamp v1 giữ luật cũ: số v1 nguyên văn (overall `null` của v1 giữ
  `null`), chỉ kiểm khoảng/hữu hạn để stamp v1 hỏng bị từ chối thay vì
  làm sập trang; v1 không vào official v2. Thiếu gate/gate khác: điểm
  vẫn hiện trung thực nhưng không vào official.

**Tập gác cổng giữ tên `gate-v1`:** v2 không đổi tên tập gác cổng. Thước đo
được tách bằng `criteria_version`: official chỉ trộn các lần chạy cùng
`gate_set` **và** cùng `criteria_version`, nên run v1 và v2 trên cùng
`gate-v1` không bao giờ trung bình chung. Luật tập gác cổng còn lại giữ
nguyên v1 (mục 8 của v1): danh sách bài cố định trong một version; **bench
có mạng không vào tập gác cổng** — lần chạy có mạng đóng dấu
`gate_set: null` nên official không bao giờ trộn nó vào; chạy bench lẻ vẫn
hợp lệ để xem điểm từng trục nhưng không đóng góp vào overall chính thức.

## 9. Đóng dấu mỗi lần chạy + schema `results.json`

### 9.1 Hình dạng stamp v2

Mỗi lần chạy đóng dấu một bản ghi trong `criteria.runs[]` của
`results.json` (driver `cli.write_bench_criteria` ghi, qua
`bench_criteria.build_run_result` với `axis_counts`). Hình dạng v2:

```json
{
  "criteria_version": "v2",
  "gate_set": "gate-v1",
  "run_id": "bench-20261202-2100-qwen3.6",
  "started": "2026-12-02 21:00",
  "system_config": {"worker": "kaggle-han", "model": "qwen3.6",
                    "harness": "poc/kaggle_worker/bench.py",
                    "harness2": "poc/kaggle_worker/harness2.py"},
  "network": {"mode": "offline", "hosts": []},
  "axes": {"Coding": 100.0, "Phân tích": 100.0, "Suy luận": 66.7,
           "Tốc độ": 66.7, "Đúng việc": 33.3, "Chi phí": 33.3,
           "Ổn định": 66.7, "Trí nhớ": null},
  "axes_counts": {"Coding": {"passed": 3, "total": 3},
                  "Phân tích": {"passed": 3, "total": 3},
                  "Suy luận": {"passed": 2, "total": 3},
                  "Tốc độ": {"passed": 2, "total": 3},
                  "Đúng việc": {"passed": 1, "total": 3},
                  "Chi phí": {"passed": 1, "total": 3},
                  "Ổn định": {"passed": 2, "total": 3},
                  "Trí nhớ": {"passed": 2, "total": 2}},
  "axes_status": {"Coding": "ok", "Phân tích": "ok", "Suy luận": "ok",
                  "Tốc độ": "ok", "Đúng việc": "ok", "Chi phí": "ok",
                  "Ổn định": "ok", "Trí nhớ": "insufficient"},
  "overall": 66.7,
  "overall_axes": 7,
  "level": {"level": 4, "name_en": "Proficient", "name_vi": "Thành thạo",
            "name_i18n_key": "bench.level.4.name",
            "desc_i18n_key": "bench.level.4.desc",
            "range": [60, 80]},
  "level_unstable": false,
  "tasks": [
    {"task_id": "sp3", "suite": "v1", "axis": "Tốc độ", "axes": ["Tốc độ"],
     "passed": false, "checker_passed": true, "score": 100.0,
     "wall_seconds": 150.0, "par_seconds": 100.0,
     "cost_gpu_minutes": 1.0, "cost_budget_gpu_minutes": null,
     "cost_usd": null, "cost_budget_usd": null,
     "cost_graded_bases": [], "cost_missing_measurements": [],
     "invalid_measurements": [], "invalid_budgets": [],
     "infra_hit": false, "infra_checked": true},
    {"task_id": "kite-swe-mini", "suite": "v1", "axis": "Coding",
     "axes": ["Coding"],
     "passed": true, "checker_passed": true, "score": 100.0,
     "wall_seconds": 210.0, "par_seconds": null,
     "cost_gpu_minutes": 3.5, "cost_budget_gpu_minutes": null,
     "cost_usd": 0.42, "cost_budget_usd": null,
     "cost_graded_bases": [], "cost_missing_measurements": [],
     "invalid_measurements": [], "invalid_budgets": [],
     "infra_hit": false, "infra_checked": true,
     "migrated_from_axes": ["Coding", "Đúng việc"]}
  ],
  "unscored_outcomes": [],
  "cost_basis_gpu_minutes_median": 2.25,
  "axes_se": {"Coding": 0.0, "Phân tích": 0.0, "Suy luận": 33.3,
              "Tốc độ": 33.3, "Đúng việc": 33.3, "Chi phí": 33.3,
              "Ổn định": 33.3, "Trí nhớ": 0.0}
}
```

Ví dụ trên tự nhất quán (danh sách `tasks` rút gọn còn 2 bản ghi mẫu; số
đếm đầy đủ nằm ở `axes_counts`): Trí nhớ có 2 task → `insufficient`, điểm
`null`;
tổng = (100 + 100 + 66,7 + 66,7 + 33,3 + 33,3 + 66,7) / 7 = 66,7 trên
`overall_axes: 7` trục → L4. Task `sp3` qua checker nhưng `wall_seconds`
150 > `par_seconds` 100 nên phiếu Tốc độ là không đạt (`passed: false`,
`checker_passed: true`).

Quy ước trường:

| Trường | Kiểu | Ghi chú |
|---|---|---|
| `criteria_version` | chuỗi | `"v2"` cho lần chạy mới. |
| `gate_set` | chuỗi/`null` | Tập gác cổng của lần chạy (`"gate-v1"`); `null` khi chạy có mạng. |
| `axes` | mapping 8 trục → số/`null` | Điểm từng trục (mục 7.1). Khóa là đúng tên tiếng Việt mục 3. |
| `axes_counts` | mapping 8 trục → `{passed, total}` | Số task đạt/tổng đứng sau mỗi điểm trục. Trục có điểm ⇔ `total >= 3` và điểm = tỉ lệ đạt đã làm tròn — stamp không được mang điểm mà số đếm không chống lưng. |
| `axes_status` | mapping 8 trục → `ok`/`insufficient`/`no_tasks` | Trạng thái dữ liệu từng trục (mục 7.1). |
| `overall` | số/`null` | Mục 7.2. |
| `overall_axes` | số nguyên 0–8 | Số trục có dữ liệu mà tổng trung bình trên đó. Luôn có mặt trên stamp v2. |
| `level` | object/`null` | `level_to_dict(level_for(overall))`; `null` khi overall `null`. |
| `level_unstable` | true/false/`null` | Mục 7.4; `null` khi chưa xét trong tập nào. |
| `tasks[]` | danh sách | Bản ghi từng task: `task_id`, `suite` (`v1`/`lead` — định danh phiếu là `(suite, task_id)`, mục 10.3), `axis` (trục chính), `axes: [axis]` (tương thích reader cũ), `passed` (phiếu vào trục — đã gồm điều kiện par/ngân sách/infra), `checker_passed` (kết quả checker thô), `score` (thông tin phụ: `score_100` của scenario hoặc 100/0 — không vào điểm trục), `wall_seconds`, `par_seconds`, `cost_gpu_minutes`, `cost_budget_gpu_minutes`, `cost_usd`, `cost_budget_usd`, `cost_graded_bases`, `cost_missing_measurements`, `invalid_measurements`, `invalid_budgets` (mục 4.2 — giá trị số trong stamp luôn là số hữu hạn hoặc `null`), `infra_hit`, `infra_checked`; `migrated_from_axes` chỉ khi task di trú từ `axes` nhiều phần tử; `outcome_axis` + `axis_mismatch: true` khi trục outcome mang lệch trục của task (trục task thắng, lệch được ghi lại — mục 10.3). |
| `unscored_outcomes` | danh sách | Mọi outcome không bỏ phiếu, kèm lý do: `{suite, task_id, reason}` với reason thuộc `missing_task_id`, `code_suite_declares_no_axis`, `unmatched_task`, `unknown_axis`, `no_declared_axis`, `legacy_axes_not_migrated`, `duplicate_outcome`, `id_collision_cross_suite` (mục 10.3). |
| `cost_basis_gpu_minutes_median` | số/`null` | Trung vị phút GPU mỗi task của lần chạy — chỉ số thông tin, không chấm điểm (v1 dùng nó làm cơ sở Chi phí cấp lần chạy; v2 Chi phí chấm theo task, mục 4). |
| `axes_se` | mapping 8 trục → số/`null` | Sai số chuẩn của tỉ lệ đạt từng trục (trên phiếu 0/100) — thông tin độ nhiễu, không vào công thức. |
| `system_config` / `network` | object | Như v1 mục 9.1: worker/model + hai harness; `network` offline hoặc allowlist hosts đã duyệt. |

### 9.2 Schema `results.json` và tương thích đọc

Giữ nguyên khung v1 (mục 9.2 của v1): khóa `criteria` ở cấp cao nhất chỉ
**thêm**, không sửa khóa cũ; `criteria.official` là đúng output của
`bench_criteria.official_overall`. Code mới đọc file v1 thì coi
`axes_counts`/`axes_status`/`overall_axes` là vắng và suy trường hiển thị
như mục 8 — không tính lại số v1. Lần chạy trước v1 (không có khối
`criteria`) hiển thị % task đúng kèm ghi chú, không bịa điểm trục.

`GET /api/bench/runs` (lịch sử trang Bench) phơi mỗi dòng Kite với
`axes`/`axes_counts`/`axes_status`/`overall`/`overall_axes`/`level` **sau
cổng stamp** (mục 8): với stamp v2, overall/bậc là số tính lại chính xác
từ counts đã kiểm (`stored_overall` giữ số stamp lưu, `stamp_error` ghi
lý do khi stamp bị từ chối, `note` ghi chú tính lại khi lệch ≤ 0,1);
dòng ngoài theo mục 6. `GET /api/bench/history` (đường cũ) qua **cùng
cổng stamp đó** và phơi `criteria_version`, `gate_set`, `overall`,
`level`, `level_unstable`, `network`, `axes`, `radar` cùng
`axes_counts`/`axes_status`/`overall_axes`/`stored_overall`/`stamp_error`/
`note` cho từng dòng và khối `official` ở cấp cao nhất (chỉ tính v2 —
mục 8). Giao diện ở chế độ dự phòng (đọc đường cũ) hiện `note`/`stamp_error`
thật của dòng bị từ chối, và không bao giờ tính lại tổng cho stamp v1
(overall `null` của v1 hiện "chưa đủ dữ liệu", không suy trung bình v2).

### 9.3 Radar

Giữ nguyên v1 (mục 9.3): radar 8 trục theo thứ tự mục 3, dữ liệu là output
của `bench_criteria.radar_data(axis_scores)` — trục chưa đủ dữ liệu có
`score: null` và hiện khoảng trống, không vẽ thành 0.

## 10. Hợp đồng hàm

### 10.1 `bench_criteria.py` — hàm thuần, không I/O

| Hàm | Vào / Ra |
|---|---|
| `CRITERIA_VERSION` | `"v2"`. |
| `AXES` / `AXIS_KEYS` | 8 tên trục mục 3 / tên trục → key ASCII. |
| `LEVEL_STEP = 20`, `MIN_OFFICIAL_RUNS = 3`, `MIN_TASKS_PER_AXIS = 3`, `ROUND_DIGITS = 1` | Hằng số chính sách có tên (không hard-code số vào công thức). |
| `LEVELS` | Tuple 5 `Level(number, name_en, name_vi, desc_en, desc_vi, low, high)`. |
| `round_score(value)` | Số → làm tròn 1 chữ số thập phân, half-up (số học `Fraction` chính xác — mục 7.1). |
| `axis_status(total)` | Số task của trục → `"ok"` / `"insufficient"` / `"no_tasks"`. |
| `axis_score_from_counts(passed, total)` | → tỉ lệ đạt chính xác từ `Fraction(100*passed, total)` làm tròn half-up, hoặc `None` khi `total < 3`. |
| `scores_from_counts(axis_counts)` | → `(axes, axes_counts, axes_status)` đủ 8 trục; trục lạ là lỗi. |
| `speed_axis_detail(*, wall_seconds, par_seconds)` | → `{passed, invalid_measurements, missing_measurements}` (tên trường) theo mục 4.2; không bao giờ ném lỗi vì số đo hỏng. |
| `cost_axis_detail(*, cost_gpu_minutes, cost_budget_gpu_minutes, cost_usd, cost_budget_usd)` | → `{passed, graded_bases, missing_measurements, invalid_measurements, invalid_budgets}` (cơ sở `gpu_minutes`/`usd`) theo mục 4.2. |
| `task_counts_as_passed(axis, checker_passed, *, wall_seconds, par_seconds, cost_gpu_minutes, cost_budget_gpu_minutes, cost_usd, cost_budget_usd, infra_hit)` | Phiếu đạt của một task theo mục 4 (đi qua hai detail trên; Ổn định chỉ đạt khi `infra_hit is False`). |
| `run_overall(axis_scores)` | Mapping 8 trục → trung bình chính xác các trục có điểm, làm tròn một lần ở cuối; `None` chỉ khi không trục nào có điểm. |
| `overall_axes_count(axis_scores)` | → số trục có điểm (`overall_axes`). |
| `level_for(overall)` / `level_to_dict(level)` / `level_i18n_key(number, field)` | Như v1. |
| `radar_data(axis_scores)` | Như v1 (mục 9.3). |
| `make_run_stamp(*, system_config, network=None)` | → stamp mục 9.1. |
| `build_run_result(*, axis_counts=None, axis_scores=None, system_config, network=None, gate_set="gate-v1")` | → bản ghi lần chạy mục 9.1 (chưa có `run_id`/`started`/`tasks` — driver thêm). Đường v2 truyền `axis_counts` và điểm trục suy từ số đếm; truyền cả hai mà lệch nhau là `ValueError`. `axis_scores` đơn lẻ chỉ còn cho caller cũ/test gieo dữ liệu (stamp khi đó mang `axes_counts`/`axes_status` = `None`) — stamp v2 như vậy bị cổng stamp khi đọc từ chối (mục 8), nên không đường sản phẩm nào được dựa vào nó. |
| `official_overall(runs, *, criteria_version="v2", gate_set=None)` | → `{criteria_version, gate_set, overall, official, runs, excluded_runs, level, level_unstable}`. Chỉ trung bình các lần khớp-exact version (và `gate_set` khi truyền vào); thiếu khóa ≠ khớp, overall hỏng → excluded (mục 7.4). |
| `annotate_runs(runs, *, criteria_version="v2", gate_set=None)` | → `(annotated_runs, official_summary)`: đóng `level_unstable` lên từng bản ghi (record ngoài phạm vi giữ `level_unstable: None`; phần tử không phải mapping bị bỏ qua). |
| `axis_score(scores)` | Helper legacy v1 (trung bình điểm liên tục) — giữ cho caller/test v1, **không** dùng để chấm v2. |

Ví dụ:

```python
from poc.kaggle_worker import bench_criteria as bc

record = bc.build_run_result(
    axis_counts={"Coding": {"passed": 3, "total": 3},
                 "Trí nhớ": {"passed": 2, "total": 2}},
    system_config={"worker": "kaggle-han", "model": "qwen3.6",
                   "harness": "poc/kaggle_worker/bench.py",
                   "harness2": "poc/kaggle_worker/harness2.py"})
# record["axes"]["Coding"] == 100.0
# record["axes"]["Trí nhớ"] is None  (insufficient: 2 < 3 task)
# record["overall"] == 100.0 ; record["overall_axes"] == 1
annotated, official = bc.annotate_runs([record, record2, record3], gate_set="gate-v1")
# official == {"overall": ..., "official": True/False, "runs": 3, ...}
```

### 10.2 `bench_standard.py` — validator

Hợp đồng hàm như v1 mục 10.2 (`load_task_file`, `load_task_text`,
`validate_task_data`, `parse_task_data`, `validate_task_layout`,
`validate_network_hosts`, `is_valid_hostname`, `MAX_NETWORK_HOSTS = 10`),
với thay đổi v2:

- `BenchTask` mang `axis` (trục chính), `axes` (danh sách đã khai) và
  `migrated_from_axes`; `to_dict()` xuất cả ba cùng
  `cost_budget_gpu_minutes` và `cost_budget_usd` khi có.
- Mã lỗi mới: `conflicting_axis` (`axis` lệch `axes[0]`),
  `duplicate_axis` (trục trùng trong `axes` cũ). `missing_required_for_axis`
  nay xét theo trục chính.
- `REQUIRED_FIELDS_PER_AXIS` theo mục 3; Chi phí xét riêng qua
  `COST_BUDGET_FIELDS` (một trong hai ngân sách thỏa mãn trục).
- Mọi cổng số đi qua `_is_number` có kiểm `math.isfinite`: par, hai ngân
  sách, `timeouts.*`, difficulty dạng số, `scenario.count` nhận
  `inf`/`-inf`/`NaN` đều là `invalid_value` đúng trường (kể cả qua đường
  YAML `.inf`).

### 10.3 Store và driver

- `bench_store` schema v3 (`SCHEMA_VERSION = 3`): bảng `bench_runs` có cột
  `axes_counts_json` (từ schema 2; file cũ được migrate tại chỗ, run v1
  giữ nguyên số); chi tiết bộ thêm `axis_declaration_json` +
  `pending_items_json` cho bộ `pending_checkout` (mục 5.4). Chỉ nhận
  version đã biết `"v1"`/`"v2"` đúng chữ (`KNOWN_CRITERIA_VERSIONS`) ở cả
  ghi run, khôi phục snapshot (chỉ snapshot schema-v1 mới được thiếu
  version — run của nó là v1 theo cấu trúc) và đọc lại run đã lưu.
  `record_run` cho run Kite v2 **bắt buộc** `axes_counts` khớp điểm trục
  (có điểm ⇔ ≥3 task và điểm = tỉ lệ đạt chính xác); run ghi rõ
  `criteria_version="v1"` được miễn counts. Bộ ngoài cấm cả axes lẫn
  counts. Snapshot giữ cả khai báo trục/pending của bộ chờ checkout.
- Cổng stamp khi đọc + endpoint hoàn tất bộ chờ checkout
  (`POST /api/bench/sets/{id}/checkout`: áp khai báo đã lưu vào instance
  đã lưu; không nhập được bài nào → 400 kèm lý do skip và bộ giữ pending;
  bộ không pending → 409; checkout rỗng/không phải thư mục → 400) — xem
  mục 8 và 5.4. Form thêm bộ chặn số không hữu hạn/không dương bằng 400
  nêu tên trường (par, hai ngân sách, hai timeout).
- Driver `cli.write_bench_criteria` gom phiếu theo **(suite, task_id)**:
  outcome chỉ bỏ phiếu cho task của **chính suite của nó** đã khai trục
  trước khi chạy, và **trục của task thắng trục của outcome** (lệch nhau
  thì phiếu tính theo trục task, lệch ghi `outcome_axis`/`axis_mismatch`
  vào bản ghi task):
  - suite `v1`: outcome phải khớp một task trong bộ đang chấm
    (`v1_tasks`); trục/par/ngân sách lấy từ task đó. Outcome không khớp
    task nào → không bỏ phiếu (`unmatched_task`). (Khi driver không được
    truyền bộ đang chấm — chỉ ở test/gọi cũ — outcome v1 bỏ phiếu theo
    trục dispatch đã khai trên chính outcome; danh sách `axes` trần
    không có bản ghi di trú không tự thành phiếu v2.)
  - suite `lead`: trục chỉ từ sổ đăng ký trong code `LEAD_SCENARIO_AXES`;
    id ngoài sổ → `unmatched_task`. Outcome v1 không bao giờ tra sổ lead.
  - suite `code`: bộ này không khai trục nên outcome **không bao giờ** bỏ
    phiếu (kể cả outcome tự mang `axis`, kể cả khi id trùng task v1 như
    `C1-bugfix`) — ghi `code_suite_declares_no_axis`.
  - **Một task một phiếu:** khử trùng theo task id trên các phiếu hợp lệ
    (phiếu hợp lệ đầu thắng; riêng va chạm xuyên suite, id sổ lead
    L01–L24 thắng task v1 dùng lại id đó); phiếu thua ghi
    `duplicate_outcome`/`id_collision_cross_suite` vào
    `unscored_outcomes`. Counts đếm task, không đếm outcome — outcome
    trùng không đẩy một trục qua sàn 3 task. Luật chạy lại hạ tầng `-r`
    giữ nguyên: chỉ outcome của lần chạy lại bỏ phiếu, tín hiệu infra của
    nó vẫn làm rớt Ổn định.
  - Stamp ghi `suite` trên từng bản ghi task, `unscored_outcomes` cho mọi
    outcome không bỏ phiếu, và trường số đo hỏng đã làm sạch (mục 4.2).
  - Stamp của lần chạy trước chỉ được đọc cho official, với cứng hóa hình
    dạng junk (mục 8): `results.json` không phải mapping, block criteria
    méo, run thiếu `run_id` đều bị bỏ qua kèm cảnh báo stderr, không làm
    sập stamp mới; stamp v1 không trộn vào official v2.
- CLI `kite bench import` chặn par/ngân sách/timeout không hữu hạn/không
  dương bằng `ConfigError` nêu tên cờ (không để `ValueError` trần của
  importer lộ ra).

## 11. Câu hỏi còn mở / đang thi công

1. ~~**Ngân sách Chi phí bằng USD**~~ — **đã đóng** (mục 4.2): trần USD
   do tác giả bài khai theo task (`cost_budget_usd`); bài khai cả hai
   ngân sách đạt khi mọi ngân sách có số đo đều trong ngân sách và ít
   nhất một ngân sách được chấm thật (ngân sách không có số đo không tự
   làm rớt — hệ quả đã ghi ở mục 4.2).
2. ~~**Bảng ánh xạ category TB → trục + tham số đè trục khi nhập**~~ —
   **đã đóng** (mục 5.3–5.5): bảng `TB_CATEGORY_AXIS`/`TB_TAG_AXIS` và đè
   trục ở mọi đường vào đã thi công kèm báo cáo nhập. Đổi bảng ánh xạ sau
   này là đổi thước đo → version mới (mục 8).
3. **Checker ép `expected_files`** (mục 4.2): v1 từng ghi Đúng việc "kiểm
   thêm file đổi có nằm trong `expected_files`" nhưng code chưa từng ép
   việc này vào phiếu đạt. Hệ quả đo lường cần biết khi đọc điểm: bài
   Đúng việc/Phân tích sửa đúng chức năng bằng file ngoài `expected_files`
   vẫn đạt (checker là test ẩn), và Trí nhớ không kiểm `lesson_ref` có
   được dùng không (trừ scenario tự kiểm verdict như L24) — ba trục này
   phân biệt với Coding bằng chọn bài + khai báo, không bằng checker
   riêng; điểm Đúng việc không có nghĩa "đã kiểm đúng file". Quyết định
   cần Thuận chốt: thêm checker file-đổi cho Phân tích/Đúng việc (đổi
   định nghĩa "đạt" = version mới) hay giữ `expected_files` thuần là
   trường khai/metadata kèm ghi chú này.
4. **Ngoại lệ `fault:` cho Ổn định:** v1 cho bài chích lỗi chấm Ổn định
   bằng pass/fail của chính nó *thay cho* quy tắc lỗi hạ tầng. Code v2
   không có ngoại lệ tường minh này (phiếu Ổn định luôn gồm điều kiện
   không `infra_hit`), và hiện chưa có đường chích lỗi `fault:` trong
   runner nên chưa ảnh hưởng thực tế. Khi làm fault thật, cần chốt: bài
   fault phục hồi nhờ chạy lại có bị tính `infra_hit` không.
5. **Tập gác cổng `gate-v1` chưa chốt danh sách bài thật** (kế thừa v1 mục
   12): chỉ chốt khi đã có bài thật nhập về + chạy xanh; chốt danh sách
   mới là đổi thước đo (mục 8).
6. **`fix_commit` cho `kind=repo` và checker cho `kind=qa`** (kế thừa v1
   mục 12): vẫn là ứng viên version sau, chưa chốt.
