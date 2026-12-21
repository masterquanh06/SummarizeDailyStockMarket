# Danh sách lệnh — AKIRA PARTNERS Bot

## 1. Lệnh trong Telegram Bot

Chạy bot trước khi dùng lệnh trực tiếp: `make bot` (hoặc `make dev`).

| Lệnh | Cú pháp | Chức năng |
|---|---|---|
| `/start`, `/help` | `/help` | Xem hướng dẫn danh sách lệnh bot. |
| `/morning` | `/morning` (hoặc `/make morning`) | Gửi bản tin trước giờ giao dịch sáng ngay lập tức. |
| `/midday` | `/midday` (hoặc `/make midday`) | Gửi tóm tắt 5 dòng hết phiên sáng (SSI live). |
| `/chart` | `/chart [live\|eod\|YYYY-MM-DD]` (hoặc `/make chart`) | Xuất biểu đồ 19 nhóm ngành ICB, Top 8 khối ngoại mua/bán ròng & nhận định. |
| `/eod` | `/eod [YYYY-MM-DD]` (hoặc `/make eod`) | Xuất ảnh & caption tổng hợp cuối phiên HOSE. |
| `/news` | `/news <url>` (hoặc dán thẳng link bài báo) | Trích số liệu gốc, mã cổ phiếu & đánh giá nhanh từ 1 link web. |
| `/addnews` | `/addnews <url>` | Phân tích & ghim tin vào bản tin sáng hôm sau. |
| `/snap` | `/snap <url>` | Mở trang bằng `playwright-cli`, chụp ảnh + tóm tắt nội dung. |
| `/status` | `/status` | Kiểm tra lần gửi gần nhất (sáng / trưa / chiều) & số tin đã ghim. |

> Alias phụ hỗ trợ trong code: `/market` (= `/chart`), `/url` (= `/news`), `/pin` (= `/addnews`), `/screenshot` (= `/snap`).

## 2. Lệnh chạy nhanh bằng `make` (Terminal)

| Lệnh | Tác dụng |
|---|---|
| `make dev` / `make bot` | Chạy Telegram bot chế độ tương tác (`uv run python -m src.bot`). |
| `make morning` | Tổng hợp & gửi bản tin sáng (`FORCE=1 make morning` để bỏ qua chống trùng ngày). |
| `make midday` | Tổng hợp & gửi tóm tắt hết phiên sáng (`FORCE=1 make midday`). |
| `make eod` | Tổng hợp & gửi báo cáo chốt phiên HOSE (`FORCE=1 make eod`). |
| `make chart` | Xuất & gửi biểu đồ 19 ngành ICB + khối ngoại (`auto`). |
| `make url URL="https://..."` | Phân tích nhanh 1 link bài báo trong terminal. |
| `make addnews URL="https://..."` | Phân tích & ghim link vào bản tin sáng. |
| `make test` | Chạy toàn bộ unit test (`uv run pytest -v`). |

## 3. Cờ dry-run thường dùng (không gửi Telegram, không đổi `state/`)

```bash
uv run python -m src.morning --dry-run --force
uv run python -m src.midday --dry-run --as-of 2026-12-18
uv run python -m src.market_chart --mode eod --date 2026-12-18 --dry-run
uv run python -m src.main run --dry-run
```
