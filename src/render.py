from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def _jinja_env(templates_dir: Path = TEMPLATES_DIR) -> Environment:
    return Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def format_vn_date(iso_date: str) -> str:
    d = date.fromisoformat(iso_date)
    return d.strftime("%d/%m/%Y")


def _cls(val: float) -> str:
    if val > 0:
        return "pos"
    if val < 0:
        return "neg"
    return "neu"


def _signed(val: float, decimals: int = 2, suffix: str = "") -> str:
    sign = "+" if val > 0 else ""
    return f"{sign}{val:,.{decimals}f}{suffix}"


def _prepare_view_model(report: dict[str, Any]) -> dict[str, Any]:
    indices = []
    for idx in report["indices"]:
        indices.append(
            {
                "code": idx["code"],
                "close_str": f"{idx['close']:,.2f}",
                "change_str": _signed(idx["change"], 2),
                "pct_str": _signed(idx["pct_change"], 2, "%"),
                "cls": _cls(idx["change"]),
            }
        )

    liq = report["hose_liquidity"]
    liq_cls = _cls(liq["pct_change"])
    hose_liquidity = {
        "val_str": f"{liq['nm_value_bn']:,.1f}",
        "prev_str": f"{liq['prev_nm_value_bn']:,.1f}",
        "pct_str": _signed(liq["pct_change"], 1, "%"),
        "badge_cls": f"badge-{liq_cls}",
    }

    fg = report["foreign"]
    net = fg["net_val_bn"]
    prev_net = fg["prev_net_val_bn"]
    foreign = {
        "action_label": "Mua ròng" if net >= 0 else "Bán ròng",
        "net_str": _signed(net, 1),
        "cls": _cls(net),
        "prev_str": _signed(prev_net, 1) if prev_net is not None else None,
        "prev_cls": _cls(prev_net) if prev_net is not None else "neu",
        "top_buy": [{"code": t["code"], "val_str": f"{t['net_val_bn']:,.1f}"} for t in fg["top_buy"]],
        "top_sell": [{"code": t["code"], "val_str": f"{t['net_val_bn']:,.1f}"} for t in fg["top_sell"]],
    }

    def _fmt_impact(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "sector": s["sector"],
                "score_str": f"{s['score']:.2f}",
                "tickers_str": ", ".join(t["code"] for t in s["tickers"]),
            }
            for s in items
        ]

    def _fmt_liq_impact(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "sector": s["sector"],
                "delta_str": f"{s['delta_bn']:,.1f}",
                "tickers_str": ", ".join(t["code"] for t in s["tickers"]),
            }
            for s in items
        ]

    breakout_sectors = [
        {
            "sector": s["sector"],
            "tickers": [{"code": t["code"], "pct_str": f"{t['pct_change']:.1f}"} for t in s["tickers"]],
            "extra_count": max(0, s["count"] - len(s["tickers"])),
        }
        for s in report["breakouts"]["sectors"]
    ]

    def _fmt_extremes(buckets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "label": b["label"],
                "tickers": [
                    {
                        "code": t["code"],
                        "pct_str": _signed(t["pct_change"], 1, "%"),
                        "cls": _cls(t["pct_change"]),
                    }
                    for t in b["tickers"]
                ],
                "extra_count": max(0, b["total_count"] - len(b["tickers"])),
            }
            for b in buckets
        ]

    return {
        "indices": indices,
        "hose_liquidity": hose_liquidity,
        "foreign": foreign,
        "index_impact": {
            "gainers": _fmt_impact(report["index_impact"]["gainers"]),
            "losers": _fmt_impact(report["index_impact"]["losers"]),
        },
        "liquidity_impact": {
            "increased": _fmt_liq_impact(report["liquidity_impact"]["increased"]),
            "decreased": _fmt_liq_impact(report["liquidity_impact"]["decreased"]),
        },
        "breakouts": {
            "total_count": report["breakouts"]["total_count"],
            "sectors": breakout_sectors,
        },
        "new_highs": _fmt_extremes(report["new_highs"]),
        "new_lows": _fmt_extremes(report["new_lows"]),
    }


def render_report_html(report: dict[str, Any], brand: dict[str, Any], templates_dir: Path = TEMPLATES_DIR) -> str:
    env = _jinja_env(templates_dir)
    template = env.get_template("report.html")
    return template.render(
        brand=brand,
        report=_prepare_view_model(report),
        display_date=format_vn_date(report["trading_date"]),
        prev_display_date=format_vn_date(report["prev_trading_date"]),
    )


def render_png(html: str, output_png: Path) -> Path:
    output_png.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1160, "height": 1800}, device_scale_factor=2)
        page = context.new_page()
        try:
            page.set_content(html, wait_until="networkidle", timeout=15000)
        except Exception:
            page.set_content(html, wait_until="load", timeout=10000)
        page.evaluate("() => document.fonts.ready")
        page.locator("#report-card").screenshot(path=str(output_png))
        browser.close()
    return output_png


def render_pages_index_html(
    brand: dict[str, Any],
    latest_date: str,
    archive_dates: list[str],
    templates_dir: Path = TEMPLATES_DIR,
) -> str:
    env = _jinja_env(templates_dir)
    template = env.get_template("pages_index.html")
    archive_items = [
        {"date": d, "display_date": format_vn_date(d), "href": f"archive/{d}.png"}
        for d in sorted(set(archive_dates), reverse=True)
    ]
    return template.render(
        brand=brand,
        latest_date=latest_date,
        latest_display_date=format_vn_date(latest_date),
        archive_items=archive_items,
    )


def publish_docs(docs_dir: Path, trading_date: str, png_path: Path, brand: dict[str, Any]) -> dict[str, Path]:
    archive_dir = docs_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_png = archive_dir / f"{trading_date}.png"
    latest_png = docs_dir / "latest.png"

    if png_path.resolve() != archive_png.resolve():
        shutil.copy2(png_path, archive_png)
    shutil.copy2(archive_png, latest_png)

    archive_dates = [p.stem for p in archive_dir.glob("????-??-??.png")]
    index_html = render_pages_index_html(brand, trading_date, archive_dates)
    index_path = docs_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    return {"latest_png": latest_png, "archive_png": archive_png, "index_html": index_path}


def build_caption(report: dict[str, Any], brand: dict[str, Any]) -> str:
    d_str = format_vn_date(report["trading_date"])
    idx_map = {x["code"]: x for x in report["indices"]}
    vni = idx_map["VNINDEX"]
    vn30 = idx_map["VN30"]
    vnmid = idx_map["VNMID"]
    vnsml = idx_map["VNSML"]
    liq = report["hose_liquidity"]
    fg = report["foreign"]

    fg_action = "Mua ròng" if fg["net_val_bn"] >= 0 else "Bán ròng"
    fg_prev_part = f" (phiên trước: {_signed(fg['prev_net_val_bn'], 1)} tỷ)" if fg["prev_net_val_bn"] is not None else ""
    top_buy = ", ".join(f"{t['code']} (+{t['net_val_bn']:.1f})" for t in fg["top_buy"][:3]) or "Không có"
    top_sell = ", ".join(f"{t['code']} ({t['net_val_bn']:.1f})" for t in fg["top_sell"][:3]) or "Không có"

    lead_up = ", ".join(f"{s['sector']} (+{s['score']:.2f}đ)" for s in report["index_impact"]["gainers"][:2]) or "Không đáng kể"
    lead_dn = ", ".join(f"{s['sector']} ({s['score']:.2f}đ)" for s in report["index_impact"]["losers"][:2]) or "Không đáng kể"

    bk = report["breakouts"]
    if bk["sectors"]:
        bk_names = ", ".join(
            f"{s['sector']} ({', '.join(t['code'] for t in s['tickers'][:3])})" for s in bk["sectors"][:3]
        )
        bk_line = f"• Đột phá chuẩn ({bk['total_count']} mã): {bk_names}"
    else:
        bk_line = "• Đột phá chuẩn: Không có mã đạt bộ lọc phiên hôm nay"

    lines = [
        f"{brand['brand_name']} | {brand['report_title']} {d_str}",
        "",
        f"• VNINDEX: {vni['close']:,.2f} ({_signed(vni['change'], 2)}đ | {_signed(vni['pct_change'], 2, '%')})",
        f"• VN30: {vn30['close']:,.2f} ({_signed(vn30['pct_change'], 2, '%')}) | VNMID: {_signed(vnmid['pct_change'], 2, '%')} | VNSML: {_signed(vnsml['pct_change'], 2, '%')}",
        f"• Thanh khoản khớp lệnh HOSE: {liq['nm_value_bn']:,.1f} tỷ ({_signed(liq['pct_change'], 1, '%')} vs phiên trước)",
        f"• Khối ngoại HOSE: {fg_action} {_signed(fg['net_val_bn'], 1)} tỷ{fg_prev_part}",
        f"  - Mua ròng: {top_buy} | Bán ròng: {top_sell}",
        f"• Dẫn dắt chỉ số: Kéo tăng {lead_up}; Áp lực {lead_dn}",
        bk_line,
        "",
        f"Zalo hỗ trợ: {brand['phone_zalo']} | Nhóm cộng đồng: {brand['zalo_group_url']}",
        brand["disclaimer"],
    ]
    return "\n".join(lines)
