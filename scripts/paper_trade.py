#!/usr/bin/env python3
"""架空取引の計算。実際の注文は出さない。

対象は保有の株式（投信は除外）と、今回の強い買い候補。
保存済み日足を使い、対象銘柄の足りない日足だけ差分取得する。
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import DATA, now_jst, read_csv, today_jst, write_csv
from fetch_history import (
    DAILY_FIELDS,
    HISTORY_DIR,
    _daily_points,
    _download,
    _last_daily,
    _price,
    drop_return_spikes,
    plan_daily,
    upsert_rows,
    write_index,
)
from technical import ticker_map

INITIAL_CASH = 100_000.0
BUY_YEN = 20_000.0
WINDOW_DAYS = 14
FX_PATH = DATA / "usdjpy_daily.csv"
FX_LOOKBACK_DAYS = 220
PAUSE_SEC = 0.5

UNIVERSE_FIELDS = ["symbol", "name", "source", "asset_type", "yahoo_ticker", "currency"]
META_FIELDS = [
    "as_of",
    "trade_start",
    "trade_end",
    "bars_start",
    "bars_end",
    "universe_count",
    "initial_cash",
    "buy_yen",
    "note",
]
SUMMARY_FIELDS = [
    "pattern_id",
    "method",
    "params",
    "final_equity",
    "pnl",
    "trade_count",
    "win_count",
    "cash",
    "position_value",
    "min_cash",
]
FILL_FIELDS = [
    "pattern_id",
    "date",
    "symbol",
    "name",
    "side",
    "price",
    "shares",
    "amount",
]
POSITION_FIELDS = [
    "pattern_id",
    "symbol",
    "name",
    "shares",
    "buy_date",
    "buy_price",
    "last_date",
    "last_price",
    "market_value",
    "unrealized",
]


@dataclass(frozen=True)
class Pattern:
    pattern_id: str
    method: str
    params: str
    kind: str
    values: tuple


PATTERNS = [
    Pattern("ma_5_25", "移動平均クロス", "5日が25日を上抜けで買い、下抜けで売り", "ma_cross", (5, 25)),
    Pattern("ma_5_75", "移動平均クロス", "5日が75日を上抜けで買い、下抜けで売り", "ma_cross", (5, 75)),
    Pattern("ma_25_75", "移動平均クロス", "25日が75日を上抜けで買い、下抜けで売り", "ma_cross", (25, 75)),
    Pattern("rsi_30_70", "RSI(14)", "30以下で買い、70以上で売り", "rsi", (30, 70)),
    Pattern("rsi_25_75", "RSI(14)", "25以下で買い、75以上で売り", "rsi", (25, 75)),
    Pattern("rsi_35_65", "RSI(14)", "35以下で買い、65以上で売り", "rsi", (35, 65)),
    Pattern("dip_3", "前日比の押し目", "前日比-3%以下で買い。買値から+5%以上、または5営業日経過で売り", "dip", (0.03,)),
    Pattern("dip_5", "前日比の押し目", "前日比-5%以下で買い。買値から+5%以上、または5営業日経過で売り", "dip", (0.05,)),
    Pattern("dip_7", "前日比の押し目", "前日比-7%以下で買い。買値から+5%以上、または5営業日経過で売り", "dip", (0.07,)),
    Pattern("gc_5_25", "ゴールデンクロス", "5日が25日を上抜けで買い、終値が25日線を下回ったら売り", "golden", (5, 25)),
    Pattern("gc_10_25", "ゴールデンクロス", "10日が25日を上抜けで買い、終値が25日線を下回ったら売り", "golden", (10, 25)),
    Pattern("gc_5_50", "ゴールデンクロス", "5日が50日を上抜けで買い、終値が50日線を下回ったら売り", "golden", (5, 50)),
    Pattern("px_25", "終値と移動平均", "終値が25日線を上抜けで買い、下抜けで売り", "price_ma", (25,)),
    Pattern("px_20", "終値と移動平均", "終値が20日線を上抜けで買い、下抜けで売り", "price_ma", (20,)),
    Pattern("px_50", "終値と移動平均", "終値が50日線を上抜けで買い、下抜けで売り", "price_ma", (50,)),
]
EXTRA_PATTERNS = [
    Pattern("extra_px_75", "終値と移動平均", "終値が75日線を上抜けで買い、下抜けで売り", "price_ma", (75,)),
    Pattern("extra_ma_25_75", "移動平均クロス", "25日が75日を上抜けで買い、下抜けで売り", "ma_cross", (25, 75)),
    Pattern(
        "extra_dip_3_3_3",
        "前日比の押し目",
        "前日比-3%以下で買い。買値から+3%以上、または3営業日経過で売り",
        "dip",
        (0.03, 0.03, 3),
    ),
    Pattern(
        "extra_dip_3_5_3",
        "前日比の押し目",
        "前日比-3%以下で買い。買値から+5%以上、または3営業日経過で売り",
        "dip",
        (0.03, 0.05, 3),
    ),
    Pattern(
        "extra_rsi_30_h3",
        "RSI(14)",
        "30以下で買い。買った翌営業日から数えて3営業日後の終値で売り",
        "rsi_hold",
        (30, 3),
    ),
    Pattern(
        "extra_rsi_30_h5",
        "RSI(14)",
        "30以下で買い。買った翌営業日から数えて5営業日後の終値で売り",
        "rsi_hold",
        (30, 5),
    ),
    Pattern(
        "extra_gc_5_75",
        "ゴールデンクロス",
        "5日が75日を上抜けで買い、終値が75日線を下回ったら売り",
        "golden",
        (5, 75),
    ),
]
ALL_PATTERNS = PATTERNS + EXTRA_PATTERNS
BASE_PATTERN_IDS = {pattern.pattern_id for pattern in PATTERNS}
EXTRA_PATTERN_IDS = {pattern.pattern_id for pattern in EXTRA_PATTERNS}


@dataclass
class Position:
    symbol: str
    name: str
    shares: float
    buy_date: str
    buy_price: float
    buy_amount: float
    buy_index: int


@dataclass
class Account:
    cash: float = INITIAL_CASH
    min_cash: float = INITIAL_CASH
    positions: dict[str, Position] = field(default_factory=dict)
    fills: list[dict] = field(default_factory=list)
    closed_pnls: list[float] = field(default_factory=list)


def sma(values: list[float], length: int) -> float | None:
    if len(values) < length:
        return None
    return sum(values[-length:]) / length


def rsi14(values: list[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for prev, price in zip(values, values[1:]):
        diff = price - prev
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def crossed_up(prev_a: float | None, prev_b: float | None, now_a: float | None, now_b: float | None) -> bool:
    if None in (prev_a, prev_b, now_a, now_b):
        return False
    return prev_a <= prev_b and now_a > now_b


def crossed_down(prev_a: float | None, prev_b: float | None, now_a: float | None, now_b: float | None) -> bool:
    if None in (prev_a, prev_b, now_a, now_b):
        return False
    return prev_a >= prev_b and now_a < now_b


def load_daily(path: Path) -> list[tuple[str, float]]:
    points: list[tuple[str, float]] = []
    for row in read_csv(path):
        day = (row.get("date") or "")[:10]
        try:
            price = float(row.get("price") or "")
        except ValueError:
            continue
        if day and price > 0:
            points.append((day, price))
    points.sort()
    return points


def ticker_for(symbol: str, yahoo_ticker: str) -> str:
    ticker = (yahoo_ticker or "").strip()
    if ticker:
        return ticker
    mapped = ticker_map().get(symbol, "")
    if mapped:
        return mapped
    if symbol.isalnum():
        return f"{symbol}.T"
    return ""


def fetch_daily_gap(symbol: str, ticker: str, path: Path) -> int:
    last = _last_daily(path)
    last_day = last[0] if last else None
    plan = plan_daily(last_day, today_jst())
    if plan is None:
        return 0
    mode, value = plan
    if mode == "period":
        raise RuntimeError(f"{symbol} の日足が未保存のため、5年分の初回取得はしない")
    frame = _download([ticker], "1d", mode, value)
    points = _daily_points(frame, ticker)
    if last is not None:
        downloaded = {day for day, _price_value in points}
        points = drop_return_spikes([last] + [point for point in points if point[0] >= last[0]])
        kept: list[tuple[str, float]] = []
        for day, price in points:
            if day < last[0]:
                continue
            if day == last[0] and (day not in downloaded or f"{price:.4f}" == f"{last[1]:.4f}"):
                continue
            kept.append((day, price))
        points = kept
    rows = [{"date": day, "price": _price(price)} for day, price in points]
    return upsert_rows(path, rows, DAILY_FIELDS, "date")


def ensure_usdjpy() -> list[tuple[str, float]]:
    existing = load_daily(FX_PATH)
    today = today_jst()
    if existing:
        plan = plan_daily(existing[-1][0], today)
        if plan is None:
            return existing
        mode, value = plan
        if mode == "period":
            start = (today - timedelta(days=FX_LOOKBACK_DAYS)).isoformat()
            frame = _download(["JPY=X"], "1d", "start", start)
        else:
            frame = _download(["JPY=X"], "1d", mode, value)
    else:
        start = (today - timedelta(days=FX_LOOKBACK_DAYS)).isoformat()
        frame = _download(["JPY=X"], "1d", "start", start)
    points = _daily_points(frame, "JPY=X")
    rows = [{"date": day, "price": _price(price)} for day, price in points]
    if existing:
        upsert_rows(FX_PATH, rows, DAILY_FIELDS, "date")
    elif rows:
        write_csv(FX_PATH, rows, DAILY_FIELDS)
    return load_daily(FX_PATH)


def fx_on(fx: list[tuple[str, float]], day: str) -> float | None:
    rate = None
    for fx_day, value in fx:
        if fx_day > day:
            break
        rate = value
    return rate


def to_yen(points: list[tuple[str, float]], currency: str, fx: list[tuple[str, float]]) -> list[tuple[str, float]]:
    if currency != "USD":
        return points
    converted: list[tuple[str, float]] = []
    for day, price in points:
        rate = fx_on(fx, day)
        if rate is None or rate <= 0:
            continue
        converted.append((day, price * rate))
    return converted


def select_universe() -> list[dict[str, str]]:
    holdings = read_csv(DATA / "holdings.csv")
    analysis = read_csv(DATA / "symbol_analysis.csv")
    prices = {row.get("symbol"): row for row in read_csv(DATA / "prices_latest.csv")}
    catalog = {row.get("symbol"): row for row in read_csv(DATA / "quote_universe.csv")}
    picked: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(symbol: str, name: str, source: str, asset_type: str, yahoo_ticker: str) -> None:
        if not symbol or symbol in seen:
            return
        if asset_type == "fund":
            return
        quote = prices.get(symbol) or {}
        currency = (quote.get("currency") or "").strip() or ("USD" if yahoo_ticker and not yahoo_ticker.endswith(".T") else "JPY")
        seen.add(symbol)
        picked.append(
            {
                "symbol": symbol,
                "name": name or symbol,
                "source": source,
                "asset_type": asset_type or "stock",
                "yahoo_ticker": ticker_for(symbol, yahoo_ticker),
                "currency": currency,
            }
        )

    for row in holdings:
        add(
            (row.get("symbol") or "").strip(),
            (row.get("name") or "").strip(),
            "holding",
            (row.get("asset_type") or "").strip(),
            (row.get("yahoo_ticker") or "").strip(),
        )

    ranked = [row for row in analysis if str(row.get("rank") or "").strip()]
    ranked.sort(key=lambda row: int(row["rank"]))
    for row in ranked:
        if (row.get("action") or "").strip() != "買い検討":
            continue
        symbol = (row.get("symbol") or "").strip()
        info = catalog.get(symbol) or {}
        add(
            symbol,
            (row.get("name") or info.get("name") or "").strip(),
            "buy_candidate",
            (info.get("asset_type") or "stock").strip() or "stock",
            (info.get("yahoo_ticker") or "").strip(),
        )
    return picked


def refresh_target_bars(universe: list[dict[str, str]]) -> None:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    changed = 0
    for index, row in enumerate(universe):
        symbol = row["symbol"]
        ticker = row["yahoo_ticker"]
        path = HISTORY_DIR / f"{symbol}.csv"
        if not ticker:
            print(f"WARN no ticker {symbol}", flush=True)
            continue
        try:
            written = fetch_daily_gap(symbol, ticker, path)
        except Exception as exc:  # noqa: BLE001
            print(f"WARN daily {symbol}: {exc}", flush=True)
            written = 0
        changed += written
        print(f"daily {symbol} added={written}", flush=True)
        if index + 1 < len(universe):
            time.sleep(PAUSE_SEC)
    if any(row["currency"] == "USD" for row in universe):
        time.sleep(PAUSE_SEC)
        fx = ensure_usdjpy()
        print(f"usdjpy bars={len(fx)} last={fx[-1][0] if fx else '-'}", flush=True)
    if changed:
        write_index()
    print(f"daily gaps written={changed}", flush=True)


def series_until(points: list[tuple[str, float]], day: str) -> list[tuple[str, float]]:
    return [point for point in points if point[0] <= day]


def signals_for(pattern: Pattern, history: list[tuple[str, float]], position: Position | None) -> tuple[bool, bool]:
    closes = [price for _day, price in history]
    if len(closes) < 2:
        return False, False
    buy = False
    sell = False
    kind = pattern.kind
    if kind == "ma_cross":
        short_n, long_n = pattern.values
        now_s, now_l = sma(closes, short_n), sma(closes, long_n)
        prev_s, prev_l = sma(closes[:-1], short_n), sma(closes[:-1], long_n)
        buy = crossed_up(prev_s, prev_l, now_s, now_l)
        sell = crossed_down(prev_s, prev_l, now_s, now_l)
    elif kind == "rsi":
        low, high = pattern.values
        value = rsi14(closes, 14)
        if value is not None:
            buy = value <= low
            sell = value >= high
    elif kind == "dip":
        drop = pattern.values[0]
        take = pattern.values[1] if len(pattern.values) > 1 else 0.05
        hold_days = int(pattern.values[2]) if len(pattern.values) > 2 else 5
        prev = closes[-2]
        change = (closes[-1] / prev - 1.0) if prev else 0.0
        buy = change <= -drop
        if position is not None:
            gain = closes[-1] / position.buy_price - 1.0 if position.buy_price else 0.0
            held = sum(1 for bar_day, _price in history if bar_day > position.buy_date)
            sell = gain >= take or held >= hold_days
    elif kind == "rsi_hold":
        low, hold_days = pattern.values
        value = rsi14(closes, 14)
        if value is not None:
            buy = value <= low
        if position is not None:
            # 買った翌営業日を起点に、hold_days 営業日後の終値で売る。
            held = sum(1 for bar_day, _price in history if bar_day > position.buy_date)
            sell = held >= int(hold_days) + 1
    elif kind == "golden":
        short_n, long_n = pattern.values
        now_s, now_l = sma(closes, short_n), sma(closes, long_n)
        prev_s, prev_l = sma(closes[:-1], short_n), sma(closes[:-1], long_n)
        buy = crossed_up(prev_s, prev_l, now_s, now_l)
        if position is not None and now_l is not None:
            sell = closes[-1] < now_l
    elif kind == "price_ma":
        length = pattern.values[0]
        now_ma = sma(closes, length)
        prev_ma = sma(closes[:-1], length)
        buy = crossed_up(closes[-2], prev_ma, closes[-1], now_ma)
        sell = crossed_down(closes[-2], prev_ma, closes[-1], now_ma)
    if position is None:
        sell = False
    else:
        buy = False
        if position.buy_date == history[-1][0]:
            sell = False
    return buy, sell


def trade_window(series_map: dict[str, list[tuple[str, float]]]) -> tuple[str, str, list[str]]:
    last_days = [points[-1][0] for points in series_map.values() if points]
    if not last_days:
        raise RuntimeError("対象銘柄の日足がありません")
    end = max(last_days)
    start = (date.fromisoformat(end) - timedelta(days=WINDOW_DAYS - 1)).isoformat()
    days = sorted({day for points in series_map.values() for day, _price in points if start <= day <= end})
    if not days:
        raise RuntimeError("売買対象期間の日足がありません")
    return days[0], days[-1], days


def run_pattern(
    pattern: Pattern,
    universe: list[dict[str, str]],
    series_map: dict[str, list[tuple[str, float]]],
    days: list[str],
) -> tuple[dict, list[dict], list[dict]]:
    account = Account()
    names = {row["symbol"]: row["name"] for row in universe}
    for day in days:
        sold_today: set[str] = set()
        for row in universe:
            symbol = row["symbol"]
            points = series_map.get(symbol) or []
            history = series_until(points, day)
            if not history or history[-1][0] != day:
                continue
            position = account.positions.get(symbol)
            _buy, sell = signals_for(pattern, history, position)
            if position is None or not sell:
                continue
            price = history[-1][1]
            amount = position.shares * price
            account.cash += amount
            account.min_cash = min(account.min_cash, account.cash)
            pnl = amount - position.buy_amount
            account.closed_pnls.append(pnl)
            account.fills.append(
                {
                    "pattern_id": pattern.pattern_id,
                    "date": day,
                    "symbol": symbol,
                    "name": names[symbol],
                    "side": "売り",
                    "price": f"{price:.4f}",
                    "shares": f"{position.shares:.6f}",
                    "amount": f"{amount:.2f}",
                }
            )
            del account.positions[symbol]
            sold_today.add(symbol)
        for row in universe:
            symbol = row["symbol"]
            if symbol in account.positions or symbol in sold_today:
                continue
            if account.cash < BUY_YEN:
                break
            points = series_map.get(symbol) or []
            history = series_until(points, day)
            if not history or history[-1][0] != day:
                continue
            buy, _sell = signals_for(pattern, history, None)
            if not buy:
                continue
            price = history[-1][1]
            if price <= 0:
                continue
            shares = BUY_YEN / price
            account.cash -= BUY_YEN
            account.min_cash = min(account.min_cash, account.cash)
            account.positions[symbol] = Position(
                symbol=symbol,
                name=names[symbol],
                shares=shares,
                buy_date=day,
                buy_price=price,
                buy_amount=BUY_YEN,
                buy_index=len(history) - 1,
            )
            account.fills.append(
                {
                    "pattern_id": pattern.pattern_id,
                    "date": day,
                    "symbol": symbol,
                    "name": names[symbol],
                    "side": "買い",
                    "price": f"{price:.4f}",
                    "shares": f"{shares:.6f}",
                    "amount": f"{BUY_YEN:.2f}",
                }
            )
        if account.cash < -1e-9:
            raise RuntimeError(f"{pattern.pattern_id} の現金がマイナスになった")

    positions_out: list[dict] = []
    position_value = 0.0
    end_day = days[-1]
    for symbol, position in account.positions.items():
        points = series_map.get(symbol) or []
        history = series_until(points, end_day)
        last_date, last_price = history[-1]
        market_value = position.shares * last_price
        position_value += market_value
        positions_out.append(
            {
                "pattern_id": pattern.pattern_id,
                "symbol": symbol,
                "name": position.name,
                "shares": f"{position.shares:.6f}",
                "buy_date": position.buy_date,
                "buy_price": f"{position.buy_price:.4f}",
                "last_date": last_date,
                "last_price": f"{last_price:.4f}",
                "market_value": f"{market_value:.2f}",
                "unrealized": f"{market_value - position.buy_amount:.2f}",
            }
        )
    final_equity = account.cash + position_value
    summary = {
        "pattern_id": pattern.pattern_id,
        "method": pattern.method,
        "params": pattern.params,
        "final_equity": f"{final_equity:.2f}",
        "pnl": f"{final_equity - INITIAL_CASH:.2f}",
        "trade_count": str(len(account.fills)),
        "win_count": str(sum(1 for pnl in account.closed_pnls if pnl > 0)),
        "cash": f"{account.cash:.2f}",
        "position_value": f"{position_value:.2f}",
        "min_cash": f"{account.min_cash:.2f}",
    }
    return summary, account.fills, positions_out


def fill_key(row: dict) -> tuple:
    return (
        row.get("date"),
        row.get("symbol"),
        row.get("side"),
        row.get("price"),
        row.get("shares"),
        row.get("amount"),
    )


def compare_duplicate_ma(
    summaries: list[dict],
    fills: list[dict],
    positions: list[dict],
) -> None:
    by_id = {row["pattern_id"]: row for row in summaries}
    base = by_id.get("ma_25_75")
    extra = by_id.get("extra_ma_25_75")
    if base is None or extra is None:
        raise RuntimeError("移動平均25/75の既存結果または追加結果がありません")
    keys = ("final_equity", "pnl", "trade_count", "win_count", "cash", "position_value", "min_cash")
    mismatched = [key for key in keys if base.get(key) != extra.get(key)]
    base_fills = [fill_key(row) for row in fills if row.get("pattern_id") == "ma_25_75"]
    extra_fills = [fill_key(row) for row in fills if row.get("pattern_id") == "extra_ma_25_75"]
    base_pos = [
        (row.get("symbol"), row.get("shares"), row.get("buy_date"), row.get("market_value"))
        for row in positions
        if row.get("pattern_id") == "ma_25_75"
    ]
    extra_pos = [
        (row.get("symbol"), row.get("shares"), row.get("buy_date"), row.get("market_value"))
        for row in positions
        if row.get("pattern_id") == "extra_ma_25_75"
    ]
    if mismatched or base_fills != extra_fills or base_pos != extra_pos:
        raise RuntimeError(
            "追加の移動平均25/75が既存結果と一致しない: "
            + ",".join(mismatched or ["fills_or_positions"])
        )
    print("extra_ma_25_75 matches ma_25_75", flush=True)


def verify(
    universe: list[dict[str, str]],
    summaries: list[dict],
    fills: list[dict],
    positions: list[dict] | None = None,
) -> None:
    expected = len(PATTERNS) + len(EXTRA_PATTERNS)
    if len(summaries) != expected:
        raise RuntimeError(f"パターン数が {len(summaries)} で、{expected}ではない")
    ids = [row.get("pattern_id") for row in summaries]
    if ids[: len(PATTERNS)] != [pattern.pattern_id for pattern in PATTERNS]:
        raise RuntimeError("既存15パターンの並びが変わっている")
    if set(ids[len(PATTERNS) :]) != EXTRA_PATTERN_IDS:
        raise RuntimeError("追加パターンのIDが揃っていない")
    if any(row.get("asset_type") == "fund" for row in universe):
        raise RuntimeError("投信が対象に入っている")
    fund_symbols = {
        (row.get("symbol") or "").strip()
        for row in read_csv(DATA / "holdings.csv")
        if (row.get("asset_type") or "").strip() == "fund"
    }
    traded = {row["symbol"] for row in fills}
    if traded & fund_symbols:
        raise RuntimeError("約定に投信が入っている")
    for row in summaries:
        if float(row["min_cash"]) < -1e-9 or float(row["cash"]) < -1e-9:
            raise RuntimeError(f"{row['pattern_id']} の資金がマイナス")
        if float(row["final_equity"]) < -1e-9:
            raise RuntimeError(f"{row['pattern_id']} の最終資産がマイナス")
    compare_duplicate_ma(summaries, fills, positions or [])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="架空取引の計算。実際の注文は出さない。")
    parser.add_argument(
        "--saved",
        action="store_true",
        help="保存済みの対象銘柄と日足だけで計算し、差分取得しない",
    )
    return parser.parse_args()


def assert_base_unchanged(previous: list[dict], summaries: list[dict]) -> None:
    prev_base = [row for row in previous if row.get("pattern_id") in BASE_PATTERN_IDS]
    new_base = [row for row in summaries if row.get("pattern_id") in BASE_PATTERN_IDS]
    if len(prev_base) != 15:
        return
    keys = ("pattern_id", "final_equity", "pnl", "trade_count", "win_count", "cash", "position_value", "min_cash")
    for old, new in zip(prev_base, new_base):
        diffs = [key for key in keys if old.get(key) != new.get(key)]
        if diffs:
            raise RuntimeError(f"既存パターン {old.get('pattern_id')} の結果が変わった: {','.join(diffs)}")


def main() -> int:
    args = parse_args()
    previous_summaries = read_csv(DATA / "paper_summary.csv")
    previous_meta = read_csv(DATA / "paper_meta.csv")
    if args.saved:
        universe = read_csv(DATA / "paper_universe.csv")
        if not universe:
            raise RuntimeError("保存済みの対象銘柄がありません")
        print(f"saved universe={len(universe)}", flush=True)
    else:
        universe = select_universe()
        if not universe:
            raise RuntimeError("対象銘柄がありません")
        refresh_target_bars(universe)
    fx = load_daily(FX_PATH) if any(row["currency"] == "USD" for row in universe) else []
    series_map: dict[str, list[tuple[str, float]]] = {}
    bars_start = None
    bars_end = None
    for row in universe:
        raw = load_daily(HISTORY_DIR / f"{row['symbol']}.csv")
        points = to_yen(raw, row["currency"], fx)
        series_map[row["symbol"]] = points
        if points:
            bars_start = points[0][0] if bars_start is None else min(bars_start, points[0][0])
            bars_end = points[-1][0] if bars_end is None else max(bars_end, points[-1][0])
    if args.saved and previous_meta:
        trade_start = previous_meta[0].get("trade_start") or ""
        trade_end = previous_meta[0].get("trade_end") or ""
        days = sorted(
            {
                day
                for points in series_map.values()
                for day, _price in points
                if trade_start <= day <= trade_end
            }
        )
        if not days:
            raise RuntimeError("保存済み売買期間の日足がありません")
    else:
        trade_start, trade_end, days = trade_window(series_map)
    used_start = None
    used_end = None
    for points in series_map.values():
        window_points = [day for day, _price in points if trade_start <= day <= trade_end]
        if not window_points:
            continue
        used_start = window_points[0] if used_start is None else min(used_start, window_points[0])
        used_end = window_points[-1] if used_end is None else max(used_end, window_points[-1])

    summaries: list[dict] = []
    fills: list[dict] = []
    positions: list[dict] = []
    for pattern in ALL_PATTERNS:
        summary, pattern_fills, pattern_positions = run_pattern(pattern, universe, series_map, days)
        summaries.append(summary)
        fills.extend(pattern_fills)
        positions.extend(pattern_positions)
        print(
            f"{pattern.pattern_id} equity={summary['final_equity']} pnl={summary['pnl']} "
            f"trades={summary['trade_count']} wins={summary['win_count']}",
            flush=True,
        )
    verify(universe, summaries, fills, positions)
    if args.saved:
        assert_base_unchanged(previous_summaries, summaries)
        if previous_meta:
            meta = previous_meta[0]
            if (used_start or trade_start) != meta.get("trade_start") or (used_end or trade_end) != meta.get("trade_end"):
                raise RuntimeError("保存済みの売買期間が変わった")
            if str(len(universe)) != (meta.get("universe_count") or str(len(universe))):
                raise RuntimeError("保存済みの対象銘柄数が変わった")

    as_of = now_jst().isoformat(timespec="seconds")
    write_csv(DATA / "paper_universe.csv", universe, UNIVERSE_FIELDS)
    write_csv(
        DATA / "paper_meta.csv",
        [
            {
                "as_of": as_of,
                "trade_start": used_start or trade_start,
                "trade_end": used_end or trade_end,
                "bars_start": bars_start or "",
                "bars_end": bars_end or "",
                "universe_count": str(len(universe)),
                "initial_cash": f"{INITIAL_CASH:.0f}",
                "buy_yen": f"{BUY_YEN:.0f}",
                "note": "架空の取引であり、実際の注文ではない",
            }
        ],
        META_FIELDS,
    )
    write_csv(DATA / "paper_summary.csv", summaries, SUMMARY_FIELDS)
    write_csv(DATA / "paper_fills.csv", fills, FILL_FIELDS)
    write_csv(DATA / "paper_positions.csv", positions, POSITION_FIELDS)
    print(
        f"OK universe={len(universe)} window={used_start}..{used_end} patterns={len(summaries)} fills={len(fills)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
