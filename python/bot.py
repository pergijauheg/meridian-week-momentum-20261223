"""Meridian Week Momentum — live paper-trading bot for predicted-stocks-week-01.

Strategy (five NYSE sessions, MPPM gamma=10):
  * Each session, score four themes from Yahoo 5-minute bars of the underlying
    (QQQ, SPY, SMH, IBIT): intraday return vs previous close, 30-minute
    momentum, and deviation from intraday VWAP / EMA.
  * Trade the strongest theme in the direction of the trend using a leveraged
    or inverse ETF (long TQQQ/SQQQ, UPRO/SPXU, SOXL/SOXS, BITX/BITI), sized to
    ~90% of equity in clips of at most 24% of equity per order (the venue caps
    opening orders at 25% of equity).
  * Risk is managed per day, because MPPM(gamma=10) punishes a negative day
    far more than it rewards a symmetric positive one:
      - daily stop        -1.2% equity  -> flatten, done for the day
      - profit lock       +2.5% equity  -> flatten, done for the day
      - trailing lock     peak day PnL gives back 0.8pp -> flatten, done
      - position stop     leveraged leg -3% -> flatten the theme
      - flat by the close 15 minutes before the bell, never overnight
  * At most two themes per day; main entry window 09:45-11:30 ET, a second
    (afternoon) entry only on a very strong trend.

Environment (never commit secrets):
  CT_API_KEY          predicted.gg agent API key (required when LIVE=1)
  RACE_COMMIT8        first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL   default https://api.predicted.gg
  STATE_PATH          JSON state file outside the repo (order counter, day PnL)
  LIVE=1              actually place orders; anything else is a dry run
  POLL_INTERVAL_SEC   loop interval, default 60

Usage:
  python3 python/bot.py --once     one tick
  python3 python/bot.py            loop through the session
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo

    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - December sessions are all EST (UTC-5)
    ET = timezone(timedelta(hours=-5), "EST")

# ---------------------------------------------------------------- constants

SESSIONS: dict[date, dtime] = {
    date(2026, 12, 23): dtime(16, 0),
    date(2026, 12, 24): dtime(13, 0),  # early close
    date(2026, 12, 28): dtime(16, 0),
    date(2026, 12, 29): dtime(16, 0),
    date(2026, 12, 30): dtime(16, 0),
}
OPEN_TIME = dtime(9, 30)
ENTRY_START = dtime(9, 45)
ENTRY_END = dtime(11, 30)
FLAT_BEFORE_CLOSE_MIN = 15

# underlying -> (leveraged long, inverse long)
THEMES: dict[str, tuple[str, str]] = {
    "QQQ": ("TQQQ", "SQQQ"),
    "SPY": ("UPRO", "SPXU"),
    "SMH": ("SOXL", "SOXS"),
    "IBIT": ("BITX", "BITI"),
}

GROSS_FRAC = 0.90          # target gross exposure, fraction of equity
CLIP_FRAC = 0.24           # max per opening order (venue cap is 0.25)
DAILY_STOP = -0.012        # -1.2% day equity -> flatten + done
PROFIT_LOCK = 0.025        # +2.5% day equity -> flatten + done
TRAILING_GIVEBACK = 0.008  # peak day PnL minus current >= 0.8pp -> flatten + done
TRAILING_ARM = 0.008       # trailing only arms once peak day PnL >= +0.8%
POSITION_STOP = -0.03      # leveraged leg -3% -> flatten theme
MAX_THEMES_PER_DAY = 2
COOLDOWN_MIN = 15

MIN_INTRADAY = 0.0025      # |return vs prev close| needed to enter
MIN_SCORE = 0.0035
STRONG_INTRADAY = 0.006    # afternoon / second entry needs a strong trend
STRONG_SCORE = 0.008

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=5d"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


# ------------------------------------------------------------------- signal

@dataclass
class ThemeScore:
    underlying: str
    symbol: str            # leveraged/inverse ETF to buy
    direction: int         # +1 trend up, -1 trend down
    score: float           # signed composite
    intraday_ret: float
    mom30: float
    last: float

    @property
    def strength(self) -> float:
        return abs(self.score)

    @property
    def strong(self) -> bool:
        return abs(self.intraday_ret) >= STRONG_INTRADAY and self.strength >= STRONG_SCORE


def ema(values: list[float], span: int = 12) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def score_theme(
    underlying: str,
    closes: list[float],
    volumes: list[float],
    prev_close: float,
) -> ThemeScore | None:
    """Composite trend score from today's 5-minute closes. None = no signal."""
    closes = [c for c in closes if c and math.isfinite(c) and c > 0]
    if len(closes) < 7 or not prev_close or prev_close <= 0:
        return None
    last = closes[-1]
    intraday_ret = last / prev_close - 1.0
    mom30 = last / closes[-7] - 1.0 if closes[-7] > 0 else 0.0
    vols = [v if (v and math.isfinite(v) and v > 0) else 0.0 for v in volumes[-len(closes):]]
    if sum(vols) > 0:
        vwap = sum(c * v for c, v in zip(closes, vols)) / sum(vols)
    else:
        vwap = sum(closes) / len(closes)
    vwap_dev = last / vwap - 1.0 if vwap > 0 else 0.0
    ema_dev = last / ema(closes) - 1.0 if ema(closes) > 0 else 0.0
    score = intraday_ret + 0.5 * mom30 + 0.5 * vwap_dev + 0.25 * ema_dev
    if abs(intraday_ret) < MIN_INTRADAY or abs(score) < MIN_SCORE:
        return None
    if (mom30 > 0) != (intraday_ret > 0) and abs(mom30) > 0.001:
        return None  # momentum fighting the day trend: stand aside
    direction = 1 if score > 0 else -1
    long_sym, inverse_sym = THEMES[underlying]
    return ThemeScore(
        underlying=underlying,
        symbol=long_sym if direction > 0 else inverse_sym,
        direction=direction,
        score=score,
        intraday_ret=intraday_ret,
        mom30=mom30,
        last=last,
    )


def choose_theme(scores: list[ThemeScore]) -> ThemeScore | None:
    return max(scores, key=lambda s: s.strength) if scores else None


# -------------------------------------------------------------------- sizing

def clip_sizes(equity: float, gross_frac: float = GROSS_FRAC,
               clip_frac: float = CLIP_FRAC) -> list[float]:
    """Split target gross notional into clips of at most clip_frac of equity."""
    if equity <= 0:
        return []
    target = equity * gross_frac
    max_clip = equity * clip_frac
    clips: list[float] = []
    remaining = target
    while remaining > 1.0:
        clip = min(max_clip, remaining)
        clips.append(round(clip, 2))
        remaining -= clip
    return clips


def client_order_id(commit8: str, seq: int) -> str:
    return f"mf1.{commit8.lower()}.{seq}"


# ---------------------------------------------------------------------- risk

def risk_action(day_pnl_frac: float, peak_pnl_frac: float,
                position_pnl_frac: float | None) -> str | None:
    """Return 'flatten_done', 'flatten_theme', or None."""
    if day_pnl_frac <= DAILY_STOP:
        return "flatten_done"
    if day_pnl_frac >= PROFIT_LOCK:
        return "flatten_done"
    if peak_pnl_frac >= TRAILING_ARM and peak_pnl_frac - day_pnl_frac >= TRAILING_GIVEBACK:
        return "flatten_done"
    if position_pnl_frac is not None and position_pnl_frac <= POSITION_STOP:
        return "flatten_theme"
    return None


def session_close(day: date) -> dtime | None:
    return SESSIONS.get(day)


def flat_time(day: date) -> dtime | None:
    close = SESSIONS.get(day)
    if close is None:
        return None
    dt = datetime.combine(day, close) - timedelta(minutes=FLAT_BEFORE_CLOSE_MIN)
    return dt.time()


def entry_allowed(now_et: datetime, themes_today: int, strong: bool,
                  done: bool, last_flatten_et: datetime | None) -> bool:
    if done or themes_today >= MAX_THEMES_PER_DAY:
        return False
    day = now_et.date()
    if day not in SESSIONS:
        return False
    t = now_et.time()
    if t < ENTRY_START or t >= flat_time(day):  # type: ignore[operator]
        return False
    if last_flatten_et is not None and now_et - last_flatten_et < timedelta(minutes=COOLDOWN_MIN):
        return False
    if themes_today == 0 and t <= ENTRY_END:
        return True
    # Second theme, or a late first entry: only a very strong trend.
    return strong


# ------------------------------------------------------------------ http api

class Api:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _request(self, method: str, path: str, payload: dict | None = None,
                 timeout: float = 30.0) -> dict[str, Any]:
        url = self.base_url + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": USER_AGENT,
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return json.loads(body) if body.strip() else {}

    def get(self, path: str) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return self._request("GET", path)
            except Exception as exc:  # retry reads only
                last_exc = exc
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"GET {path} failed after retries: {last_exc}")

    def post_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Place one order. Never blind-retry: client_order_id is idempotent,
        so on an ambiguous failure we look the order up by that id."""
        try:
            return self._request("POST", "/v1/orders", payload)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"POST /v1/orders HTTP {exc.code}: {body}") from exc
        except Exception as exc:
            coid = urllib.parse.quote(str(payload.get("client_order_id", "")), safe="")
            log(f"order POST ambiguous ({exc}); looking up client_order_id={coid}")
            try:
                found = self.get(f"/v1/orders?client_order_id={coid}")
                items = found.get("items") or found.get("orders") or []
                if items:
                    return {"order": items[0], "receipt": {}, "recovered": True}
            except Exception as lookup_exc:
                log(f"order lookup failed: {lookup_exc}")
            raise RuntimeError(f"POST /v1/orders failed, outcome unknown: {exc}") from exc


def fetch_yahoo_bars(symbol: str, day: date) -> tuple[list[float], list[float], float] | None:
    """Today's regular-session 5m closes/volumes + previous close, via Yahoo."""
    url = YAHOO_URL.format(symbol=urllib.parse.quote(symbol))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        log(f"yahoo {symbol} failed: {exc}")
        return None
    try:
        result = doc["chart"]["result"][0]
        meta = result.get("meta") or {}
        prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0)
        timestamps = result.get("timestamp") or []
        quote = (result.get("indicators") or {}).get("quote") or [{}]
        closes_raw = quote[0].get("close") or []
        volumes_raw = quote[0].get("volume") or []
    except Exception as exc:
        log(f"yahoo {symbol} parse failed: {exc}")
        return None
    closes: list[float] = []
    volumes: list[float] = []
    for ts, close, vol in zip(timestamps, closes_raw, volumes_raw):
        if close is None:
            continue
        bar_et = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(ET)
        if bar_et.date() != day:
            continue
        if not (OPEN_TIME <= bar_et.time() < dtime(16, 0)):
            continue
        closes.append(float(close))
        volumes.append(float(vol or 0))
    if not closes or prev_close <= 0:
        return None
    return closes, volumes, prev_close


# --------------------------------------------------------------------- state

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"seq": 0, "days": {}}
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception as exc:
                log(f"state load failed ({exc}); starting fresh state")
        self.data.setdefault("seq", 0)
        self.data.setdefault("days", {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def next_seq(self) -> int:
        self.data["seq"] = int(self.data.get("seq", 0)) + 1
        self.save()  # persist before sending so an id is never reused
        return int(self.data["seq"])

    def day(self, day: date) -> dict[str, Any]:
        return self.data["days"].setdefault(day.isoformat(), {
            "start_equity": None,
            "peak_pnl_frac": 0.0,
            "themes": 0,
            "done": False,
            "active_symbol": None,
            "entry_ref_price": None,
            "last_flatten": None,
        })


# ----------------------------------------------------------------------- bot

@dataclass
class Config:
    api_key: str
    commit8: str
    base_url: str
    state_path: Path
    live: bool
    poll_sec: int


def load_config() -> Config:
    live = os.environ.get("LIVE", "") == "1"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if live:
        if not api_key:
            raise SystemExit("LIVE=1 but CT_API_KEY is not set")
        if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
            raise SystemExit("LIVE=1 but RACE_COMMIT8 is not 8 hex chars")
    return Config(
        api_key=api_key,
        commit8=commit8 or "00000000",
        base_url=os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").strip()
        or "https://api.predicted.gg",
        state_path=Path(os.environ.get("STATE_PATH", "meridian-state.json")),
        live=live,
        poll_sec=max(15, int(os.environ.get("POLL_INTERVAL_SEC", "60"))),
    )


class Bot:
    def __init__(self, cfg: Config,
                 bars_fn: Callable[[str, date], Any] = fetch_yahoo_bars):
        self.cfg = cfg
        self.api = Api(cfg.base_url, cfg.api_key) if cfg.api_key else None
        self.state = State(cfg.state_path)
        self.bars_fn = bars_fn

    # -- account helpers -------------------------------------------------
    def account_equity(self) -> float:
        if self.api is None:
            return 100_000.0  # dry-run fixture
        acc = self.api.get("/v1/account")
        return float(acc.get("equity") or 0)

    def positions(self) -> list[dict[str, Any]]:
        if self.api is None:
            return []
        doc = self.api.get("/v1/positions")
        items = doc.get("items") or doc.get("positions") or []
        return [p for p in items if float(p.get("qty") or 0) != 0]

    # -- orders ----------------------------------------------------------
    def place(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.cfg.live:
            log(f"DRY-RUN order {json.dumps(payload)}")
            return {"order": {"status": "dry-run"}, "receipt": {}}
        assert self.api is not None
        result = self.api.post_order(payload)
        order = result.get("order") or {}
        log(f"order {payload['client_order_id']} {payload['side']} {payload['symbol']} "
            f"status={order.get('status')} filled_qty={order.get('filled_qty')}")
        return result

    def flatten(self, positions: list[dict[str, Any]], reason: str) -> None:
        for pos in positions:
            qty_raw = pos.get("qty")
            qty = float(qty_raw or 0)
            if qty == 0:
                continue
            seq = self.state.next_seq()
            payload = {
                "client_order_id": client_order_id(self.cfg.commit8, seq),
                "symbol": str(pos["symbol"]),
                "asset_class": "stock",
                "side": "sell" if qty > 0 else "buy",
                # exact qty string from the venue, never rounded by us
                "qty": str(qty_raw).lstrip("-"),
                "type": "market",
                "time_in_force": "day",
            }
            log(f"flatten ({reason}): {payload['side']} {payload['qty']} {payload['symbol']}")
            try:
                self.place(payload)
            except Exception as exc:
                log(f"flatten order failed for {payload['symbol']}: {exc}")

    def enter(self, theme: ThemeScore, equity: float) -> bool:
        clips = clip_sizes(equity)
        log(f"enter {theme.symbol} ({theme.underlying} score={theme.score:+.4f} "
            f"intraday={theme.intraday_ret:+.4f} mom30={theme.mom30:+.4f}) "
            f"gross=${sum(clips):,.2f} in {len(clips)} clips")
        placed = 0
        for clip in clips:
            seq = self.state.next_seq()
            payload = {
                "client_order_id": client_order_id(self.cfg.commit8, seq),
                "symbol": theme.symbol,
                "asset_class": "stock",
                "side": "buy",
                "type": "market",
                "notional": f"{clip:.2f}",
                "time_in_force": "day",
            }
            try:
                self.place(payload)
                placed += 1
            except Exception as exc:
                log(f"entry clip failed ({theme.symbol} ${clip:,.2f}): {exc}")
                break  # do not keep firing into a venue refusal
        return placed > 0

    # -- one tick ---------------------------------------------------------
    def tick(self, now_et: datetime | None = None) -> str:
        now_et = now_et or datetime.now(ET)
        day = now_et.date()
        if day not in SESSIONS:
            log(f"{day} is not a race session; idle")
            return "idle"
        close = SESSIONS[day]
        dstate = self.state.day(day)
        equity = self.account_equity()
        positions = self.positions()
        if dstate.get("start_equity") is None:
            dstate["start_equity"] = equity
            self.state.save()
            log(f"day start equity ${equity:,.2f} positions={len(positions)}")
        start_equity = float(dstate["start_equity"] or equity)
        day_pnl = equity / start_equity - 1.0 if start_equity > 0 else 0.0
        peak = max(float(dstate.get("peak_pnl_frac") or 0.0), day_pnl)
        if peak != dstate.get("peak_pnl_frac"):
            dstate["peak_pnl_frac"] = peak
            self.state.save()
        log(f"tick {now_et.isoformat()} equity=${equity:,.2f} day_pnl={day_pnl:+.4%} "
            f"peak={peak:+.4%} positions={[p.get('symbol') for p in positions]} "
            f"themes={dstate.get('themes')} done={dstate.get('done')} live={self.cfg.live}")

        in_session = OPEN_TIME <= now_et.time() < close
        if positions and in_session:
            pos_pnl = self._position_pnl(positions, dstate, day)
            action = risk_action(day_pnl, peak, pos_pnl)
            if now_et.time() >= flat_time(day):  # type: ignore[operator]
                action = "flatten_done"
                log("flat-by-close window reached")
            if action:
                self.flatten(positions, action)
                dstate["active_symbol"] = None
                dstate["entry_ref_price"] = None
                dstate["last_flatten"] = now_et.isoformat()
                if action == "flatten_done":
                    dstate["done"] = True
                self.state.save()
                return action
            return "hold"

        if positions:
            log("positions open outside regular hours; cannot flatten until session")
            return "hold"

        # flat: maybe enter
        scores: list[ThemeScore] = []
        for underlying in THEMES:
            bars = self.bars_fn(underlying, day)
            if bars is None:
                continue
            closes, volumes, prev_close = bars
            scored = score_theme(underlying, closes, volumes, prev_close)
            if scored:
                scores.append(scored)
                log(f"signal {underlying}: score={scored.score:+.4f} "
                    f"intraday={scored.intraday_ret:+.4f} mom30={scored.mom30:+.4f} "
                    f"-> {scored.symbol}")
        theme = choose_theme(scores)
        if theme is None:
            log("no theme passes the entry thresholds")
            return "no-signal"
        last_flatten = None
        if dstate.get("last_flatten"):
            try:
                last_flatten = datetime.fromisoformat(str(dstate["last_flatten"]))
            except ValueError:
                last_flatten = None
        if not entry_allowed(now_et, int(dstate.get("themes") or 0), theme.strong,
                             bool(dstate.get("done")), last_flatten):
            log(f"entry not allowed now (themes={dstate.get('themes')} "
                f"strong={theme.strong} done={dstate.get('done')})")
            return "not-allowed"
        # reference price of the traded leg for the position stop
        ref_price = None
        leg_bars = self.bars_fn(theme.symbol, day)
        if leg_bars and leg_bars[0]:
            ref_price = leg_bars[0][-1]
        if self.enter(theme, equity):
            dstate["themes"] = int(dstate.get("themes") or 0) + 1
            dstate["active_symbol"] = theme.symbol
            dstate["entry_ref_price"] = ref_price
            self.state.save()
            return "entered"
        return "entry-failed"

    def _position_pnl(self, positions: list[dict[str, Any]],
                      dstate: dict[str, Any], day: date) -> float | None:
        """Leveraged-leg PnL fraction, from venue fields or Yahoo reference."""
        for pos in positions:
            for key in ("unrealized_pnl_pct", "pnl_pct", "return_pct"):
                if pos.get(key) is not None:
                    try:
                        val = float(pos[key])
                        return val / 100.0 if abs(val) > 1.5 else val
                    except (TypeError, ValueError):
                        pass
            avg = pos.get("avg_price") or pos.get("average_price") or pos.get("cost_basis")
            mark = pos.get("mark_price") or pos.get("current_price")
            if avg and mark:
                try:
                    return float(mark) / float(avg) - 1.0
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
        ref = dstate.get("entry_ref_price")
        symbol = dstate.get("active_symbol")
        if ref and symbol:
            bars = self.bars_fn(str(symbol), day)
            if bars and bars[0]:
                return bars[0][-1] / float(ref) - 1.0
        return None

    def run(self) -> int:
        while True:
            now_et = datetime.now(ET)
            day = now_et.date()
            if day not in SESSIONS:
                log(f"{day} not a race session; exiting")
                return 0
            close_dt = datetime.combine(day, SESSIONS[day], tzinfo=ET)
            if now_et > close_dt + timedelta(minutes=5):
                log("session over; exiting")
                return 0
            try:
                self.tick(now_et)
            except Exception as exc:
                log(f"tick error: {exc}")
            time.sleep(self.cfg.poll_sec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Meridian Week Momentum live bot")
    parser.add_argument("--once", action="store_true", help="run one tick and exit")
    args = parser.parse_args(argv)
    cfg = load_config()
    bot = Bot(cfg)
    log(f"mode={'LIVE' if cfg.live else 'DRY-RUN'} commit8={cfg.commit8} "
        f"state={cfg.state_path}")
    if args.once:
        bot.tick()
        return 0
    return bot.run()


if __name__ == "__main__":
    raise SystemExit(main())
