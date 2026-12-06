// Dịch chữ BE trả cho trang Giám sát (detail/last_error của monitor_api.py,
// tên kiểm tra + detail/fix của doctor.py, thông điệp cảnh báo của
// monitor_alerts.py) sang tiếng Anh khi giao diện ở EN.
//
// BE chỉ trả tiếng Việt (nó cũng là chữ của CLI doctor — một nguồn sự thật).
// FE dịch theo MẪU: các mẫu dưới đây khớp nguyên văn f-string của BE, phần
// {…} là số/tên/đường dẫn giữ nguyên. Chuỗi không khớp mẫu nào (lỗi runtime
// của thư viện, "[Errno 2] …", thông điệp journal) giữ nguyên văn — đó là
// dữ liệu máy, không phải chữ giao diện. Ở VI hàm trả nguyên văn.
//
// Pha 3 vòng 3 (mảng B): trước đây EN sót toàn bộ chữ BE này trên trang.
// Pha 4 vòng 3 (lane fix-monitor-i18n-detail): rà lại mọi mẫu detail/last_error
// tới được trang (monitor_api + doctor qua tầng web của app.py + lỗi phiên
// browser.py + lỗi tự bật launcher.py qua gateway /status + message cập nhật
// kite-stack) và bổ sung các mẫu còn sót — xem fix-monitor-i18n-detail.md.
import { getLanguage } from '../i18n'

type Rule = [RegExp, (...m: string[]) => string]

const exact = (vi: string, en: string): Rule => [
  new RegExp(`^${vi.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`),
  () => en,
]

const RULES: Rule[] = [
  // ---- monitor_api.py: normalize_service (nguyên nhân dự phòng) ----
  exact('Đầu đo báo dịch vụ không trả lời nhưng không ghi nguyên nhân chi tiết.',
    'The probe reports the service is not answering but recorded no detailed cause.'),
  exact('Dịch vụ chưa được cấu hình.', 'The service is not configured yet.'),
  exact('Chưa đo được trạng thái dịch vụ này.', "This service's state has not been measured yet."),
  exact('thời gian khởi động của Postgres trả giá trị không dùng được',
    'the Postgres start time returned an unusable value'),
  exact('không có đầu mối kết nối Postgres', 'no Postgres connection candidate'),
  // ---- monitor_api.py: gateway ----
  [/^chạy; (\d+)\/(\d+) worker sống, (\d+) request chờ, (\d+) đang chạy(; gateway còn giữ worker không còn bật trong config: (.+) — restart gateway để gỡ)?$/,
    (_s, a, b, q, r, _held, ids) => `running; ${a}/${b} workers alive, ${q} requests queued, ${r} running`
      + (ids ? `; the gateway still holds workers no longer enabled in config: ${ids} — restart the gateway to drop them` : '')],
  exact('không gọi được gateway /status', 'could not call the gateway /status'),
  exact('không gọi được gateway', 'could not call the gateway'),
  // gateway_probe: 200 nhưng thân không phải dict trạng thái (hậu tố thử-lại
  // ở cuối last_error được dịch đệ quy ở translateBeText).
  exact('gateway /status trả dữ liệu không phải dict trạng thái',
    'the gateway /status returned data that is not a status dict'),
  // ---- monitor_api.py: web ----
  [/^đang phục vụ request này; store đọc được \((\d+) tài khoản\)$/,
    (_s, n) => `serving this request; the store is readable (${n} account${n === '1' ? '' : 's'})`],
  exact('không đọc được store của web', "could not read the web store"),
  // ---- monitor_api.py: temporal / postgres ----
  [/^(\S+) nhận kết nối$/, (_s, hp) => `${hp} accepts connections`],
  [/^không kết nối được (\S+)$/, (_s, hp) => `could not connect to ${hp}`],
  // Hai đuôi wording của cùng một detail thành công: bản BE hiện tại ghi
  // "và trả thời gian khởi động", bản ghim trong test BE ghi
  // "và trả pg_postmaster_start_time()" — dịch cả hai (Pha 4 vòng 3).
  [/^Postgres nhận kết nối tại (\S+) và trả (thời gian khởi động|pg_postmaster_start_time\(\))$/,
    (_s, t, tail) => `Postgres accepts connections at ${t} and returns ${tail === 'thời gian khởi động' ? 'its start time' : 'pg_postmaster_start_time()'}`],
  [/^Postgres nhận kết nối \(kiểm tra sẵn sàng\); (?:truy vấn thời gian khởi động|pg_postmaster_start_time\(\)) qua kết nối Postgres không thành công: (.*)$/s,
    (_s, e) => `Postgres accepts connections (readiness check); the start-time query over a Postgres connection failed: ${translateBeText(e)}`],
  [/^không kết nối được Postgres từ (?:web|tiến trình web): (?:truy vấn thời gian khởi động|pg_postmaster_start_time\(\)) thất bại \((.*)\); kiểm tra sẵn sàng của Postgres không trả lời \(không tới được máy chủ Postgres\) — đây là Postgres của Kite trong mạng nội bộ của bản triển khai này$/s,
    (_s, e) => `could not connect to Postgres from the web: the start-time query failed (${translateBeText(e)}); the Postgres readiness check does not answer (the Postgres server is unreachable) — this is Kite's Postgres in this deployment's internal network`],
  [/^không kết nối được Postgres từ (?:web|tiến trình web): (?:truy vấn thời gian khởi động|pg_postmaster_start_time\(\)) thất bại \((.*)\); kiểm tra sẵn sàng của Postgres không trả lời \(không tới được máy chủ Postgres\) — Postgres của Kite nằm trong mạng nội bộ của bản triển khai hoặc ở 127\.0\.0\.1 trong stack; không tới được từ đây không có nghĩa là Postgres chết$/s,
    (_s, e) => `could not connect to Postgres from the web: the start-time query failed (${translateBeText(e)}); the Postgres readiness check does not answer (the Postgres server is unreachable) — Kite's Postgres lives in the deployment's internal network or on 127.0.0.1 in the stack; being unreachable from here does not mean Postgres is dead`],
  // Lỗi probe Postgres ghép "{target}: {lỗi}" (nhiều ứng viên nối bằng "; "
  // được tách ở translateBeText) — mẫu trần ở đầu file chỉ khớp câu không
  // tiền tố target. Target là host:port/db không khoảng trắng; đặt sau các
  // khung detail để không nuốt cả khung.
  [/^(\S+): thời gian khởi động của Postgres trả giá trị không dùng được$/,
    (_s, target) => `${target}: the Postgres start time returned an unusable value`],
  // ---- monitor_api.py: sandbox ----
  exact('không cấu hình sandbox trong config', 'no sandbox configured in config'),
  exact('chỉ container worker dùng Docker (triển khai Compose)',
    'only the worker container uses Docker (Compose deployment)'),
  exact('không chạy được docker trên máy Kite', 'could not run docker on the Kite machine'),
  // Wording cũ của detail sandbox hỏng (output docker thô nhúng sau dấu hai
  // chấm; bản BE hiện tại đã khử output thô theo Luật UI 6) — phần lỗi là
  // dữ liệu máy, giữ nguyên văn.
  [/^không chạy được docker version(?:: (.*))?$/s,
    (_s, e) => `could not run docker version${e ? `: ${e}` : ''}`],
  [/^không thấy image (.+) trên máy Kite$/, (_s, img) => `image ${img} not found on the Kite machine`],
  [/^mạng (.+) không internal$/, (_s, net) => `network ${net} is not internal`],
  [/^docker server (.+); image (.+) chưa có \((?:cần dựng lại sandbox trên máy Kite|kite sandbox build)\) — sandbox không chạy được$/,
    (_s, v, img) => `docker server ${v}; image ${img} is missing (rebuild the sandbox on the Kite machine) — the sandbox cannot run`],
  [/^docker server (.+); image (.+) có sẵn; mạng (.+) không internal \(sandbox tới được Internet\) — sandbox không chạy được$/,
    (_s, v, img, net) => `docker server ${v}; image ${img} present; network ${net} is not internal (the sandbox can reach the Internet) — the sandbox cannot run`],
  [/^docker server (.+); image (.+) có sẵn; mạng (.+) internal \(không Internet\)$/,
    (_s, v, img, net) => `docker server ${v}; image ${img} present; network ${net} is internal (no Internet)`],
  // ---- monitor_api.py: trình duyệt Kaggle ----
  [/^có Playwright và Chromium — phiên trình duyệt chưa mở$/,
    () => 'Playwright and Chromium present — the browser session is not open'],
  [/^có Playwright và Chromium — phiên trình duyệt (đang mở|chạy nền)(?: tại (.+))?$/,
    (_s, where, url) => `Playwright and Chromium present — the browser session is ${where === 'chạy nền' ? 'running in the background' : 'open'}${url ? ` at ${url}` : ''}`],
  [/^có Playwright và Chromium — không hỏi được gateway về phiên trình duyệt đang chạy$/,
    () => 'Playwright and Chromium present — could not ask the gateway about the running browser session'],
  // browser.py: lỗi bật Chromium (hiện ở last_error và nhúng trong detail
  // "phiên trình duyệt lỗi: …" — dịch đệ quy ở mẫu dưới).
  [/^Không bật được Chromium trên máy Kite: quá ([\d.]+) giây không khởi động được — kiểm tra cài đặt trình duyệt của Kite rồi thử lại \(chi tiết trong nhật ký máy Kite\)$/,
    (_s, n) => `could not start Chromium on the Kite machine: it did not start within ${n} seconds — check the Kite browser installation and try again (details in the Kite machine log)`],
  // Wording hiện tại của browser.py: thử khởi động nhiều lần, mỗi lần quá
  // hạn giây (Pha 4 vòng 3 — mẫu cũ ở trên không còn khớp BE).
  [/^Không bật được Chromium trên máy Kite: đã thử khởi động (\d+) lần, mỗi lần quá ([\d.]+) giây không khởi động được — kiểm tra cài đặt trình duyệt của Kite rồi thử lại \(chi tiết trong nhật ký máy Kite\)$/,
    (_s, attempts, n) => `could not start Chromium on the Kite machine: ${attempts} start attempts, each did not start within ${n} seconds — check the Kite browser installation and try again (details in the Kite machine log)`],
  exact('Không bật được Chromium trên máy Kite — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)',
    'could not start Chromium on the Kite machine — check the Kite browser installation and try again (details in the Kite machine log)'),
  // browser.py friendly_open_error: lỗi điều hướng thành câu chủ máy hành
  // động được (hiện ở error của phiên, nhúng trong detail phiên lỗi).
  exact('Không mở được trang — Kaggle phản hồi quá chậm, thử lại sau ít phút',
    'could not open the page — Kaggle responded too slowly, try again in a few minutes'),
  exact('Không mở được trang — kiểm tra kết nối mạng của máy Kite rồi thử lại',
    'could not open the page — check the Kite machine network connection and try again'),
  exact('Không mở được trang — thử lại sau ít phút (chi tiết trong nhật ký máy Kite)',
    'could not open the page — try again in a few minutes (details in the Kite machine log)'),
  // browser.py vault: lỗi đọc phiên đăng nhập đã lưu (error của phiên).
  exact('thiếu gói cryptography nên phiên đăng nhập không được lưu — cài thêm gói còn thiếu trên máy Kite rồi thử lại',
    'missing the cryptography package, so the sign-in session is not saved — install the missing packages on the Kite machine and try again'),
  // Chuỗi BE cũ (trước loop-fix Luật 6): bản dịch vẫn sạch lệnh cài đặt.
  exact('thiếu gói cryptography: phiên đăng nhập không được lưu (pip install -e .[browser])',
    'missing the cryptography package, so the sign-in session is not saved — install the missing packages on the Kite machine and try again'),
  [/^worker (\S+) chưa có notebook — cấu hình tự bật cho worker này ở trang Worker$/,
    (_s, w) => `worker ${w} has no notebook yet — configure auto-start for this worker on the Workers page`],
  exact('không đọc được khóa của phiên đăng nhập đã lưu; đăng nhập lại',
    'could not read the saved sign-in session key; sign in again'),
  exact('không đọc được phiên đăng nhập đã lưu; đăng nhập lại',
    'could not read the saved sign-in session; sign in again'),
  [/^có Playwright và Chromium nhưng phiên trình duyệt lỗi: (.*)$/s,
    (_s, e) => `Playwright and Chromium present but the browser session failed: ${translateBeText(e)}`],
  [/^không có worker Kaggle nào đặt launch\.via browser — trình duyệt Kite chưa được dùng \(khi cần dùng sẽ thiếu (.+)\)$/,
    (_s, m) => `no Kaggle worker sets launch.via browser — the Kite browser is not used yet (when needed it would miss ${translateMissing(m)})`],
  [/^thiếu (.+) — worker (.+) đặt launch\.via browser nên không tự bật được notebook; (.*)$/s,
    (_s, m, ids, session) => `missing ${translateMissing(m)} — worker ${ids} sets launch.via browser so the notebook cannot auto-start; ${translateSession(session)}`],
  [/^thiếu (.+)$/, (_s, m) => `missing ${translateMissing(m)}`],
  // ---- monitor_api.py: kho kiến thức ----
  [/^(\d+) tài liệu trong kho$/, (_s, n) => `${n} document${n === '1' ? '' : 's'} in the store`],
  exact('không đọc được kho tài liệu', 'could not read the document store'),
  // ---- monitor_api.py: nhóm worker ----
  [/^không có worker (.+) nào được cấu hình$/, (_s, l) => `no ${workerGroupEn(l)} worker is configured`],
  // Đuôi "; {phần worker gateway còn giữ}" (nếu có) dịch đệ quy — mẫu cũ
  // nuốt cả đuôi vào danh sách id nên phần gateway-giữ sót tiếng Việt.
  [/^worker (.+) đã cấu hình nhưng đang tắt: ([^;]+)(?:; (.*))?$/s,
    (_s, l, ids, held) => `${workerGroupEn(l)} workers are configured but off: ${ids}`
      + (held ? `; ${translateBeText(held)}` : '')],
  // ---- monitor_api.py: ntfy ----
  [/^đã cấu hình topic ntfy \(lần gửi cảnh báo gần nhất: (.+)\)$/,
    (_s, at) => `ntfy topic configured (latest alert sent: ${at === 'chưa gửi lần nào' ? 'never sent yet' : at})`],
  exact('chưa cấu hình ntfy (config.notify.ntfy trống): cảnh báo chỉ ghi vào lịch sử',
    'ntfy is not configured (config.notify.ntfy is empty): alerts are only written to history'),
  // ---- monitor_alerts.py: thông điệp cảnh báo ----
  // Giá trị RunPod có khoảng trắng ("12.34 USD") nên mẫu cũ (\S+) không
  // khớp — neo giá trị/ngưỡng vào dạng số + %|USD của _format_value.
  [/^Worker (.+?): (.+) ([\d.]+(?:%| USD)) đã vượt ngưỡng ([\d.]+(?:%| USD))\.$/,
    (_s, id, label, v, t) => `Worker ${id}: ${metricLabelEn(label)} ${v} has exceeded the ${t} threshold.`],
  // ---- doctor.py: gpu_quota / mtp_check ----
  exact('không đọc được quota GPU (bản Kaggle trên máy Kite chưa hỗ trợ đọc quota?)',
    'GPU quota unreadable (the Kaggle tooling on the Kite machine cannot read quota yet?)'),
  [/^còn (.+) \/ (.+?)(?:, làm mới (.+))?$/,
    (_s, r, t, refresh) => `${r} / ${t} left${refresh ? `, refreshes ${refresh}` : ''}`],
  exact('gần hết: bộ đo dài (polyglot ~7–11 giờ) để tuần sau',
    'nearly out: leave long benchmark runs (polyglot ~7–11 h) for next week'),
  exact('không đọc được danh sách dataset của notebook trên Kaggle',
    "could not read the notebook's dataset list on Kaggle"),
  // ---- doctor.py: chi tiết từng kiểm tra ----
  [/^(\d+) worker \(([^)]*)\)(; tự bật: (.+))?(; worker API: (.+))?$/,
    (_s, n, ids, _a, auto, _b, api) => `${n} worker${n === '1' ? '' : 's'} (${ids === 'không có' ? 'none' : ids})`
      + (auto ? `; auto-start: ${auto}` : '') + (api ? `; API workers: ${api}` : '')],
  [/^máy (\S+) (\S+) \(tự tắt sau (\d+) phút rảnh\)$/,
    (_s, p, pod, m) => `${p} machine ${pod} (auto-stops after ${m} idle minutes)`],
  [/^(.+); đã chi ([\d.]+) USD hôm nay, ([\d.]+) USD tháng này( \(hạn mức (\S+)\/ngày, (\S+)\/tháng\))?(; chưa đặt hạn mức chi)?$/,
    (_s, what, d, m, _cap, dc, mc, nocap) => `${translateBeText(what)}; spent ${d} USD today, ${m} USD this month`
      + (dc ? ` (caps ${dc}/day, ${mc}/month)` : '') + (nocap ? '; no spend cap set' : '')],
  [/^gần hoặc chạm hạn mức \((.+)\): nâng trần chi ở trang Worker hoặc chờ làm mới$/,
    (_s, near) => `near or at the cap (${near.replace(/hôm nay/g, 'today').replace(/tháng này/g, 'this month')}): raise the spend caps on the Workers page or wait for the reset`],
  [/^có Playwright và Chromium( ở (.+))? \(cho (.+)\)$/,
    (_s, _at, exe, ids) => `Playwright and Chromium present${exe ? ` at ${exe}` : ''} (for ${ids})`],
  exact('đã build, đúng bản code', 'built, matches the code'),
  exact('đã build nhưng cũ hơn code', 'built but older than the code'),
  exact('chưa build (web đang hiện trang rút gọn)', 'not built yet (the web shows the reduced page)'),
  [/^Biến môi trường (\S+) chưa được đặt trên máy Kite$/,
    (_s, name) => `environment variable ${name} is not set on the Kite machine`],
  [/^biến môi trường (\S+)$/, (_s, name) => `environment variable ${name}`],
  exact('Kiểm tra biến này trong cấu hình dịch vụ trên máy Kite',
    'check this variable in the service configuration on the Kite machine'),
  [/^thiếu file secret (.+)$/, (_s, p) => `missing secret file ${p}`],
  exact('File secret là liên kết tới file khác: secret phải là file thật (quyền 0600)',
    'the secret file is a link to another file: secrets must be real files (mode 0600)'),
  exact('Thay file liên kết bằng file secret thật (chỉ chủ máy đọc được)',
    'replace the linked file with a real secret file (readable only by the machine owner)'),
  exact('Tạo lại file secret còn thiếu (chỉ chủ máy đọc được)',
    'recreate the missing secret file (readable only by the machine owner)'),
  exact('Thu hẹp quyền đọc của file secret (chỉ chủ máy đọc được)',
    'tighten the secret file permissions (readable only by the machine owner)'),
  [/^File secret (.+) có quyền (\d+): người khác đọc được$/,
    (_s, p, mode) => `secret file ${p} has mode ${mode}: readable by others`],
  [/^Tạo lại token cho worker (.+) ở trang Worker$/,
    (_s, id) => `recreate the token for worker ${id} on the Workers page`],
  exact('không gọi được gateway — kiểm tra dịch vụ gateway trên máy Kite',
    'could not call the gateway — check the gateway service on the Kite machine'),
  exact('Kiểm tra dịch vụ gateway trên máy Kite (nhật ký máy Kite có chi tiết)',
    'check the gateway service on the Kite machine (the Kite machine log has details)'),
  exact('Dựng lại giao diện web trên máy Kite', 'rebuild the web interface on the Kite machine'),
  exact('Cài thêm gói còn thiếu trên máy Kite', 'install the missing packages on the Kite machine'),
  exact('Cài trình duyệt cho Kite trên máy Kite (Playwright + Chromium), hoặc trỏ Kite tới Chromium sẵn có rồi khởi động lại gateway',
    'install the Kite browser on the Kite machine (Playwright + Chromium), or point Kite at an existing Chromium and restart the gateway'),
  [/^chạy; (\d+)\/(\d+) worker sống, (\d+) request chờ$/,
    (_s, a, b, q) => `running; ${a}/${b} workers alive, ${q} requests queued`],
  [/^sống, đã nạp (.+?)(?:, (\d+)\/(\d+) request đang chạy)?(?:, (\d+) request cùng lúc)?$/,
    (_s, model, r, s, slots) => `alive, loaded ${model === 'chưa có model' ? 'no model yet' : model}`
      + (r ? `, ${r}/${s} requests running` : '') + (slots ? `, ${slots} requests at once` : '')],
  [/^chạy code worker cũ \((.+), mới là (.+)\)$/,
    (_s, v, cur) => `running old worker code (${v === 'chưa báo phiên bản' ? 'no version reported' : v}, current is ${cur})`],
  [/^Khởi động lại worker (.+) ở trang Worker \(Kite đẩy notebook mới lên Kaggle rồi bật lại\)$/,
    (_s, id) => `restart worker ${id} on the Workers page (Kite pushes a fresh notebook to Kaggle and restarts it)`],
  [/^tự bật lỗi: (.*)$/s, (_s, d) => `auto-start failed: ${translateBeText(d)}`],
  // launcher.py: detail trạng thái error của tự bật (tới trang qua kiểm tra
  // "tự bật lỗi: ..." của doctor và last_error journal launches). Phần đuôi
  // sau dấu hai chấm là output Kaggle CLI / log notebook — dữ liệu máy.
  [/^không đọc được trạng thái trên Kaggle: (.*)$/s,
    (_s, d) => `could not read the notebook status on Kaggle: ${d}`],
  [/^không lấy được notebook từ Kaggle: (.*)$/s,
    (_s, d) => `could not fetch the notebook from Kaggle: ${d}`],
  [/^(\S+) không phải notebook$/, (_s, kernel) => `${kernel} is not a notebook`],
  [/^Kaggle không nhận notebook: (.*)$/s, (_s, d) => `Kaggle did not accept the notebook: ${d}`],
  exact('launch.via: browser cần trình duyệt Kite — cài trình duyệt cho Kite trên máy Kite (Playwright + Chromium) rồi khởi động lại gateway',
    'launch.via: browser needs the Kite browser — install the Kite browser on the Kite machine (Playwright + Chromium) and restart the gateway'),
  // Chuỗi BE cũ (trước loop-fix Luật 6): bản dịch vẫn sạch lệnh cài đặt.
  exact('launch.via: browser cần trình duyệt Kite: pip install -e .[browser] rồi playwright install --with-deps chromium, restart kite-gateway',
    'launch.via: browser needs the Kite browser — install the Kite browser on the Kite machine (Playwright + Chromium) and restart the gateway'),
  [/^trình duyệt Kite lỗi: (?:(\w+): )?(.*)$/s,
    (_s, type, rest) => `Kite browser failed: ${type ? `${type}: ` : ''}${translateBeText(rest)}`],
  [/^notebook dừng \((\S+)\) trước khi worker kết nối(?:: (.*?))?(; nếu lỗi Secret, đặt launch\.token: per-launch)?(; đã lỗi (\d+) lần liền: Kite ngừng tự bật, sửa xong khởi động lại worker (\S+) ở trang Worker)?$/s,
    (_s, status, why, secret, _fails, n, wid) => `the notebook stopped (${status}) before the worker connected`
      + (why ? `: ${why}` : '')
      + (secret ? '; if this is a Secret error, set launch.token: per-launch' : '')
      + (n ? `; failed ${n} times in a row: Kite stops auto-starting; fix it, then restart worker ${wid} on the Workers page` : '')],
  // Đuôi BE cũ (trước loop-fix Luật 6): bản dịch vẫn sạch lệnh CLI.
  [/^notebook dừng \((\S+)\) trước khi worker kết nối(?:: (.*?))?(; nếu lỗi Secret, đặt launch\.token: per-launch)?(; đã lỗi (\d+) lần liền: Kite ngừng tự bật, sửa xong chạy kite worker start (\S+) --force)?$/s,
    (_s, status, why, secret, _fails, n, wid) => `the notebook stopped (${status}) before the worker connected`
      + (why ? `: ${why}` : '')
      + (secret ? '; if this is a Secret error, set launch.token: per-launch' : '')
      + (n ? `; failed ${n} times in a row: Kite stops auto-starting; fix it, then restart worker ${wid} on the Workers page` : '')],
  [/^Sửa theo lỗi rồi khởi động lại worker (.+) ở trang Worker$/,
    (_s, id) => `fix the error, then restart worker ${id} on the Workers page`],
  [/^đang bật trên Kaggle \((.+), (\d+) giây\)$/, (_s, st, s) => `starting on Kaggle (${st}, ${s} s)`],
  exact('chưa chạy; Kite tự bật khi có việc', 'not running yet; Kite auto-starts it when work arrives'),
  exact('chưa kết nối (không có tự bật; bình thường khi chủ notebook chưa bật)',
    "not connected (no auto-start; normal while the notebook's owner has not started it)"),
  exact('chưa kết nối', 'not connected'),
  [/^Mở notebook Kaggle và chạy tới ô Worker mode \(hoặc cấu hình tự bật cho worker (.+) ở trang Worker\)$/,
    (_s, id) => `open the Kaggle notebook and run it to the Worker mode cell (or configure auto-start for worker ${id} on the Workers page)`],
  [/^Cấu hình tự bật cho worker (.+) ở trang Worker$/,
    (_s, id) => `configure auto-start for worker ${id} on the Workers page`],
  [/^Cấu hình lại tự bật cho worker (.+) ở trang Worker \(token theo lần bật\)$/,
    (_s, id) => `reconfigure auto-start for worker ${id} on the Workers page (per-launch token)`],
  exact('chưa cài (cần cho tự bật worker)', 'not installed (needed to auto-start workers)'),
  exact('notebook đọc Kaggle Secret, mà Kaggle không gắn Secrets cho bản Kite đẩy qua API (lỗi HTTP 400): bản tự bật sẽ dừng ở ô worker',
    'the notebook reads a Kaggle Secret, but Kaggle does not attach Secrets to the copy Kite pushes via API (HTTP 400): the auto-started copy will stop at the worker cell'),
  exact('Token worker đang đặt theo Kaggle Secret là token dài hạn, không tự hết hạn — ai đọc được Secret là mạo danh worker mãi cho tới khi xoay vòng',
    'the worker token set via the Kaggle Secret is long-lived and never expires — anyone who can read the Secret can impersonate the worker until it is rotated'),
  [/^Đổi token cho worker (.+) ở trang Worker rồi cập nhật Kaggle Secret, hoặc chuyển sang token theo lần bật$/,
    (_s, id) => `rotate the token for worker ${id} on the Workers page and update the Kaggle Secret, or switch to a per-launch token`],
  [/^(.+) (\S+)–(\S+) \(giờ Bangkok\), khi quota GPU tuần còn từ ([\d.]+) giờ$/,
    (_s, days, a, b, h) => `${days.split(', ').map(weekdayEn).join(', ')} ${a}–${b} (Bangkok time), while the weekly GPU quota has at least ${h} h left`],
  [/^model nhận (\S+) số token đoán trước \((\d+)\/(\d+), (\d+) request trong 7 ngày\)$/,
    (_s, rate, a, d, r) => `the model accepts ${rate} of drafted tokens (${a}/${d}, ${r} requests in 7 days)`],
  exact('Kiểm tra Temporal trên máy Kite', 'check Temporal on the Kite machine'),
  exact('Kiểm tra bộ cập nhật trên máy Kite', 'check the updater on the Kite machine'),
  exact('Xem nhật ký cập nhật trên máy Kite rồi chạy lại cập nhật',
    'review the update log on the Kite machine and run the update again'),
  [/^Khởi động lại dịch vụ (.+) trên máy Kite \(nhật ký máy Kite có chi tiết\)$/,
    (_s, unit) => `restart the ${unit} service on the Kite machine (the Kite machine log has details)`],
  exact('Kiểm tra sandbox trên máy Kite', 'check the sandbox on the Kite machine'),
  exact('Dựng lại sandbox trên máy Kite', 'rebuild the sandbox on the Kite machine'),
  exact('Cấp lại quyền ghi thư mục dữ liệu cho tài khoản chạy Kite trên máy Kite',
    'restore write access to the data directory for the account running Kite on the Kite machine'),
  exact('Sửa trên máy Kite theo kiểm tra này (chi tiết trong nhật ký máy Kite)',
    'fix this on the Kite machine following this check (details in the Kite machine log)'),
  exact('kiểm tra nhật ký máy Kite rồi thử lại', 'check the Kite machine log and try again'),
  exact('file nhật ký trên máy Kite', 'the log file on the Kite machine'),
  // app.py: chính kiểm tra hệ thống hỏng thì doctor trả một problem duy nhất.
  [/^không chạy được kiểm tra hệ thống \((.+)\)$/,
    (_s, type) => `could not run the system check (${type})`],
  // Fix đĩa đầy của doctor.py lọt lưới _DOCTOR_FIX_WEB của tầng web (lệnh
  // "kite cleanup" không khớp mẫu lệnh nào) nên tới trang nguyên văn.
  exact('kite cleanup (xem trước, rồi --yes); docker image prune; docker builder prune',
    'kite cleanup (preview first, then --yes); docker image prune; docker builder prune'),
  // stack.py: lỗi đọc trạng thái kite-stack thành detail của kiểm tra cập nhật.
  exact('chưa có trạng thái từ kite-stack (dịch vụ cập nhật chưa chạy lần nào)',
    'no state from kite-stack yet (the updater service has never run)'),
  // Kết quả là một từ (rolled_back/failed) — (.+) tham lam nuốt cả message.
  [/^lần cập nhật cuối: (\S+): (.*)$/s, (_s, r, m) => `last update: ${r}: ${translateBeText(m)}`],
  // deploy/stack/kite_stack.py: message của lần cập nhật/restart hỏng nằm
  // trong "lần cập nhật cuối: ..." ở trên (dịch đệ quy từng khung).
  [/^không tải được image: (.*)$/s, (_s, e) => `could not download the image: ${translateBeText(e)}`],
  [/^bản (\S+) đã lỗi lúc thử trước; chờ bản sau \(hoặc kite-stack update --force\)$/,
    (_s, rev) => `release ${rev} already failed on a previous attempt; wait for the next release (or kite-stack update --force)`],
  [/^bản mới bị từ chối, bản đang chạy giữ nguyên: (.*)$/s,
    (_s, why) => `the new release was refused, the running release is unchanged: ${translateBeText(why)}`],
  [/^(\S+) không có digest của (\S+) \(image dựng tại chỗ\?\)$/,
    (_s, ref, repo) => `${ref} has no digest for ${repo} (image built locally?)`],
  exact('máy chưa cài cosign: cài cosign rồi chạy lại, hoặc tắt KITE_VERIFY_IMAGE_SIGNATURES trong stack.env',
    'cosign is not installed on this machine: install cosign and run again, or turn off KITE_VERIFY_IMAGE_SIGNATURES in stack.env'),
  [/^(\S+) không đúng chữ ký của CI repo này: (.*)$/s,
    (_s, pinned, detail) => `${pinned} does not carry this repo's CI signature: ${detail}`],
  [/^bản mới không khỏe: (.*)$/s, (_s, detail) => `the new release is unhealthy: ${translateBeText(detail)}`],
  [/^bản (\S+) không khỏe: (.*?)(?:\nbản cũ cũng chưa khỏe: (.*))?$/s,
    (_s, rev, detail, back) => `release ${rev} is unhealthy: ${translateBeText(detail)}`
      + (back ? `\nthe old release is not healthy either: ${translateBeText(back)}` : '')],
  // Chi tiết sức khỏe container trong message cập nhật (nối bằng "; ",
  // kèm log container là dữ liệu máy ở đuôi). Đuôi "; {vấn đề tiếp}" dịch
  // đệ quy — mẫu khớp cả chuỗi ghép nên không được để sót phần sau.
  [/^([^;]+): lỗi \(exit (\d+)\)(.*)$/s,
    (_s, name, code, tail) => `${name}: failed (exit ${code})${healthTailEn(tail)}`],
  [/^([^;]+): chưa có container(.*)$/s,
    (_s, name, tail) => `${name}: no container yet${healthTailEn(tail)}`],
  [/^docker compose up lỗi: (.*)$/s, (_s, out) => `docker compose up failed: ${out}`],
  [/^mạng (\S+) có sẵn nhưng không --internal: xóa nó rồi chạy lại$/,
    (_s, net) => `network ${net} exists but is not --internal: delete it and run again`],
  [/^(.+)\.\.\. lỗi \((\d+)\): (.*)$/s, (_s, cmd, code, detail) => `${cmd}... failed (${code}): ${detail}`],
  exact('chưa có bản nào được cài (sudo kite-stack install)',
    'no release is installed yet (sudo kite-stack install)'),
  [/^kite-stack khác đang chạy( \(cập nhật hoặc khởi động lại\))?$/,
    () => 'another kite-stack is running (update or restart)'],
  [/^chỉ khởi động lại được: (.+)$/, (_s, list) => `only these can be restarted: ${list}`],
  // stack.py: không đọc được status.json (đường dẫn đã bị tầng web khử
  // thành "…"; phần lỗi là dữ liệu máy).
  [/^không đọc được (\S+): (.*)$/s, (_s, path, e) => `could not read ${path}: ${e}`],
  [/^đang chạy (.+?)(?:, tự cập nhật (bật|tắt))?$/,
    (_s, rev, auto) => `running ${rev}${auto ? `, auto-update ${auto === 'bật' ? 'on' : 'off'}` : ''}`],
  exact('không có unit systemd này trên máy (Kite chạy ngoài systemd)',
    'this systemd unit does not exist on the machine (Kite runs outside systemd)'),
  [/^nghe trên địa chỉ public (.+)$/, (_s, a) => `listening on a public address ${a}`],
  exact('chỉ cho nghe ở 127.0.0.1 hoặc mạng nội bộ', 'listen only on 127.0.0.1 or the internal network'),
  [/^nghe trên mọi địa chỉ \((.+)\)$/, (_s, w) => `listening on all addresses (${w})`],
  exact('Docker mở cổng thì tường lửa máy không chặn được: chỉ cho cổng nghe ở 127.0.0.1 và giữ cổng này đóng ở lớp mạng ngoài',
    'the machine firewall cannot block Docker-published ports: listen on 127.0.0.1 only and keep this port closed at the outer network layer'),
  [/^chỉ nội bộ \((.+)\)$/, (_s, w) => `internal only (${w})`],
  exact('chỉ container worker dùng Docker', 'only the worker container uses Docker'),
  exact('Cài Docker trên máy Kite (chưa có Docker); hoặc tắt sandbox trong cấu hình nếu không dùng sandbox',
    'install Docker on the Kite machine (Docker is not there yet); or turn the sandbox off in settings if you do not use it'),
  exact('Kiểm tra dịch vụ Docker trên máy Kite; tài khoản chạy Kite phải thuộc nhóm docker',
    'check the Docker service on the Kite machine; the account running Kite must belong to the docker group'),
  [/^server (.+)$/, (_s, v) => `server ${v}`],
  exact('không chạy được docker', 'could not run docker'),
  [/^(.+) internal \(không Internet\)$/, (_s, net) => `${net} internal (no Internet)`],
  [/^(.+) thiếu hoặc không internal$/, (_s, net) => `${net} missing or not internal`],
  exact('đã cài', 'installed'),
  exact('chưa cài: task chạy không có bản đồ code', 'not installed: tasks run without a code map'),
  [/^(.+): (\d+) bộ đã lưu$/, (_s, p, n) => `${p}: ${n} saved set${n === '1' ? '' : 's'}`],
  [/^(.+): chưa có \(tạo ở task đầu tiên\)$/, (_s, p) => `${p}: none yet (created at the first task)`],
  exact('không đọc được dung lượng đĩa dữ liệu', 'could not read the data disk capacity'),
  [/^Đĩa dữ liệu: còn ([\d.]+) GiB$/, (_s, f) => `data disk: ${f} GiB free`],
  [/^không tìm thấy lệnh (.+)$/, (_s, e) => `command not found: ${e}`],
  exact('Cài OpenCode trên máy Kite hoặc sửa đường dẫn OpenCode trong cấu hình',
    'install OpenCode on the Kite machine or fix the OpenCode path in settings'),
  [/^(.+) chưa có \(chỉ cần cho Harness²\)$/, (_s, p) => `${p} does not exist yet (only needed for Harness²)`],
]

function healthTailEn(tail: string): string {
  return tail.startsWith('; ') ? `; ${translateBeText(tail.slice(2))}` : tail
}

function workerGroupEn(label: string): string {
  return label.replace(/^Worker /, '')
}

function weekdayEn(day: string): string {
  return ({ CN: 'Sun', T2: 'Mon', T3: 'Tue', T4: 'Wed', T5: 'Thu', T6: 'Fri', T7: 'Sat' } as Record<string, string>)[day] ?? day
}

function metricLabelEn(label: string): string {
  return ({
    'chi phí ngày so với trần': 'daily cost vs cap',
    'chi phí tháng so với trần': 'monthly cost vs cap',
    'quota Kaggle đã dùng': 'Kaggle quota used',
    'chi phí tháng RunPod': 'RunPod monthly cost',
  } as Record<string, string>)[label] ?? label
}

function translateMissing(missing: string): string {
  return missing
    .replace(/^gói /, 'packages ')
    .replace('Chromium của Playwright', "Playwright's Chromium")
    .replace('KITE_BROWSER_EXECUTABLE không thực thi được: ', 'KITE_BROWSER_EXECUTABLE is not executable: ')
}

function translateSession(session: string): string {
  if (session === 'phiên trình duyệt chưa mở') return 'the browser session is not open'
  if (session === 'không hỏi được gateway về phiên trình duyệt đang chạy')
    return 'could not ask the gateway about the running browser session'
  const m = session.match(/^phiên trình duyệt (đang mở|chạy nền)(?: tại (.+))?$/)
  if (m) return `the browser session is ${m[1] === 'chạy nền' ? 'running in the background' : 'open'}${m[2] ? ` at ${m[2]}` : ''}`
  return session
}

/** Dịch một chuỗi BE (detail/last_error/thông điệp) theo mẫu; VI giữ nguyên. */
export function translateBeText(text: string | null | undefined): string | null {
  if (text == null) return null
  if (getLanguage() !== 'en' || !text) return text
  // Cụm worker của monitor_api nối nhiều phần bằng "; " — dịch từng phần.
  if (text.includes('; ') && !RULES.some(([re]) => re.test(text))) {
    const parts = text.split('; ').map((p) => translateBeText(p) ?? p)
    if (parts.some((p, i) => p !== text.split('; ')[i])) return parts.join('; ')
  }
  for (const [re, fn] of RULES) {
    const m = text.match(re)
    if (m) return fn(...m)
  }
  // Hậu tố thử-lại của gateway nằm cuối thông điệp lỗi runtime; phần lõi
  // dịch đệ quy (lõi có thể là câu BE, vd lỗi /status không phải dict).
  if (text.endsWith(' (đã thử lại 1 lần, vẫn lỗi)'))
    return `${translateBeText(text.slice(0, -' (đã thử lại 1 lần, vẫn lỗi)'.length))} (retried once, still failing)`
  // Phần worker trong chi tiết nhóm: "id: sống, đã nạp X, heartbeat cách đây Ns".
  const workerPart = text.match(/^(.+): (sống ở gateway|sống|chưa kết nối|gateway còn giữ bản ghi cũ)(.*)$/s)
  if (workerPart) {
    const [, id, state, rest] = workerPart
    const stateEn = ({ 'sống ở gateway': 'alive at the gateway', 'sống': 'alive', 'chưa kết nối': 'not connected', 'gateway còn giữ bản ghi cũ': 'the gateway still holds a stale record' } as Record<string, string>)[state]
    const restEn = rest
      .replace(/, đã nạp (.+?)(?=, \d+ đang chạy|, heartbeat|$)/, ', loaded $1')
      .replace(/, (\d+) đang chạy/, ', $1 running')
      .replace(/, heartbeat cách đây (\S+)s/, ', heartbeat $1s ago')
      .replace(' — không còn bật trong config, restart gateway để gỡ', ' — no longer enabled in config, restart the gateway to drop it')
    return `${id}: ${stateEn}${restEn}`
  }
  // MTP: hai nửa nối bằng "; " đã xử lý ở trên; từng nửa:
  const mtpOn = text.match(/^đã gắn (.+): model đó đoán token bằng MTP$/)
  if (mtpOn) return `attached ${mtpOn[1]}: that model drafts tokens with MTP`
  const mtpOff = text.match(/^chưa gắn (.+): model đó đoán bằng ngram-mod \(gắn ở Add Input nếu muốn thử MTP, rồi so tỷ lệ token được nhận ở dòng đoán trước\)$/)
  if (mtpOff) return `not attached ${mtpOff[1]}: that model drafts with ngram-mod (attach it under Add Input to try MTP, then compare the acceptance rate on the speculative-decoding line)`
  return text
}

/** Tên kiểm tra doctor sang EN (tiêu đề cảnh báo + ghi chú suy từ doctor). */
export function translateCheckName(name: string): string {
  if (getLanguage() !== 'en') return name
  const exactNames: Record<string, string> = {
    'cấu hình': 'config',
    'trình duyệt Kite': 'Kite browser',
    'giao diện web': 'web UI',
    'gateway': 'gateway',
    'kaggle CLI': 'Kaggle CLI',
    'temporal': 'Temporal',
    'cập nhật (kite-stack)': 'updates (kite-stack)',
    'docker': 'Docker',
    'sandbox image': 'sandbox image',
    'sandbox network': 'sandbox network',
    'bản đồ code (graphify)': 'code map (graphify)',
    'cache thư viện': 'library cache',
    'đĩa dữ liệu': 'data disk',
    'đĩa home': 'home disk',
    'opencode': 'OpenCode',
    'journal': 'journal',
    'harness2': 'Harness²',
  }
  if (exactNames[name]) return exactNames[name]
  const prefixes: [string, string][] = [
    ['máy thuê ', 'rented machine '],
    ['worker API ', 'API worker '],
    ['secret ', 'secret '],
    ['worker ', 'worker '],
    ['notebook ', 'notebook '],
    ['tự bật ', 'auto-start '],
    ['token ', 'token '],
    ['giữ ấm ', 'keep-warm '],
    ['quota GPU ', 'GPU quota '],
    ['MTP ', 'MTP '],
    ['đoán trước ', 'speculative decoding '],
    ['dịch vụ ', 'service '],
  ]
  for (const [vi, en] of prefixes) if (name.startsWith(vi)) return en + name.slice(vi.length)
  const port = name.match(/^cổng (\d+) \((.+)\)$/)
  if (port) return `port ${port[1]} (${port[2]})`
  return name
}
