# bot-tim-anh

Bot Discord tìm/lấy ảnh theo chủ đề, dữ liệu được crawl sẵn từ Pinterest và
lưu vào MongoDB. Bot CHỈ đọc từ MongoDB lúc user dùng lệnh — không cào
Pinterest trực tiếp nữa (đã bỏ hẳn, xem lý do ở mục Kiến trúc bên dưới).

## Kiến trúc

```
┌─────────────────┐   cron mỗi 2h    ┌──────────────┐   đọc random   ┌──────────────┐
│  GitHub Actions  │ ───────────────▶ │   MongoDB    │ ─────────────▶ │   bot.py     │
│  (crawl_job.py)  │   crawl & lưu    │  (Atlas)     │                │  (Railway)   │
└─────────────────┘                  └──────────────┘                └──────────────┘
```

- **`crawl_job.py`** — chạy định kỳ qua GitHub Actions (`.github/workflows/main.yml`),
  cào ảnh Pinterest theo từng category (tĩnh trong `categories.py` + category
  admin thêm qua Discord), lưu vào MongoDB (bỏ qua ảnh trùng URL nhờ unique
  index). Gửi cảnh báo qua Discord webhook nếu toàn bộ category lỗi hoặc có
  category sắp cạn ảnh. Ghi lại thời điểm crawl gần nhất — dùng để `bot.py`
  báo user biết còn khoảng bao lâu tới lần crawl kế tiếp khi 1 category hết ảnh.
- **Bot Discord** (deploy trên Railway, xem `Procfile`, điểm vào `bot.py`) —
  từ v1.13.0 mã nguồn được tách thành các module, KHÔNG đổi hành vi:

  | File | Nội dung |
  |---|---|
  | `bot.py` | Điểm vào: heartbeat, self-test, sự kiện (`on_ready`, `on_interaction`), bảng dispatch nút bấm, `bot.run()` |
  | `core.py` | Cấu hình, logging, đối tượng `bot` dùng chung, kiểm tra quyền/cooldown, cache chủ đề |
  | `viewer.py` | Lấy ảnh, phân trang (nút Trước/Sau/Báo lỗi/Lưu ảnh), prefetch, showcase view |
  | `cmd_images.py` | `/img`, `/random` |
  | `cmd_basic.py` | `/ping`, `/version`, `/stats` |
  | `cmd_categories.py` | `/addcategory`, `/editcategory`, `/removecategory`, `/migratecategories`, `/mergecategory` |
  | `cmd_admin.py` | `/cleanup`, `/config` |
  | `cmd_showcase.py` | `/showcase`, wizard `/setup` |

  Thêm lệnh mới: viết trong module `cmd_*.py` phù hợp (hoặc tạo module mới rồi
  `import` nó trong `bot.py` — chỉ cần import là lệnh tự đăng ký lên `core.bot`).
  Các module phụ thuộc theo 1 chiều `core` ← `viewer` ← `cmd_*` ← `bot` (không
  import vòng). Lệnh `/img`
  lấy ảnh NGẪU NHIÊN trong category đã chọn từ MongoDB (không theo thứ tự).
  Nếu category hết ảnh khả dụng, bot báo ngay cho user (kèm ước tính thời
  gian tới lần crawl kế tiếp) thay vì tự cào Pinterest ngay lúc đó — bot
  **từng** có cơ chế "fallback cào trực tiếp" khi DB hết ảnh, nhưng đã bỏ
  hẳn vì đây là nguồn gây timeout "không phản hồi kịp thời" khó lường (cào
  trực tiếp có thể mất tới hàng chục giây, trong khi nút bấm Discord không
  có chỉ báo "đang tải" rõ ràng cho việc chờ lâu như vậy). Nút Trước/Sau
  trong embed hoạt động vĩnh viễn (không hết hạn, kể cả sau khi bot restart)
  vì trạng thái được lưu trong MongoDB thay vì RAM. Có cooldown, giới hạn
  kênh/role theo từng server (`/config`), category có thể gắn cờ NSFW (chỉ
  dùng được ở kênh Age-Restricted), và lệnh quản trị dành riêng cho admin.
- **`db.py`** — kết nối MongoDB dùng chung cho cả `crawl_job.py` và `bot.py`.
  Có category tuỳ chỉnh (`custom_categories`, có field `nsfw`), phiên xem
  ảnh bền vững (`paginator_sessions`), cấu hình riêng theo server
  (`guild_configs`), metadata thời điểm crawl gần nhất (`meta`).
- **`pinterest_crawler.py`** — logic cào Pinterest (dùng endpoint nội bộ,
  không chính thức — xem cảnh báo trong docstring của file).
- **`keep_alive.py`** — mở 1 server Flask nhỏ để giữ bot "thức" trên các nền
  tảng free-tier cần ping HTTP định kỳ, có endpoint `/health` trả JSON
  (uptime + trạng thái kết nối MongoDB).

## Cài đặt local

```bash
python3 -m venv venv
source venv/bin/activate      # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

## Biến môi trường

| Biến | Bắt buộc ở | Mô tả |
|---|---|---|
| `DISCORD_TOKEN` | `bot.py` (Railway) | Token bot Discord |
| `MONGO_URI` | `bot.py` (Railway) **và** GitHub Actions Secret | Connection string MongoDB Atlas |
| `PORT` | `keep_alive.py` (Railway tự cấp) | Port cho server Flask giữ bot thức |
| `ADMIN_USER_IDS` | `bot.py` (Railway), tuỳ chọn | Danh sách Discord user ID admin, cách nhau bởi dấu phẩy. Mặc định sẵn 1 admin (`846332174734983219`) kể cả khi không set biến này. Admin bỏ qua cooldown + giới hạn kênh/role, và dùng được `/addcategory`, `/removecategory`, `/cleanup`. |
| `ALLOWED_CHANNEL_IDS` | `bot.py` (Railway), tuỳ chọn | **Mặc định toàn cục** khi 1 server chưa dùng `/config` để tự đặt riêng. Nếu set, lệnh ảnh chỉ dùng được ở các kênh này (ID, cách nhau bởi dấu phẩy). Để trống = không giới hạn kênh. Admin luôn bypass. |
| `ALLOWED_ROLE_IDS` | `bot.py` (Railway), tuỳ chọn | **Mặc định toàn cục**, tương tự trên nhưng cho role. Server nào đã tự cấu hình qua `/config` thì dùng cấu hình riêng, bỏ qua biến này. |
| `DISCORD_WEBHOOK_URL` | `crawl_job.py` (GitHub Actions Secret), tuỳ chọn | Webhook Discord để nhận cảnh báo khi crawl lỗi toàn bộ hoặc 1 category sắp cạn ảnh. Bỏ trống thì chỉ ghi log, không gửi cảnh báo. |
| `LOG_CHANNEL_ID` | `bot.py` (Railway), tuỳ chọn | ID kênh Discord nhận log lỗi tự động (mọi `logger.warning`/`logger.error` trong bot) + heartbeat ping mỗi 10 phút. Bỏ trống = tắt tính năng này, chỉ log ra Railway logs như trước. |

Tạo `MONGO_URI` ở 2 nơi riêng biệt vì đây là 2 môi trường chạy khác nhau:
- Railway → service `bot-tim-anh` → tab Variables (cho `bot.py`)
- GitHub repo → Settings → Secrets and variables → Actions (cho `crawl_job.py`)

`DISCORD_WEBHOOK_URL` (tuỳ chọn): tạo trong Discord ở kênh muốn nhận cảnh báo →
Server Settings → Integrations → Webhooks → New Webhook → copy URL → thêm vào
GitHub Actions Secret (không cần set trên Railway, chỉ `crawl_job.py` dùng).

## Chạy crawl job thủ công (test local qua Termux)

```bash
MONGO_URI="mongodb+srv://...ClusterName..." python crawl_job.py
```

**Lưu ý Termux + `mongodb+srv://`:** nếu gặp lỗi `cannot open /etc/resolv.conf`,
chạy trước 1 lần:
```bash
mkdir -p $PREFIX/etc
echo "nameserver 8.8.8.8" > $PREFIX/etc/resolv.conf
```

## Lọc ảnh rác khi crawl

`pinterest_crawler.py` loại: pin quảng cáo; pin có tiêu đề/mô tả chứa từ khoá ảnh
AI (`JUNK_TEXT_PATTERN`, không chặn chữ "ai" đứng riêng); ảnh cạnh ngắn dưới 400px
hoặc tỉ lệ cao/rộng ngoài 0.4–2.5. Pin thiếu field nào thì bỏ qua tiêu chí đó.
Log crawl ghi số ảnh bị loại theo từng lý do. Ảnh đã có sẵn trong kho không bị lọc.

## Phân trang Pinterest (bookmark)

`crawl_job.py` lưu lại `bookmark` (con trỏ phân trang, MongoDB collection
`meta`, `_id: "bookmark_<category_key>"`) sau mỗi lần crawl 1 category, và
dùng lại nó ở lần crawl kế tiếp để lấy **trang tiếp theo** thay vì luôn lấy
lại đúng trang đầu tiên. Nếu không làm vậy, crawl nhiều lần liên tiếp cho
cùng 1 category/keyword sẽ ngày càng trùng nhiều (top kết quả Pinterest cho
1 từ khóa cố định thay đổi rất chậm), tốn request mà không có ảnh mới tương
xứng. Khi Pinterest báo hết trang (`bookmark == "-end-"`), bookmark lưu lại
là `None` — lần crawl sau tự quay lại trang đầu (lúc đó top kết quả thường
đã đổi khác nên vẫn có ảnh mới).

## Chạy test

```bash
python -m unittest discover -s tests -v
```

Test dùng module giả thay cho Discord/MongoDB nên không cần token hay mạng.
GitHub Actions (`.github/workflows/ci.yml`) tự chạy chúng cùng bước biên dịch
và lint cơ bản mỗi khi push (kể cả `main`) hoặc mở PR.

## Chạy bot local

```bash
DISCORD_TOKEN="..." MONGO_URI="mongodb+srv://..." python bot.py
```

## Danh sách lệnh Discord

| Lệnh | Loại | Mô tả |
|---|---|---|
| `/img` | Slash | Chọn chủ đề (autocomplete, gõ để tìm), lấy 1 ảnh NGẪU NHIÊN trong chủ đề đó (nút Trước/Sau chuyển ảnh, hoạt động vĩnh viễn) |
| `!img <chủ_đề>` | Prefix | Vd: `!img meo`. Gõ sai/bỏ trống sẽ liệt kê chủ đề hợp lệ |
| `/random` | Slash | Lấy 1 ảnh ngẫu nhiên TRÊN TOÀN BỘ KHO (mọi chủ đề), không thiên vị chủ đề ít ảnh |
| `!random` | Prefix | Tương tự `/random` |
| `/album [chủ_đề] [số]` | Slash | Gửi 1–10 ảnh liền nhau (mặc định 5), bỏ trống chủ đề = trộn ngẫu nhiên. Mỗi ảnh 1 tin có nút 👍 / 👎, Lưu ảnh (ai cũng lưu được), Báo lỗi (người gọi lệnh hoặc admin) |
| `!album [chủ_đề] [số]` | Prefix | Tương tự, vd: `!album meo 10` |
| `/stats` | Slash | Thống kê chi tiết: tổng/khả dụng/TB số lần gửi/ảnh mới nhất mỗi chủ đề + lần crawl gần nhất |
| `!stats` | Prefix | Tương tự `/stats` |
| `/ping` | Slash | Xem độ trễ bot |
| `!ping` | Prefix | Xem độ trễ bot |
| `/version` | Slash | Xem số phiên bản hiện tại + mô tả ngắn (sửa trong `version.py`) |
| `!version` | Prefix | Tương tự `/version` |

**Cooldown:** người dùng thường bị giới hạn 8 giây/lần cho `/img`, `!img`,
`/random`, `!random`, `/album`, `!album`. Admin (`ADMIN_USER_IDS`) không bị giới hạn này.

**Nút Trước/Sau:** bấm được kể cả sau khi bot restart, vì trạng thái phiên
xem ảnh được lưu trong MongoDB (`paginator_sessions`) thay vì bộ nhớ RAM của
tiến trình bot. Từ v1.12.0 phiên tự bị xoá sau **90 ngày không bấm gì**
(`SESSION_TTL_DAYS` trong `db.py`, mỗi lần bấm Trước/Sau sẽ làm mới hạn) để
collection không phình mãi; nút trên tin nhắn cũ hơn mức đó sẽ báo "không tìm
thấy dữ liệu phiên" — dùng lại `/img` là được. Bảng showcase không bị ảnh
hưởng.

**Nút 🚫 Báo lỗi:** gỡ ảnh khỏi phiên và chuyển sang ảnh khác. Ảnh bị **xoá và
chặn vĩnh viễn** (collection `blocked_images`, không crawl lại) khi: admin bấm
nút này hoặc 👎 (1 lần, dùng được cả trong phiên của người khác), bot thấy link đã chết (HTTP
404/410), hoặc đủ **3 người khác nhau** cùng báo (`REPORT_DELETE_THRESHOLD`).
Chưa có lệnh bỏ chặn: muốn bỏ phải xoá document trong `blocked_images`. Tin nhắn
cũ sẽ có nút này sau lần bấm Trước/Sau đầu tiên.

**Nút 👍 / 👎 (v1.15.0):** ai thấy ảnh cũng bầu được, mỗi người 1 phiếu/ảnh (bấm
nút kia là đổi phiếu). Điểm = 👍 + 2 × số người "Lưu ảnh" − 👎. Khoảng 70% lượt
lấy ảnh ưu tiên ảnh có điểm từ 1 trở lên, còn lại ngẫu nhiên. Ảnh có từ 3 👎 và
👎 nhiều hơn 👍 thì ngừng gửi (không xoá). `/cleanup` không xoá ảnh được thích vì
gửi nhiều. Các hằng số nằm trong `db.py`.

**Ảnh tải trước (v1.12.0):** để nút "Sau" phản hồi nhanh, bot tải trước ảnh kế
tiếp nhưng chỉ *giữ chỗ* 10 phút (`RESERVE_MINUTES`); ảnh chỉ được tính là "đã
gửi" (tăng `sent_count`, bắt đầu cooldown 1 tiếng) khi người dùng thật sự bấm
tới nó. Ảnh chưa ai xem tự quay lại kho.

### Lệnh admin (chỉ `ADMIN_USER_IDS`)

| Lệnh | Loại | Mô tả |
|---|---|---|
| `/resetkho <XOA HET>`, `!resetkho XOA HET` | Slash/Prefix | Xoá toàn bộ ảnh, chủ đề, phiên xem, bảng showcase, trạng thái crawl. Không khôi phục được |
| `/addcategory <slug> <label> <keyword> [nsfw]` | Slash | Thêm chủ đề mới, có hiệu lực ngay. `nsfw` mặc định Không. Tự crawl ngay chủ đề này nếu lần crawl định kỳ gần nhất đã ≥ 1 tiếng trước |
| `!addcategory slug \| Label \| keyword [\| nsfw]` | Prefix | Tương tự, cú pháp phân cách bằng `\|`. Thêm `\| nsfw` ở cuối để đánh dấu NSFW |
| `/editcategory <slug> [label] [keyword] [nsfw]` | Slash | Sửa label/keyword/nsfw của chủ đề đã thêm qua `/addcategory` (bỏ trống phần nào để giữ nguyên) |
| `!editcategory slug \| Label mới \| keyword mới [\| nsfw mới]` | Prefix | Tương tự, để trống phần nào (giữa 2 dấu `\|`) để giữ nguyên |
| `/removecategory <slug>` | Slash | Xoá chủ đề đã thêm qua `/addcategory` (không xoá được category tĩnh trong `categories.py`) |
| `!removecategory <slug>` | Prefix | Tương tự |
| `/cleanup <chủ_đề>` | Slash | Dọn ảnh lỗi link (404...) và ảnh đã gửi ≥ 20 lần trong 1 chủ đề |
| `!cleanup <chủ_đề>` | Prefix | Tương tự |
| `/showcase <chủ_đề> [kênh]` | Slash | Đăng "bảng giới thiệu" 1 chủ đề vào kênh: ảnh mẫu + tag admin + nút "🎲 Bắt đầu" cho mọi người bấm. Chặn nếu chủ đề là NSFW mà kênh không phải Age-Restricted |
| `!showcase <chủ_đề> [#kênh]` | Prefix | Tương tự, kênh bỏ trống = kênh hiện tại |
| `/setup` | Slash | **Wizard thiết lập hàng loạt** — chọn nhiều chủ đề (hoặc "Chọn tất cả") cùng lúc, rồi lần lượt gán kênh cho từng chủ đề (chọn kênh có sẵn hoặc tạo kênh mới ngay trong wizard), tự động đăng showcase board vào đúng kênh khi xong. Xem chi tiết bên dưới |
| `/config <action> [kênh] [role]` | Slash | Cấu hình giới hạn kênh/role dùng lệnh ảnh **riêng cho server này** (xem mục "Cấu hình riêng theo server" bên dưới) |
| `!config <action> [#kênh/@role]` | Prefix | Tương tự |

## Showcase board — bảng giới thiệu chủ đề

`/showcase` tạo 1 embed cố định trong kênh (ảnh mẫu, tên chủ đề, tag admin
quản lý ở góc embed) kèm nút **"🎲 Bắt đầu"**. Ai bấm nút này sẽ nhận 1 embed
**riêng tư** (ephemeral — chỉ người bấm thấy) chứa 1 ảnh ngẫu nhiên của chủ
đề đó, kèm 3 nút:
- **◀** / **▶** — chuyển ảnh (giống `/img`, ảnh mới lấy random từ MongoDB)
- **💾 Lưu ảnh** — bot **gửi ảnh qua tin nhắn riêng (DM)** cho người bấm, kèm
  ghi chú (thêm định dạng/dung lượng ảnh nếu lấy được). Nếu người đó tắt
  nhận DM từ thành viên server, bot báo lý do lỗi ngay tại kênh (chỉ người
  bấm thấy được). Chỉ gửi DM ngay lúc đó — không lưu vào danh sách nào để
  xem lại sau.

Nút "Bắt đầu" trên showcase board hoạt động vĩnh viễn giống nút Trước/Sau
(không hết hạn, không phụ thuộc bot có restart hay không) — bạn chỉ cần đăng
1 lần, để đó lâu dài trong kênh.

## `/setup` — wizard thiết lập hàng loạt

Thay vì chạy `/showcase` từng chủ đề một, `/setup` cho phép thiết lập nhiều
chủ đề cùng lúc theo 2 bước:

1. **Chọn chủ đề:** bot liệt kê tất cả chủ đề hiện có (đánh số), hiện dropdown
   cho phép chọn nhiều chủ đề cùng lúc hoặc bấm **"✅ Chọn tất cả"**.
2. **Gán kênh cho từng chủ đề:** bot lần lượt hỏi từng chủ đề đã chọn —
   chọn 1 kênh có sẵn từ dropdown kênh, hoặc bấm **"➕ Tạo kênh mới"** (mở
   form nhập tên, đã điền sẵn tên chủ đề — sửa lại tuỳ ý trước khi tạo).
   Muốn nhanh gọn, bấm **"🚀 Tạo tất cả kênh còn lại"** để bot tự tạo kênh
   mới (tên = tên chủ đề) cho toàn bộ các chủ đề còn lại trong hàng đợi
   cùng lúc, không cần lặp lại thao tác cho từng chủ đề. Kênh mới tạo
   (dù tạo từng cái hay tạo tất cả) được gom vào 1 category kênh chung
   tên **"📸 Ảnh chủ đề"** (tự tạo lần đầu, các lần `/setup` sau tái sử
   dụng lại category này thay vì tạo trùng — đổi tên category ở constant
   `SETUP_CHANNEL_CATEGORY_NAME` trong `bot.py` nếu muốn).

Sau khi gán đủ kênh cho tất cả chủ đề đã chọn, bot tự động đăng showcase
board (giống `/showcase`) vào đúng kênh tương ứng cho từng chủ đề, rồi báo
kết quả tổng kết. Chủ đề NSFW mà bạn gán vào kênh không phải Age-Restricted
sẽ tự động bị bỏ qua (có ghi rõ lý do trong kết quả).

**Lưu ý quyền:** để dùng được "➕ Tạo kênh mới" (và tự tạo category kênh
"📸 Ảnh chủ đề" lần đầu), bot cần quyền **Manage Channels** trong server
(Server Settings → Roles → role của bot → bật "Manage Channels"). Thiếu
quyền này, bot vẫn dùng được phần chọn kênh có sẵn bình thường; riêng nút
tạo kênh mới sẽ báo lỗi, hoặc nếu tạo được kênh nhưng không tạo được
category thì kênh vẫn được tạo bình thường (chỉ là nằm ngoài category,
không nằm trong nhóm).

## Thêm/sửa chủ đề (category)

2 cách:
1. **Qua Discord (khuyên dùng, không cần deploy lại):** admin dùng
   `/addcategory` hoặc `!addcategory`. Lưu trong MongoDB (`custom_categories`).
   Nếu lần crawl định kỳ gần nhất đã ≥ 1 tiếng trước (hoặc chưa từng crawl),
   bot sẽ **tự crawl ngay** category này để có ảnh dùng luôn, không phải chờ
   tới chu kỳ crawl tiếp theo (2 tiếng). Dùng `/editcategory` để sửa lại
   label/keyword sau này nếu cần.
2. **Sửa code:** sửa trực tiếp dict `CATEGORIES` trong `categories.py` rồi
   deploy lại. Category kiểu này không sửa/xoá được qua `/editcategory` hay
   `/removecategory`.

Lưu ý: Discord autocomplete giới hạn tối đa 25 gợi ý hiển thị cùng lúc (gõ để
lọc bớt nếu có nhiều hơn 25 category).

## Cấu hình riêng theo server (`/config`)

Nếu bot có mặt ở nhiều server, mỗi server có thể tự đặt giới hạn kênh/role
riêng bằng `/config`, không ảnh hưởng tới server khác:

| Action | Mô tả |
|---|---|
| `view` | Xem cấu hình hiện tại của server này |
| `add_channel` / `remove_channel` | Thêm/xoá 1 kênh khỏi danh sách cho phép |
| `clear_channels` | Xoá hết giới hạn kênh (dùng được ở mọi kênh) |
| `add_role` / `remove_role` | Thêm/xoá 1 role khỏi danh sách cho phép |
| `clear_roles` | Xoá hết giới hạn role (ai cũng dùng được) |

Server nào **chưa từng dùng `/config`** sẽ dùng `ALLOWED_CHANNEL_IDS`/
`ALLOWED_ROLE_IDS` từ biến môi trường Railway làm mặc định (giữ tương thích
ngược). Ngay khi server đó chạy `/config add_channel` hoặc `add_role` lần
đầu, cấu hình riêng của server sẽ thay thế hoàn toàn mặc định toàn cục cho
server đó — các server khác không bị ảnh hưởng. Từ v1.11.1, "thay thế hoàn
toàn" cũng áp dụng cho cả kênh lẫn role (đặt riêng kênh mà không đặt role =
không giới hạn role) và `clear_channels`/`clear_roles` thật sự bỏ giới hạn,
không quay về biến môi trường nữa.

## Nội dung bị cấm

Bot không nhận, không hiển thị và không crawl chủ đề/từ khoá/pin liên quan đến trẻ
vị thành niên (`safety.py`). Bộ lọc chỉ đọc chữ, admin vẫn phải tự kiểm tra ảnh.

## Chủ đề NSFW

Category có thể đánh dấu `nsfw: True` (qua `/addcategory`/`/editcategory`,
hoặc sửa trực tiếp `categories.py`). Category NSFW:
- Không xuất hiện trong kết quả `/random`/`!random` nếu kênh gọi lệnh chưa
  được Discord đánh dấu **Age-Restricted**.
- `/img`, `!img` và `/showcase`, `!showcase` từ chối phục vụ/đăng category
  NSFW ở kênh không phải Age-Restricted.
- Nút "Bắt đầu" trên showcase board kiểm tra lại NSFW ngay lúc bấm (không
  chỉ lúc đăng board), phòng trường hợp kênh bị đổi trạng thái NSFW sau đó.

Tất cả category có sẵn trong `categories.py` hiện đang để `nsfw: False` mặc
định — tự sửa lại `True` cho category nào bạn thấy cần giới hạn kênh.

Phiên xem ảnh đã gửi từ trước cũng được kiểm tra lại khi bấm nút (từ
v1.13.1): chủ đề vừa bị gắn NSFW thì không xem tiếp được ở kênh thường, còn
phiên `/random` tự bỏ qua ảnh của chủ đề đã xoá hoặc không còn được phép.

## Khi 1 category hết ảnh khả dụng

`bot.py` **không** tự cào Pinterest trực tiếp khi hết ảnh — chỉ đọc từ
MongoDB. Nếu category đó hết ảnh khả dụng lúc user dùng lệnh, bot báo lỗi
ngay kèm ước tính thời gian tới lần `crawl_job.py` kế tiếp (dựa vào
`last_crawl_time` lưu trong DB + chu kỳ `CRAWL_INTERVAL_HOURS` = 2 tiếng,
khớp lịch cron trong `.github/workflows/main.yml`), ví dụ: *"Lần crawl kế
tiếp khoảng 45 phút nữa"*.

(Circuit breaker + fallback cào trực tiếp Pinterest lúc user đang chờ đã bị
bỏ hẳn khỏi `bot.py` — từng là nguồn gây timeout "không phản hồi kịp thời"
khó lường, có thể mất tới hàng chục giây trong khi nút bấm Discord không có
chỉ báo "đang tải" rõ ràng cho việc chờ lâu như vậy. `pinterest_crawler.py`
giờ chỉ còn được `crawl_job.py` dùng, chạy nền qua GitHub Actions.)

## Giám sát

- **Health check:** `GET /health` trên URL Railway của bot trả JSON
  `{"status": "ok"|"degraded", "uptime_seconds": ..., "mongo": "ok"|"error: ..."}`.
  `GET /` (route gốc) vẫn giữ nguyên để phục vụ mục đích ping giữ bot thức.
- **Cảnh báo crawl job:** nếu set `DISCORD_WEBHOOK_URL`, bạn sẽ nhận tin nhắn
  Discord khi: (a) toàn bộ category crawl lỗi trong 1 lần chạy, hoặc (b) 1
  category còn dưới 5 ảnh khả dụng (sắp hết ảnh trước lần crawl kế tiếp).
- **Kênh log Discord (`LOG_CHANNEL_ID`):** nếu set, mọi `logger.warning()` /
  `logger.error()` trong `bot.py` (lỗi DB, lỗi đồng bộ lệnh, ảnh chậm bất
  thường...) tự động được gửi vào kênh này — kèm icon 🟡 (warning) / 🔴
  (error) — ngoài việc vẫn in ra Railway logs như bình thường. Đây là kênh
  riêng cho vận hành/debug, khác với `DISCORD_WEBHOOK_URL` (chỉ dành cho
  crawl job).
- **Heartbeat ping (`LOG_CHANNEL_ID`):** bot gửi 1 embed "Bot đang hoạt động"
  kèm độ trễ vào kênh log ngay lúc khởi động, rồi lặp lại mỗi 10 phút. Mỗi
  lần gửi ping mới, tin ping CŨ sẽ bị xoá trước — kênh log chỉ luôn có đúng 1
  tin ping mới nhất, không bị trôi bởi hàng loạt tin ping cũ.
- **Self-test soak (`LOG_CHANNEL_ID`) — HIỆN ĐANG TẮT:** bot tự đăng 1 embed
  ảnh (giống `/img`, tiêu đề `[self-test]`) lúc khởi động, mỗi 10 giây tự
  đọc MongoDB (`db.peek_random_image`, không đánh dấu `last_sent_at` nên
  không cạnh tranh ảnh với user thật) + tự sửa tin nhắn, đo timing 2 bước
  đó. Đã dùng để chẩn đoán xong (xác nhận MongoDB ổn định, phát hiện + sửa
  bug URL ảnh dài >2048 ký tự) nên tạm tắt (comment dòng `self_test_loop.start()`
  trong `on_ready()`) — bật lại dễ dàng nếu cần điều tra thêm. **Lưu ý quan
  trọng đã rút ra:** self-test loại này KHÔNG đo được tốc độ thật của
  `interaction.response.defer()` (bot không thể tự tạo interaction để gọi
  hàm này), chỉ đo được `message.edit()` thường — 2 API endpoint khác nhau
  của Discord, có thể có tốc độ khác nhau. Xem mục `_timed_defer()` bên dưới
  để đo đúng cái cần đo.
- **`_timed_defer()` — đo timing THẬT của defer():** dùng chung cho toàn bộ
  12 lệnh gọi `interaction.response.defer()` trong bot (mọi slash command +
  mọi nút bấm). Log **mọi lần gọi** ở mức INFO (`[defer] OK: 340ms`), cảnh
  báo WARNING nếu vượt `DEFER_SLOW_THRESHOLD_SECONDS = 1.0` giây
  (`[defer] Chậm bất thường: 1.85s`), và log riêng nếu interaction hết hạn
  trước khi kịp defer (`[defer] Interaction đã hết hạn...`). Đây là cách
  đúng để xác nhận defer() có phải nguồn gây "không phản hồi kịp thời" hay
  không — dựa trên dữ liệu thật từ production, không suy luận gián tiếp.
- **Tự chữa lành URL ảnh xấu:** `crawl_job.py` chặn URL không hợp lệ ngay
  lúc crawl (`db.is_valid_image_url` — kiểm tra độ dài ≤ 2048, đúng scheme
  http/https, không có khoảng trắng), không cho lưu vào DB từ đầu. Với URL
  xấu đã lỡ nằm sẵn trong DB từ trước, `_fetch_next_image_url` trong
  `bot.py` (dùng chung cho `/img`, `/random`, Trước/Sau, showcase) tự phát
  hiện + xoá + thử ảnh khác (tối đa 3 lần) — user thật không bao giờ thấy
  lỗi 400 "Invalid Form Body" của Discord nữa.
- **Hiệu năng lấy ảnh:** mỗi lần `/img`/`/random` lấy ảnh, bot đo thời gian
  đọc MongoDB, tự cảnh báo (và gửi vào kênh log nếu bật) nếu chậm bất
  thường (> 3s) — giúp xác định chỗ nghẽn khi bot phản hồi chậm. Category
  (bao gồm cả category admin thêm qua Discord) được cache 30 giây để giảm
  số lần truy vấn MongoDB lặp lại không cần thiết.
- **Log chậm cho MỌI lệnh MongoDB (`db.py`):** ngoài phần đo riêng cho
  `/img`/`/random` ở trên, mọi hàm trong `db.py` (kể cả những chỗ chưa có đo
  riêng như đọc showcase board, đọc config server...) đều tự động log
  `WARNING` nếu lệnh Mongo đó chạy quá 500ms — chỉnh ngưỡng ở hằng số
  `SLOW_QUERY_THRESHOLD_MS` đầu file `db.py`. Dùng để xác nhận MongoDB
  Atlas/độ trễ mạng có phải nguyên nhân khi nghi ngờ bot bị timeout, thay vì
  đoán mò. Hàm nhanh (đa số trường hợp bình thường) không log gì cả, tránh
  làm ồn log.
- **Làm nóng kết nối MongoDB lúc khởi động:** kết nối Mongo lần đầu sau khi
  restart tốn 3+ giây (TLS handshake + tra cứu SRV DNS của Atlas) — nếu để
  xảy ra lười biếng lúc có người bấm nút đầu tiên, dễ gây timeout "không
  phản hồi kịp thời" dù code đã `defer()` đúng thứ tự. Bot tự làm nóng kết
  nối này ngay trong `on_ready()` (chạy nền, không chặn các bước khởi động
  khác), log "Đã làm nóng kết nối MongoDB..." xác nhận xong.
- **Backup MongoDB:** không nằm trong code — bật ở phía MongoDB Atlas
  (Atlas → cluster → Backup) nếu cần, Atlas hỗ trợ backup tự động định kỳ.

## Deploy

- **Bot**: Railway. Tự nhận diện `Procfile` (`web: python3 bot.py`) qua
  Railpack (builder mặc định của Railway) — lưu ý tên file phải viết hoa
  chữ P (`Procfile`), viết thường (`procfile`) sẽ không được nhận diện,
  khiến Railway tự đoán sai thành `gunicorn main:app` và crash. Trước đây
  bot chạy trên Render (Start Command set thủ công trong dashboard, không
  đọc `Procfile`) — đã chuyển hẳn sang Railway vì CPU ổn định hơn nhiều so
  với gói Free của Render (chỉ 0.1 vCPU cố định). `keep_alive.py` mở server
  Flask ở `$PORT` (Railway tự cấp) để phục vụ endpoint `/health` + `/`.
- **Crawl job**: GitHub Actions, tự chạy theo lịch cron trong
  `.github/workflows/main.yml` (mặc định mỗi 2 tiếng), hoặc trigger thủ công
  qua tab Actions (`workflow_dispatch`). Lưu ý: GitHub Actions cron chỉ chạy
  theo giờ đồng hồ cố định, không hỗ trợ kiểu "2 tiếng sau khi lần trước
  chạy xong" — do job chạy rất nhanh (15-40 giây) nên chênh lệch giữa 2 cách
  tính là không đáng kể trong thực tế. Từ v1.11.1 workflow **không còn chạy
  khi push lên `main`** (trước đây mỗi lần deploy đều kích hoạt thêm 1 lần
  crawl ngoài lịch). Giữa 2 request Pinterest liên tiếp, `crawl_job.py` nghỉ
  ngẫu nhiên 1–3 giây (`REQUEST_DELAY_MIN/MAX_SECONDS`) để giảm nguy cơ bị
  chặn IP. **Lưu ý:** GitHub tự tắt workflow theo lịch (cron) nếu repo không
  có hoạt động nào trong 60 ngày — nếu thấy crawl ngừng chạy, vào tab Actions
  bấm bật lại workflow (hoặc đơn giản là có 1 commit/push mới vào repo).
