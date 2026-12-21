# AKIRA PARTNERS — Báo cáo Fix lỗi & Nâng cấp tự động (21/12/2026)

> **Tóm tắt nhanh:** Đã tìm ra nguyên nhân gốc khiến `/morning` và terminal lỗi, sửa sạch, xây dựng thêm 3 tính năng lớn (Bot Telegram 2 chiều, Phân tích & ghim tin từ URL có hỗ trợ `playwright-cli`, và Hệ thống Biểu đồ 19 ngành ICB + Treemap Khối ngoại + Nhận định định lượng giống ảnh 3–4–5), bổ sung unit test và xác minh **31/31 test pass (0.32s)** cùng **0 lỗi tràn khung DOM**.

---

## 1. Nguyên nhân gốc tại sao trước đó không chạy được

1. **Gõ `/start`, `/morning`, `/make morning` trong Telegram không thấy bot trả lời (Ảnh 1):**
   - Kiểm tra trực tiếp Bot API (`getMe` = `@Stockmarketanalyzerdailybot`, `getWebhookInfo` = trống, `getUpdates` có đúng 3 tin đang chờ `613254219..613254221` khớp `TELEGRAM_CHAT_ID`).
   - Nguyên nhân: trước đó repo chỉ có hàm đẩy 1 chiều (`sendPhoto`/`sendMessage` chạy theo lịch GitHub Actions), **chưa có tiến trình bot lắng nghe lệnh (`getUpdates`)**.
2. **Terminal VS Code báo `ValueError: Missing TELEGRAM_BOT_TOKEN` (Ảnh 2):**
   - Lệnh `uv run python -m src.morning --send-telegram` trước đó được chạy trước khi `.env` được nạp tự động (`src/telegram.py` chỉ đọc `os.environ`).
   - Đã khắc phục triệt để: `src/telegram.py` nay tự nạp `.env` bằng stdlib (không ghi đè biến môi trường/GitHub Secrets có sẵn), kèm `Makefile` để chạy 1 lệnh ngắn như `npm run dev`.

---

## 2. Những gì đã sửa & nâng cấp mới (Độ chắc chắn >90%, 100% số liệu thật)

### A. Lệnh ngắn 1 dòng & Tự nạp `.env`
- **[src/telegram.py](src/telegram.py):** Thêm `_load_dotenv()` và `_resolve_credentials()` tự nạp `.env` an toàn cho cả `send_report_telegram` lẫn `send_text_telegram`.
- **[Makefile](Makefile):**
  - `make dev` (hoặc `make bot`): bật bot Telegram tương tác 2 chiều.
  - `make morning` / `make midday` / `make eod`: gửi ngay 3 bản tin tương ứng (thêm `FORCE=1` để gửi lại trong ngày).
  - `make chart`: tạo & gửi biểu đồ 19 nhóm ngành + Treemap khối ngoại + nhận định định lượng.
  - `make url URL="..."` / `make addnews URL="..."`: phân tích (và ghim) 1 đường link bài báo ngay từ terminal.
  - `make test`: chạy toàn bộ `uv run pytest -v`.

### B. Bot Telegram tương tác 2 chiều ([src/bot.py](src/bot.py))
- Đã đăng ký sẵn **9 lệnh slash** lên menu Telegram (`setMyCommands` trả `ok=True`) cho `@Stockmarketanalyzerdailybot`:
  - `/morning` (hỗ trợ cả `/make morning`) → tổng hợp & gửi ngay bản tin sáng.
  - `/midday` → gửi tóm tắt 5 dòng hết phiên sáng từ SSI live (nếu chưa mở cửa thì báo rõ lý do & gợi ý `/chart`).
  - `/chart [live|eod|YYYY-MM-DD]` → xuất ảnh `docs/chart-latest.png` + bài nhận định kiểu ảnh 4.
  - `/eod [YYYY-MM-DD]` → chạy báo cáo chốt phiên HOSE (nếu VNDirect chưa chốt phiên mới thì tự động báo rõ & gửi lại ảnh chốt gần nhất thay vì im lặng).
  - `/news <url>` **hoặc dán thẳng bất kỳ link `http/https` nào** → tự đọc bài báo, trích số liệu nguyên văn, gắn mã CP/ngành ICB/MA20 từ cache và trả về đánh giá nhanh.
  - `/addnews <url>` → phân tích + ghim link vào `data/custom_news.json` để tự động ưu tiên lên đầu bản tin sáng hôm sau.
  - `/snap <url>` → dùng **`playwright-cli`** mở trang, tự tắt popup thông báo ("Để sau") và chụp ảnh màn hình web/chart gửi kèm tóm tắt về Telegram.
  - `/status` → báo trạng thái lần gửi gần nhất của cả 3 luồng & số tin URL đang ghim.
  - `/help` / `/start` → xem danh sách lệnh.
- **Bảo mật & Chống spam:** Chỉ phản hồi đúng `TELEGRAM_CHAT_ID` trong `.env` (bỏ qua toàn bộ người lạ), tự bỏ qua tin nhắn tồn đọng quá 10 phút khi khởi động lại (`max_age=600`), lưu offset vào `state/bot_offset.json` (đã đưa vào `.gitignore`).

### C. Phân tích & Ghim tin từ Link URL ([src/news_url.py](src/news_url.py) + hook [src/morning.py](src/morning.py))
- **Chống SSRF:** Chỉ cho phép `http/https` trỏ tới IP công khai (chặn `localhost`, `127.0.0.1`, `169.254.169.254`, `192.168.x.x`, `10.x.x.x`).
- **2 tầng tải trang:** Ưu tiên `httpx` siêu nhanh; nếu trang render bằng JS (như FireAnt) hoặc cần chụp ảnh (`--screenshot`) thì tự chuyển sang **`playwright-cli`** (chạy trong thư mục tạm `tempfile`, tự đóng session trong `finally`, không để rác `.playwright-cli/`, tự bấm `"Để sau"`/`Escape` để ẩn popup quảng cáo/thông báo trước khi chụp!).
- **100% chuẩn số liệu (không bịa bằng LLM):**
  - Trích nguyên văn tiêu đề, thời gian đăng, và tối đa 3 câu chứa số liệu gốc (`%`, `tỷ`, `triệu`, `USD`, `cổ phiếu`...).
  - Tự lọc mã CP VN hợp lệ theo `data/cache/` (chặn `USD`, `FED`, `ETF`, `TP.HCM`, `VNPAY-POS`), tra ngành ICB cấp 2 + giá/MA20/GTGD phiên gần nhất từ cache 5 năm.
  - Gắn nhãn đánh giá minh bạch theo quy tắc sự kiện (Cổ tức, KQKD, Phát hành/Pha loãng, Giao dịch nội bộ, Pháp lý, Vĩ mô) và ghi cảnh báo kiểm chứng nếu bài không có số liệu cụ thể.
- **Tích hợp bản tin sáng (`src/morning.py`):** Đọc thêm `data/custom_news.json` (ưu tiên `pinned`), đồng thời **bắt và sửa luôn 3 lỗi nhận nhầm mã/tin nhiễu** phát hiện khi audit bản tin sáng `21/12/2026`:
  - Chặn từ ghép có gạch nối như `VNPAY-POS` bị nhận nhầm thành mã `POS`.
  - Bổ sung `"giá vàng hôm nay"` và `"phòng chờ sân bay"` vào `NOISE_PATTERNS` để không nhận nhầm bài SEO vàng/ngân hàng vào mục Doanh nghiệp.

### D. Biểu đồ 19 Nhóm Ngành + Treemap Khối Ngoại + Nhận định giống Ảnh 3, 4, 5 ([src/market_chart.py](src/market_chart.py), [templates/market_chart.html](templates/market_chart.html))
- **Tái tạo hệ thống phân tích cốt lõi của FiinTrade bằng 100% nguồn miễn phí & số liệu thật (0 đồng, chạy cả local lẫn CI):**
  1. **Bảng & Biểu đồ thanh phân kỳ 19 nhóm ngành ICB cấp 2:** `% thay đổi` trọng số GTGD, `GT khớp (tỷ)`, và tỷ lệ **`KL khớp / KL TB 5 phiên`** tính trực tiếp từ cache 5 năm `data/cache/prices/` (tô đậm gạch chân các ngành đột biến thanh khoản — ví dụ phiên `18/12/2026` đã kiểm chứng chéo `Y tế 72.69x` đến từ việc `DCL` được giải cứu `18,43 triệu cp` so với TB 5 phiên sàn trước đó `~84k cp`, hoàn toàn là số thật!).
  2. **Treemap Khối ngoại Top 12 Mua ròng & Top 12 Bán ròng:** Vẽ bằng inline SVG thuần (không cần JS/CDN ngoài), diện tích tỷ lệ `|GTNN ròng|`, màu theo `% giá` (tím trần, xanh tăng, vàng tham chiếu, đỏ giảm).
  3. **Bảng Khối ngoại theo 19 nhóm ngành cấp 2:** Top 5 ngành mua ròng & Top 5 ngành bán ròng kèm mã tiêu biểu.
  4. **Đường diễn biến VNINDEX khung 15 phút:** Từ `dchart-api.vndirect.com.vn` (tính luôn `% khối lượng cùng khung giờ` so với hôm qua & TB 5 phiên khi chạy trong phiên sáng!).
  5. **Bản nhận định văn bản định lượng kiểu Ảnh 4 (`Tầm nhìn Chứng Khoán`):** Tự động tổng hợp tiêu đề, tổng quan điểm số/độ rộng/thanh khoản, mã kéo/đè, tỷ lệ `X/19` ngành tăng/giảm, và dòng tiền khối ngoại theo ngành — 100% số liệu tính từ code.
- **2 lỗi số liệu thật đã tự phát hiện & sửa trong quá trình đối chiếu chéo `18/12/2026`:**
  1. **Lỗi cắt cụt `foreigns` ở `size: 1000`:** Truy vấn `floor:HOSE` không lọc `type` có tới `1.503` dòng (gồm cả chứng quyền CW) nên bị cắt mất `VIC`, `BID`, `FPT` → làm sai nhóm Bất động sản (`+51.6 tỷ` thay vì `-133.6 tỷ`). Đã tách truy vấn `type:STOCK` (`412/412`) + `type:ETF` (`22/22`) → khớp **100%** (`Ngân hàng +82.4 tỷ`, `Công nghệ +69.6 tỷ`, `Bất động sản -133.6 tỷ` với `VIC -141.6 tỷ`).
  2. **Lỗi đếm mã tham chiếu EOD (`86` thay vì `46`):** Do VNDirect trả cả 40 mã đứng giá không phát sinh giao dịch (`nmVolume == 0`). Đã sửa điều kiện `pct == 0 and vol > 0` → khớp tuyệt đối **`127 tăng / 199 giảm / 46 tham chiếu`** như SSI.

---

## 3. Kết quả kiểm thử đã chạy

| Kiểm thử | Kết quả |
|---|---|
| `make test` (`uv run pytest -v`) | **31/31 passed trong 0.32s** (17 test cũ + 9 test `midday` + 5 nhóm test mới trong `tests/test_features.py`) |
| `src.news_url` trên CafeF (`httpx`) | Pass — trích đúng tiêu đề, ngày `19/12/2026 10:42`, 3 số liệu nguyên văn |
| `src.news_url` trên FireAnt (`playwright-cli` + `--screenshot`) | Pass — trích đúng `GMD` (`21/12/2026 07:06`), đối chiếu cache (`giá 48.8, -1.71%, dưới MA20 49.24`), tự tắt modal `"Để sau"` chụp rõ biểu đồ nến, 0 rác `.playwright-cli/` |
| `src.market_chart --mode eod --date 2026-12-18 --dry-run` | Pass — xuất `docs/chart-latest.png` (`2240×2018` @ 2x) + nhận định chuẩn 100% số liệu |
| Audit DOM Playwright 3 template (`market_chart`, `report`, `morning`) | Pass — `scrollWidth == clientWidth` (0 tràn ngang), `0 pageerrors`, 0 comment CSS/HTML, 0 `<script>` |
| `src.morning --dry-run` (21/12/2026) | Pass — `feeds=16/16`, đã loại sạch `VNPAY-POS`, `state/` không bị sửa |
| `src.midday --dry-run` (lúc 08:45 ICT) | Pass — guard bỏ qua sạch (`exit 0`) do chưa tới giờ khớp lệnh, `state/` không bị sửa |
| Telegram API (`getMe`, `setMyCommands`, `src.bot --once --dry-run`) | Pass — đăng ký thành công 9 lệnh menu, đọc đúng chat ID và skip 3 tin cũ |

---

## 4. Các điểm dưới 90% chắc chắn — Cần bạn xem xét khi tỉnh dậy

1. **Dữ liệu Mua/Bán chủ động (`BU/SD`) trong phiên sáng (Ảnh 3 & 4):**
   - Lúc kiểm thử (`08:33–08:45 ICT`, phiên `PRE`), trường `stockBUVol`/`stockSDVol` của SSI trả về `None`.
   - Trong `src/market_chart.py`, mình đã viết sẵn kiểm tra: **chỉ hiển thị BU/SD nếu trong giờ giao dịch (`>= 09:15 ICT`) tổng `BU + SD > 0` và hợp lệ so với tổng `nmVolume`**; nếu SSI không cấp số này thì chủ động bỏ qua chứ **tuyệt đối không suy diễn**.
   - **Việc cần kiểm tra sau 09:15 ICT:** Chạy `uv run python -m src.market_chart --mode live --dry-run` để xem SSI có đổ `stockBUVol`/`stockSDVol` thật trong giờ khớp lệnh không.
2. **Dùng `playwright-cli` với FiinTrade (Ảnh 3 & 5):**
   - FiinTrade là nền tảng trả phí yêu cầu đăng nhập tài khoản cá nhân → không thể tự cào ẩn danh trên GitHub Actions mà không vi phạm giới hạn đăng nhập/bảo mật.
   - Hiện giải pháp dựng biểu đồ từ nguồn công khai SSI + VNDirect + cache 5 năm đã phủ ~90% thông tin cốt lõi của Ảnh 3–4–5 với chi phí 0 đồng. Nếu bạn muốn chụp trực tiếp tab FiinTrade đang đăng nhập sẵn trên Chrome máy cá nhân, bạn có thể dùng lệnh `playwright-cli attach --extension=chrome` của `playwright-cli` (tự kết nối trình duyệt bạn đã đăng nhập).
3. **Chạy Bot Telegram 2 chiều lúc tắt máy Mac:**
   - `make dev` chạy trực tiếp trên máy bạn (rất tiện lúc ngồi máy/cắm máy; 3 lịch tự động `07:30 / 11:35 / 15:35` vẫn chạy độc lập 0 đồng trên GitHub Actions kể cả khi tắt máy).
   - Nếu bạn muốn gõ `/morning` hay dán URL vào Telegram **khi máy Mac đã gập nắp/tắt nguồn**, cần 1 bước setup thêm **Cloudflare Worker miễn phí** làm webhook nhận tin từ Telegram rồi gọi GitHub Actions `workflow_dispatch` (mình chưa tự tạo vì cần tài khoản Cloudflare + GitHub PAT của bạn).
4. **Kiểm chứng Cloudflare của SSI trên runner `ubuntu-latest` (GitHub Actions):**
   - Chưa đẩy commit đợt nâng cấp này lên GitHub và chưa chạy `workflow_dispatch` trên `ubuntu-latest`. Sau khi push, nên bấm chạy tay `dry_run: true` cho `midday-alert.yml` lúc `~11:35 ICT`.
5. **Chưa gửi tin nhắn thật về Telegram trong lúc bạn đang ngủ:**
   - Để tránh làm phiền giấc ngủ và giữ sạch thư mục `state/`, toàn bộ bước test đều chạy `--dry-run` / mock.

---

## 5. Khi bạn thức dậy — Chỉ cần chạy 1 lệnh

```bash
cd /Users/quanh/AnalyzeStock
make dev
```

Sau đó mở Telegram (`@Stockmarketanalyzerdailybot`) và thử ngay:
- Gõ `/morning` → nhận ảnh bản tin sáng nay
- Gõ `/chart` → nhận biểu đồ 19 ngành + Treemap khối ngoại + bài nhận định kiểu ảnh 4
- Dán thẳng 1 đường link CafeF / Vietstock / FireAnt → nhận tóm tắt số liệu gốc + MA20 + đánh giá nhanh
- Gõ `/snap https://fireant.vn/bai-viet/tin-tuc/43220092` → xem `playwright-cli` tự tắt popup và gửi ảnh nến + tóm tắt!

Nếu thấy toàn bộ đều ổn, báo mình để commit & push đợt nâng cấp này lên GitHub nhé.
