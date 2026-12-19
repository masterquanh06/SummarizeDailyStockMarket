# akira-partners-eod

Hệ thống tổng hợp dữ liệu chốt phiên HOSE (EOD) bằng Python thuần cho thương hiệu **AKIRA PARTNERS**, xuất ảnh PNG (`1080px` @ `2x`), trang báo cáo tĩnh GitHub Pages (`docs/`) và caption Telegram/Zalo.

## Thiết lập nhanh (`uv`)

```bash
uv sync
uv run playwright install chromium
```

## Chạy Phase 1 (Local verify)

1. Kéo lịch sử 5 năm HOSE (chạy 1 lần):
```bash
uv run python -m src.main backfill
```

2. Chạy tổng hợp phiên gần nhất ở chế độ `--dry-run` (không ghi `state/last_sent.json`, không gửi Telegram):
```bash
uv run python -m src.main run --dry-run
```

3. Chạy unit tests:
```bash
uv run pytest -v
```
