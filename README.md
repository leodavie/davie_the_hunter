# 🎯 AI Job Radar

Bot cá nhân nhẹ, ổn định, quét công việc mới mở mảng **AI Training / Generalist / RLHF / Paid Assessment** dành cho người làm remote từ **Việt Nam** và đẩy thông báo sạch về **Telegram**.

## ✨ Tính năng chính
- **100% Nguồn công khai (Không đăng nhập tài khoản, không cần Playwright nặng):**
  - **AI Marketplaces:** Quét trực tiếp API JSON công khai của **Mercor Explore** (`work.mercor.com/explore`) và **Micro1** (`micro1.ai/jobs` kèm kiểm tra danh sách quốc gia hợp lệ trong JSON-LD trang chi tiết).
  - **Reddit RSS:** `r/beermoneyglobal`, `r/mercor_ai`, `r/outlier_ai`, `r/Alignerr`, `r/DataAnnotationTech`.
  - **Public ATS API:** Hỗ trợ sẵn **Greenhouse**, **Lever**, **Ashby** (`Scale AI`, `Invisible`, `Toloka`, `Snorkel AI`, `Surge AI`, `RWS TrainAI`...).
- **Chống trùng & chống spam lần chạy đầu (`--seed`):** Lưu lịch sử vào `data/seen_jobs.json` (tự động giới hạn dung lượng để không làm nặng Git repo).
- **Bộ lọc 2 lớp cực gắt:**
  - **Lớp 1 (Code thuần):** Chặn ngay bài chứa từ khóa lùa gà / giới hạn khu vực (`DM me`, `inbox me`, `WhatsApp`, `comment interested`, `US only`, `US residents only`, `W2 only`, `UK only`), lọc bỏ job văn phòng nội bộ trên ATS, và **tự động cắt sạch đuôi referral** (`?ref=`, `?referral=`, `via=`, `referralCode=`...) kèm gắn cờ cảnh báo `has_ref = True`.
  - **Lớp 2 (Gemini `gemini-3.5-flash-lite` Structured Output):** Chấm điểm `1–10` theo chuẩn JSON, chỉ gửi Telegram khi **`score >= 7` và `vn_eligible == true`**.
- **Tự động 24/7 miễn phí:** Chạy định kỳ mỗi 30 phút trên **GitHub Actions** và tự động commit `data/seen_jobs.json`.

---

## 🚀 Cài đặt & Chạy trên máy cá nhân

### 1. Cài đặt thư viện
Yêu cầu Python 3.11 trở lên:

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Cấu hình biến môi trường
Sao chép `.env.example` thành `.env` và điền thông tin của bạn:

```bash
cp .env.example .env
```

- `GEMINI_API_KEY`: Lấy miễn phí tại [Google AI Studio](https://aistudio.google.com/apikey).
- `TELEGRAM_BOT_TOKEN`: Tạo bot qua [@BotFather](https://t.me/BotFather) trên Telegram (lệnh `/newbot`).
- `TELEGRAM_CHAT_ID`: Nhắn 1 tin bất kỳ cho bot vừa tạo, sau đó lấy `chat_id` qua [@userinfobot](https://t.me/userinfobot) hoặc mở `https://api.telegram.org/bot<TOKEN>/getUpdates`.

### 3. Các chế độ chạy

```bash
# 1) Chạy thử toàn bộ hoặc chỉ riêng nguồn mới (không gửi Telegram, không ghi seen_jobs.json)
python main.py --dry-run
python main.py --dry-run --only-sources mercor_explore,micro1 --max-ai-calls 10

# 2) QUAN TRỌNG - Khởi tạo lần đầu tiên (lưu toàn bộ job cũ hiện có để tránh spam hàng trăm tin)
python main.py --seed

# 3) Chạy chính thức (chỉ chấm điểm và báo Telegram các job hoàn toàn mới)
python main.py
```

---

## ☁️ Triển khai tự động 24/7 lên GitHub Actions

1. Tạo một GitHub Repository mới (khuyên dùng **Private repo** hoặc **Public repo** đều chạy tốt) và push toàn bộ mã nguồn lên.
2. Vào **Settings** → **Secrets and variables** → **Actions** → bấm **New repository secret** và thêm đủ 3 biến sau:
   | Tên Secret | Giá trị |
   | :--- | :--- |
   | `GEMINI_API_KEY` | API Key từ Google AI Studio |
   | `TELEGRAM_BOT_TOKEN` | Token từ `@BotFather` |
   | `TELEGRAM_CHAT_ID` | ID cuộc trò chuyện nhận tin (ví dụ: `123456789` hoặc `-100...`) |
3. **Chạy `--seed` lần đầu ngay trên GitHub:**
   - Mở tab **Actions** → chọn workflow **AI Job Radar** ở cột trái.
   - Bấm **Run workflow** → tích chọn ô **`Chạy chế độ --seed`** → bấm nút xanh **Run workflow**.
   - Action sẽ nạp toàn bộ job cũ hiện tại vào `data/seen_jobs.json` và commit lại vào repo mà không gửi tin nhắn nào.
4. Xong! Từ thời điểm đó, cứ mỗi **30 phút** GitHub Actions sẽ tự quét và bắn kèo ngon (`score >= 7` & hợp lệ từ Việt Nam) về Telegram của bạn.

> **Lưu ý về Reddit trên GitHub Actions:** Đôi khi dải IP máy chủ đám mây của GitHub bị Reddit chặn RSS tạm thời (`HTTP 429`). Bot đã được thiết kế cô lập lỗi: nếu Reddit chặn ở phiên đó, bot chỉ ghi log cảnh báo nhẹ và vẫn quét bình thường toàn bộ các cổng ATS (`Mercor`, `Surge AI`, `Scale AI`, `Invisible`, `Toloka`, `RWS`...).

---

## 🔧 Thêm / Bớt công ty quét trong `sources.json`

Bạn chỉ cần mở file `sources.json` và thêm slug tên công ty vào đúng hệ thống ATS tương ứng (`greenhouse`, `lever`, hoặc `ashby`):
- Link tuyển dụng dạng `job-boards.greenhouse.io/tencongty` → thêm vào `"greenhouse"`.
- Link tuyển dụng dạng `jobs.lever.co/tencongty` → thêm vào `"lever"`.
- Link tuyển dụng dạng `jobs.ashbyhq.com/tencongty` → thêm vào `"ashby"`.
