"""板 vs 清算（吸収力） — cumulative order-book depth vs cumulative liquidations.

Method (after @SakaneBTC「板と清算のどちらが強いのか」2026-08-27): on
Hyperliquid BOTH sides are exactly knowable — the L2 book (liquidity) and every
position's liquidation price (from the address crawl). Cumulate both outward
from the current price — $500 rows out to ±10%, coarser rows from there to
±20% — and state the verdict for both ranges:

    above: shorts liquidate on the way UP  -> forced BUYS eat the ASK book
    below: longs liquidate on the way DOWN -> forced SELLS eat the BID book

The white bar is the difference, drawn at the OUTER tip of the larger side:
the uncovered inner part of a depth bar is exactly the notional the cascade
would eat; the white part is the surplus absorption left. If cumulative
liquidations ever exceed cumulative depth, the white bar flips to the
liquidation side — the price where that first happens is the headline number.

Depth granularity: the l2Book endpoint returns 20 levels per side, so we merge
nSigFigs=3 (fine) near the mid with nSigFigs=2 (coarse) beyond. Bucket width
follows the price's magnitude ($100/$1,000 below $100k, $1,000/$10,000 above);
20 coarse levels always reach ±20%. Cumulative values are exact at every bucket
boundary; a price inside a bucket takes the proportional part of it.

The bias monitor strip reuses the canonical 偏りスコア logic (liqmap.bias)
with LIVE market inputs; evaluate() is called directly so nothing is appended
to the forward-only bias log (that series belongs to the regular pipeline).
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .bias import Inputs, WATCH_SCORE, evaluate
from .sources.hyperliquid import INFO_URL, parse_market

RANGE_PCT = 0.10        # inner zone: fine rows, cluster tags
OUTER_PCT = 0.20        # outer zone: coarser rows, second verdict
# Row steps widen with price under a fixed row budget, so the card keeps its
# shape at any BTC price: X shows a single image uncropped only down to about
# 3:4, and 30 price rows keep the 1200px-wide card under ~1480px (ratio 0.81).
ROW_STEPS = (500, 1000, 2000, 5000, 10000, 20000, 50000)
INNER_MAX_ROWS = 24     # ±10% zone, both sides together
MAX_ROWS = 30           # ±10% zone + 10–20% zone (current-price row and the
                        # four ±10%/±20% rows come on top)
CARD_W = 1200

# Cluster tags on the liquidation side (cascade-card vocabulary).
TAG_MIN_NOTIONAL = 15e6   # a $500 bucket must hold at least this to earn a tag
TAG_MAX = 4               # at most this many tags
TAG_MIN_SPACING = 2       # rows apart (same side) so labels don't stack

_TEMPLATES = Path(__file__).parent / "templates"


# ----- formatting ----------------------------------------------------------
def _fmt_m(x: float) -> str:
    if x >= 1e9:
        return f"${x / 1e9:.2f}B"
    return f"${x / 1e6:,.1f}M"


def _fmt_m0(x: float) -> str:
    return f"${x / 1e6:,.0f}M"


def _fmt_price(x: float) -> str:
    return f"${x:,.0f}"


# ----- order book ----------------------------------------------------------
# In scripts/run.py this card is built right after the full address crawl,
# which can leave the IP rate-limited (HTTP 429) for up to a minute. Wait it
# out — the card would otherwise be skipped for that slot.
RATE_LIMIT_WAITS = (5, 10, 15, 20, 30)   # seconds between attempts


def _info(client: httpx.Client, payload: dict):
    """POST to the Hyperliquid info endpoint, waiting out HTTP 429."""
    for wait in (*RATE_LIMIT_WAITS, None):
        r = client.post(INFO_URL, json=payload)
        if r.status_code == 429 and wait is not None:
            print(f"[absorb] rate-limited on {payload['type']}; retrying in {wait}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()


def _l2(client: httpx.Client, n_sig_figs: int) -> tuple[list, list]:
    bids, asks = _info(client, {"type": "l2Book", "coin": "BTC", "nSigFigs": n_sig_figs})["levels"]
    to_pairs = lambda side: [(float(l["px"]), float(l["px"]) * float(l["sz"])) for l in side]  # noqa: E731
    return to_pairs(bids), to_pairs(asks)


def _width(px: float, n_sig_figs: int) -> float:
    """Price width of an l2Book bucket at ``px`` for a given nSigFigs."""
    return 10.0 ** (math.floor(math.log10(px)) - n_sig_figs + 1)


class DepthCurves:
    """Cumulative-notional-from-mid lookups on the merged fine+coarse book."""

    def __init__(self, fine_bids, fine_asks, coarse_bids, coarse_asks):
        # Buckets become (low, high, notional). Bid buckets are floored (px
        # covers [px, px+width)); ask buckets are ceiled (covers (px-width, px]).
        def bids(side, n):
            return [(px, px + _width(px, n), ntl) for px, ntl in side]

        def asks(side, n):
            return [(px - _width(px * (1 - 1e-9), n), px, ntl) for px, ntl in side]

        fb, fa = bids(fine_bids, 3), asks(fine_asks, 3)
        cb, ca = bids(coarse_bids, 2), asks(coarse_asks, 2)
        # Fine buckets cover the near side up to a clean coarse boundary;
        # coarse buckets take over strictly beyond it.
        wb = _width(min(lo for lo, _, _ in fb), 2)
        wa = _width(max(hi for _, hi, _ in fa) * (1 - 1e-9), 2)
        self.bid_boundary = math.ceil(min(lo for lo, _, _ in fb) / wb) * wb
        self.ask_boundary = math.floor(max(hi for _, hi, _ in fa) / wa) * wa
        self.bids = ([b for b in fb if b[0] >= self.bid_boundary]
                     + [b for b in cb if b[1] <= self.bid_boundary])
        self.asks = ([a for a in fa if a[1] <= self.ask_boundary]
                     + [a for a in ca if a[0] >= self.ask_boundary])
        # How far the book actually reaches (reported by the render script).
        self.bid_floor = min(lo for lo, _, _ in self.bids)
        self.ask_ceil = max(hi for _, hi, _ in self.asks)

    def cum_bid(self, p: float) -> float:
        """Notional of resting bids at prices >= p."""
        return sum(n * min(1.0, max(0.0, (hi - p) / (hi - lo))) for lo, hi, n in self.bids)

    def cum_ask(self, p: float) -> float:
        """Notional of resting asks at prices <= p."""
        return sum(n * min(1.0, max(0.0, (p - lo) / (hi - lo))) for lo, hi, n in self.asks)


def fetch_book() -> tuple[dict, DepthCurves]:
    with httpx.Client(timeout=30, headers={"Content-Type": "application/json"}) as c:
        market = parse_market(_info(c, {"type": "metaAndAssetCtxs"}))
        fine_b, fine_a = _l2(c, 3)
        coarse_b, coarse_a = _l2(c, 2)
    return market, DepthCurves(fine_b, fine_a, coarse_b, coarse_a)


# ----- bias monitor --------------------------------------------------------
def bias_ctx(score: int, state: str | None, side: str | None, label: str | None) -> dict:
    """Template context for the 偏りモニター strip. Also used by run.py to
    reuse the bias the cascade card just computed (same run = same numbers)."""
    return {
        "score": f"{score:+d}",
        "side": side or "neutral",
        "state": state or "静観",
        "label": label or "中立",
        "gauge_pct": round(max(0.0, min(100.0, (score + 100) / 2.0)), 1),
    }


def compute_bias(snapshot: dict, market: dict, oi_24h_ago: float | None) -> dict:
    """Canonical 偏りスコア on LIVE market inputs + crawled positions.

    Calls evaluate() directly (NOT build_liquidation_map) so the forward-only
    bias log is untouched. Cluster list uses $1,000 buckets to match the
    cascade card's band structure the gate was calibrated on.
    """
    mark = market["mark"]
    longs = [(p["liq_px"], p["notional"]) for p in snapshot["positions"]
             if p["side"] == "long" and 0 < p["liq_px"] < mark]
    shorts = [(p["liq_px"], p["notional"]) for p in snapshot["positions"]
              if p["side"] == "short" and p["liq_px"] > mark]
    buckets: dict[tuple[float, str], float] = {}
    for px, n in longs:
        buckets[(math.floor(px / 1000) * 1000, "long")] = buckets.get((math.floor(px / 1000) * 1000, "long"), 0) + n
    for px, n in shorts:
        buckets[(math.floor(px / 1000) * 1000, "short")] = buckets.get((math.floor(px / 1000) * 1000, "short"), 0) + n
    bias = evaluate(Inputs(
        price=mark,
        price_24h_ago=market["prev_day"] or mark,
        funding_8h=market["funding"] * 8,
        oi_now=market["open_interest"],
        oi_24h_ago=oi_24h_ago,
        long_cluster_total=sum(n for _, n in longs),
        short_cluster_total=sum(n for _, n in shorts),
        clusters=[(px, side, n) for (px, side), n in buckets.items()],
        smart_money_net=snapshot.get("smart_money_net"),
    ))
    score, side = bias["score"], bias["side"]
    if side == "neutral":
        label = "中立"
    elif abs(score) >= WATCH_SCORE:
        label = "ロング過熱・下落カスケード警戒" if side == "long" else "ショート過熱・上踏み警戒"
    else:
        label = "中立〜やや下値リスク優勢" if side == "long" else "中立〜やや上値リスク優勢"
    return bias_ctx(score, bias["state"], side, label)


# ----- row layout ----------------------------------------------------------
def _grid(mark: float, step: int) -> tuple[float, list[float], list[float]]:
    """Row prices every ``step`` out to ±20%, nearest-first on each side."""
    row0 = math.floor(mark / step) * step
    up, p = [], row0 + step
    while p <= mark * (1 + OUTER_PCT):
        up.append(p)
        p += step
    dn, p = [], row0 - step
    while p >= mark * (1 - OUTER_PCT):
        dn.append(p)
        p -= step
    return row0, up, dn


def _is_inner(price: float, mark: float) -> bool:
    return mark * (1 - RANGE_PCT) <= price <= mark * (1 + RANGE_PCT)


def _pick_steps(mark: float) -> tuple[int, int]:
    """Finest (inner, outer) row steps that fit the row budget."""
    for step in ROW_STEPS:
        _, up, dn = _grid(mark, step)
        inner = sum(1 for p in up + dn if _is_inner(p, mark))
        if inner > INNER_MAX_ROWS:
            continue
        for outer_step in ROW_STEPS:
            if outer_step % step:
                continue
            outer = sum(1 for p in up + dn
                        if not _is_inner(p, mark) and p % outer_step == 0)
            if inner + outer <= MAX_ROWS:
                return step, outer_step
    return ROW_STEPS[-1], ROW_STEPS[-1]


# ----- assembly ------------------------------------------------------------
def build_context(snapshot: dict, market: dict, depth: DepthCurves,
                  bias: dict | None = None) -> dict:
    mark = market["mark"]
    longs = [(p["liq_px"], p["notional"]) for p in snapshot["positions"]
             if p["side"] == "long" and 0 < p["liq_px"] < mark]
    shorts = [(p["liq_px"], p["notional"]) for p in snapshot["positions"]
              if p["side"] == "short" and p["liq_px"] > mark]

    def cum_long(p):  # longs liquidated if price falls TO p
        return sum(n for px, n in longs if px >= p)

    def cum_short(p):  # shorts liquidated if price rises TO p
        return sum(n for px, n in shorts if px <= p)

    # Evaluate every `step` out to ±20%; beyond ±10% only the rows on the
    # (usually coarser) outer step are drawn.
    step, outer_step = _pick_steps(mark)
    row0, up_grid, dn_grid = _grid(mark, step)

    def make(price, zone):
        if zone == "up":
            d, l = depth.cum_ask(price), cum_short(price)
        else:  # "dn" and the current row both lean on the bid book
            d, l = depth.cum_bid(price), cum_long(price)
        return {"price": price, "zone": zone, "depth": d, "liq": l,
                "outer": not _is_inner(price, mark)}

    def shown(price):
        return _is_inner(price, mark) or price % outer_step == 0

    def side_rows(grid, zone, sign):
        side = [make(p, zone) for p in grid if shown(p)]
        # Rows at exactly ±10% / ±20%, so the table's numbers are on the chart.
        for pct in (RANGE_PCT, OUTER_PCT):
            label = f"{'+' if sign > 0 else '−'}{pct * 100:.0f}%"
            side.append(make(mark * (1 + sign * pct), zone) | {"edge": label})
        return sorted(side, key=lambda r: -r["price"])

    raw = side_rows(up_grid, "up", 1) + [make(row0, "cur")] + side_rows(dn_grid, "dn", -1)

    axis_max = max(max(r["depth"], r["liq"]) for r in raw) * 1.02

    def side_verdict(grid, zone, sign):
        """First price outward where liquidations beat the book, plus the
        cumulative numbers at exactly ±10% and ±20%."""
        edges = [mark * (1 + sign * pct) for pct in (RANGE_PCT, OUTER_PCT)]
        breach = None
        for price in sorted(grid + edges, key=lambda x: abs(x - mark)):
            r = make(price, zone)
            if r["liq"] > r["depth"]:
                breach = price
                break
        ranges = []
        for pct, edge in zip((RANGE_PCT, OUTER_PCT), edges):
            r = make(edge, zone)
            hit = breach is not None and abs(breach - mark) <= mark * pct + 1e-6
            ranges.append({
                "label": f"±{pct * 100:.0f}%",
                "depth": _fmt_m0(r["depth"]),
                "liq": _fmt_m0(r["liq"]),
                "ok": not hit,
                "status": f"{_fmt_price(breach)}で決壊" if hit else "吸収できる",
            })
        return {
            "ranges": ranges,
            "breach": breach,
            "price": None if breach is None else _fmt_price(breach),
            "pct": None if breach is None else f"{(breach - mark) / mark * 100:+.1f}%",
            "text": " / ".join(f"{r['label']} {r['status']}" for r in ranges),
        }

    verdict_up = side_verdict(up_grid, "up", 1)
    verdict_dn = side_verdict(dn_grid, "dn", -1)

    # ----- per-bucket liq increments -> cascade-style cluster tags -----
    # (inner zone only, so 一次トリガー/最大クラスター keep their meaning)
    incr: dict[float, float] = {}
    for r in raw:
        if r["outer"] or r.get("edge"):
            continue
        if r["zone"] == "up":
            incr[r["price"]] = r["liq"] - cum_short(r["price"] - step)
        elif r["zone"] == "dn":
            incr[r["price"]] = r["liq"] - cum_long(r["price"] + step)
    candidates = sorted(
        ((px, n) for px, n in incr.items() if n >= TAG_MIN_NOTIONAL),
        key=lambda t: -t[1],
    )
    picked: list[tuple[float, float]] = []
    for px, n in candidates:
        if len(picked) >= TAG_MAX:
            break
        same_side = [q for q, _ in picked if (q > mark) == (px > mark)]
        if all(abs(px - q) >= TAG_MIN_SPACING * step for q in same_side):
            picked.append((px, n))
    tags: dict[float, str] = {}
    if picked:
        max_px = picked[0][0]
        tags[max_px] = "最大クラスター"
        below = [(px, n) for px, n in picked if px < mark and px != max_px]
        if below:
            trig_px = min(below, key=lambda t: mark - t[0])[0]
            tags[trig_px] = "一次トリガー"
        for px, n in picked:
            if px not in tags:
                tags[px] = "主要クラスター"
    tag_label = {px: f"{name} {_fmt_m0(incr[px])}" for px, name in tags.items()}

    edge_prices = [mark * (1 + s * pct) for s in (1, -1) for pct in (RANGE_PCT, OUTER_PCT)]
    rows = []
    for r in raw:
        # never on a ±N% row: it may share its price with a tagged grid row
        tag = None if r.get("edge") else tag_label.get(r["price"])
        # A grid row sitting right next to a ±N% row would only repeat it.
        # Rows that carry a cluster tag always stay.
        near_edge = any(abs(r["price"] - e) < 0.25 * (outer_step if r["outer"] else step)
                        for e in edge_prices)
        if near_edge and tag is None and r["zone"] != "cur" and not r.get("edge"):
            continue
        d_w = r["depth"] / axis_max * 100
        l_w = r["liq"] / axis_max * 100
        diff = abs(d_w - l_w)
        white_side = "left" if r["depth"] >= r["liq"] else "right"
        rows.append({
            "zone": r["zone"],
            "edge": r.get("edge"),
            "price_label": _fmt_price(r["price"]),
            "pct_label": f"{(r['price'] - mark) / mark * 100:+.1f}%",
            "depth_label": _fmt_m(r["depth"]),
            "liq_label": _fmt_m(r["liq"]),
            "depth_w": round(d_w, 2),
            "liq_w": round(l_w, 2),
            "white_side": white_side,
            "white_w": round(diff, 2),
            "white_pos": round((100 - d_w) if white_side == "left" else (l_w - diff), 2),
            "tag": tag,
        })

    # Headline pill next to the title: the one-glance verdict. Only a breach
    # inside ±10% raises the warning; a farther one is left to the table.
    near = [v for v in (verdict_dn, verdict_up) if not v["ranges"][0]["ok"]]
    if near:
        v = min(near, key=lambda v: abs(v["breach"] - mark))
        headline = {"text": f"決壊ライン {v['price']}（{v['pct']}）", "warn": True}
    elif all(v["ranges"][1]["ok"] for v in (verdict_dn, verdict_up)):
        headline = {"text": "いまは板が優勢", "warn": False}
    else:
        headline = {"text": "±10%内は板が優勢", "warn": False}

    if outer_step == step:
        step_label = f"${step:,}刻み"
    else:
        step_label = f"±{RANGE_PCT * 100:.0f}%まで${step:,}刻み・先は${outer_step:,}刻み"

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "rows": rows,
        "range_labels": [f"±{RANGE_PCT * 100:.0f}%", f"±{OUTER_PCT * 100:.0f}%"],
        "step_label": step_label,
        "verdict_dn": verdict_dn,
        "verdict_up": verdict_up,
        "book_as_of": now,
        "liq_as_of": snapshot["as_of"],
        "mark_label": _fmt_price(mark),
        "headline": headline,
        "bias": bias,
    }


# ----- caption -------------------------------------------------------------
def build_absorb_caption(ctx: dict) -> str:
    """Deterministic X/Discord caption. Kept within X's 280 weighted chars."""
    from .distribute import _x_weighted_len

    def short(v: dict) -> str:
        inner, outer = v["ranges"]
        if not inner["ok"]:
            return f"{v['price']}（{v['pct']}）で決壊"
        far = "決壊なし" if outer["ok"] else f"{v['price']}で決壊"
        return f"{inner['label']} 決壊なし｜{outer['label']} {far}"

    head = ctx["headline"]
    lines = [
        f"⚖️ BTC吸収力モニター  {ctx['mark_label']}",
        f"板（壁）vs 清算（燃料）→ {'⚠️ ' if head['warn'] else ''}{head['text']}",
        "",
        f"\U0001f53b下: {short(ctx['verdict_dn'])}",
        f"\U0001f53a上: {short(ctx['verdict_up'])}",
    ]
    clusters = []
    for r in ctx["rows"]:
        tag = r.get("tag") or ""
        if tag.startswith(("一次トリガー", "最大クラスター")):
            name, size = tag.rsplit(" ", 1)
            clusters.append(f"・{name} {r['price_label']}（{size}）")
    tail = ["", "※投資助言ではありません", "#BTC #Hyperliquid #清算"]
    text = "\n".join(lines + clusters + tail)
    if _x_weighted_len(text) > 280:  # drop the extras, never the disclaimer
        text = "\n".join(lines + tail)
    return text


# ----- screenshot ----------------------------------------------------------
async def render_absorb_png_async(ctx: dict, out_path: str | Path, scale: int = 2) -> Path:
    from playwright.async_api import async_playwright

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATES)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    html = env.get_template("absorb.html.j2").render(**ctx)

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(
            viewport={"width": CARD_W, "height": 1600}, device_scale_factor=scale
        )
        await page.set_content(html, wait_until="networkidle")
        await page.evaluate("async () => { await document.fonts.ready; }")
        await page.wait_for_timeout(150)
        card = await page.query_selector("#card")
        await card.screenshot(path=str(out_path))
        await browser.close()
    return out_path


def render_absorb_png(ctx: dict, out_path: str | Path, scale: int = 2) -> Path:
    return asyncio.run(render_absorb_png_async(ctx, out_path, scale))
