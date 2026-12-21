# akira-partners-eod

Hệ thống tổng hợp & phân tích chứng khoán Việt Nam (HOSE) 100% định lượng bằng Python thuần cho thương hiệu **AKIRA PARTNERS** — chi phí vận hành 0 đồng trên GitHub Actions, xuất ảnh PNG `@2x`, GitHub Pages (`docs/`), nhận định tự động và Bot Telegram tương tác 2 chiều.

## Cài đặt nhanh (`uv`)

```bash
uv sync
uv run playwright install chromium
cp .env.example .env   # điền TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID
```

## Lệnh nhanh (`Makefile`)

| Lệnh | Mô tả |
|---|---|
| `make dev` | Chạy Bot Telegram tương tác 2 chiều (`@Stockmarketanalyzerdailybot`) |
| `make morning` | Tạo & gửi bản tin trước giờ giao dịch (`FORCE=1 make morning` để gửi lại) |
| `make midday` | Lấy số liệu SSI live & gửi tóm tắt 5 dòng hết phiên sáng |
| `make eod` | Tạo & gửi báo cáo tổng hợp cuối phiên HOSE (`docs/latest.png`) |
| `make chart` | Xuất biểu đồ 19 ngành ICB + Treemap khối ngoại (`docs/chart-latest.png`) + nhận định |
| `make url URL="..."` | Phân tích nhanh số liệu gốc & mã CP từ 1 đường link báo (`httpx` + `playwright-cli`) |
| `make addnews URL="..."` | Phân tích & ghim link vào `data/custom_news.json` cho bản tin sáng |
| `make test` | Chạy toàn bộ bộ kiểm thử `uv run pytest -v` |

## Lệnh trực tiếp trong Telegram (khi chạy `make dev`)

- `/morning` (hoặc `/make morning`): Gửi bản tin sáng ngay lập tức.
- `/midday`: Gửi tóm tắt 5 dòng hết phiên sáng (SSI live).
- `/chart [live|eod|YYYY-MM-DD]`: Xuất biểu đồ 19 ngành ICB + Treemap khối ngoại & nhận định.
- `/eod [YYYY-MM-DD]`: Xuất báo cáo cuối phiên HOSE.
- `/news <url>` (hoặc dán thẳng link báo): Trích số liệu nguyên văn, đối chiếu MA20/ngành ICB và đánh giá nhanh.
- `/addnews <url>`: Ghim tin vào bản tin sáng hôm sau.
- `/snap <url>`: Dùng `playwright-cli` mở trang, tắt popup và chụp ảnh gửi về Telegram.
- `/status` / `/help`: Xem trạng thái gửi gần nhất & danh sách lệnh.

## Lịch tự động trên GitHub Actions (T2–T6, giờ VN UTC+7)

- **07:30 ICT** (`30 0 * * 1-5` UTC): `.github/workflows/morning-brief.yml` → `state/last_morning_sent.json`
- **11:35 ICT** (`35 4 * * 1-5` UTC): `.github/workflows/midday-alert.yml` → `state/last_midday_sent.json`
- **15:35 ICT** (`35 8 * * 1-5` UTC): `.github/workflows/eod-report.yml` → `state/last_sent.json`

## Kéo lại lịch sử 5 năm (chỉ cần chạy 1 lần khi khởi tạo mới)

```bash
uv run python -m src.main backfill
```
