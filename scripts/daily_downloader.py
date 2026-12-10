#!/usr/bin/env python3
"""
Daily stock data downloader using yfinance, writes to DuckDB.
Run via daily_downloader.sh.
Downloads ALL tickers from prices.ddb (signal_scanner universe) + dashboard STOCKS.
"""
import sys
import os
import logging
from datetime import datetime, timedelta

# Suppress yfinance's noisy error logs (e.g. "possibly delisted" on weekends)
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
logging.getLogger("yfinance").propagate = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

# ── Resolve project root ──────────────────────────────────────────────
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import yfinance as yf
import duckdb
import pandas as pd
import numpy as np
import time

def _f(v, default=0.0):
    """Convert to float, replacing NaN with default."""
    try:
        x = float(v)
        return x if not np.isnan(x) else default
    except (ValueError, TypeError):
        return default


def _has_valid_data(row) -> bool:
    """Skip insert if open/high/low/close are all zero/NaN (yfinance garbage row).

    Guards against the zero-price corruption bug: yfinance rate-limited or
    bad batches return rows where every OHLCV field is NaN → _f() converts to
    0.0 → INSERT OR REPLACE writes $0.00 rows that freeze on later runs.
    """
    import math
    for c in ['open', 'high', 'low', 'close']:
        v = row.get(c)
        if v is None:
            continue
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue  # array/scalar conversion failure (numpy 2.x bug) → treat as invalid
        if not math.isnan(x) and x != 0.0:
            return True
    return False


def check_recent_splits(tickers: list, deadline_s: float = 90.0) -> list:
    """Return tickers that had a stock split in the last 30 days.
    These need full history re-download with auto_adjust=True.

    2026-12-10 修正：原本逐隻同步呼叫 yf.Ticker(tk).splits，yfinance 內建重試 +
    無 socket timeout，只要 Yahoo 慢或限流就會無限拖住整個下載器
    （2026-12-08 07:21 那次就是卡死在這裡，殭屍鎖持有 193,206 秒，
    令 DB 停更 4 個交易日）。改為 8 執行緒並行 + 整體 deadline，
    超時就放棄 split 檢查（這只是加分項，不應阻塞數據更新）。
    """
    if os.environ.get("SKIP_SPLIT_CHECK") == "1":
        log.info("SKIP_SPLIT_CHECK=1 — 跳過 split 檢查")
        return []

    import concurrent.futures
    cutoff = datetime.now().date() - timedelta(days=30)

    def _one(tk):
        try:
            splits = yf.Ticker(tk).splits
            if not splits.empty and splits.index[-1].date() >= cutoff:
                return tk
        except Exception:
            return None
        return None

    recent = []
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    try:
        futs = {ex.submit(_one, tk): tk for tk in tickers}
        done, pending = concurrent.futures.wait(futs, timeout=deadline_s)
        for f in done:
            try:
                if f.result():
                    recent.append(f.result())
            except Exception:
                continue
        if pending:
            log.warning("split 檢查超時（%ds），放棄 %d 隻未完成者，繼續下載數據",
                        deadline_s, len(pending))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return recent


def re_download_full_history(ticker: str, mkt_con, prices_con) -> bool:
    """Delete and re-download full price history with auto_adjust=True.
    Used to fix stock split discontinuities."""
    import numpy as np
    try:
        # Delete old
        mkt_con.execute(f"DELETE FROM daily_prices WHERE ticker='{ticker}'")
        prices_con.execute(f"DELETE FROM stock_prices WHERE symbol='{ticker}'")

        # Re-download full history
        data = yf.download(ticker, start='2020-01-01',
                           end=datetime.now().date() + timedelta(days=1),
                           auto_adjust=True, progress=False)
        if data.empty:
            return False

        currency = 'HKD' if ticker.endswith('.HK') else 'USD'
        for _, row in data.iterrows():
            d = row.name.date() if hasattr(row.name, 'date') else row.name
            mkt_con.execute("""
                INSERT OR REPLACE INTO daily_prices
                (ticker, date, open, high, low, close, adj_close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (ticker, d, _f(row['Open']), _f(row['High']), _f(row['Low']),
                  _f(row['Close']), _f(row['Close']), int(_f(row['Volume']))))
            prices_con.execute("""
                INSERT OR REPLACE INTO stock_prices
                (trade_date, symbol, open, high, low, "close", volume, currency)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (d, ticker, _f(row['Open']), _f(row['High']), _f(row['Low']),
                  _f(row['Close']), int(_f(row['Volume'])), currency))
        return True
    except Exception as e:
        log.warning("Full re-download failed for %s: %s", ticker, e)
        return False

# ── Config ────────────────────────────────────────────────────────────
CORE_STOCKS = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA", "JPM",
    "V", "JNJ", "WMT", "PG", "MA", "UNH", "HD", "DIS", "BAC", "NFLX",
    "ADBE", "CRM", "INTC", "AMD", "PYPL", "NKE", "CMCSA", "KO", "PEP",
    "MRK", "ABBV", "TMO", "AVGO", "QCOM", "TXN", "COST", "ORCL", "ABT",
    "DHR", "ACN", "LIN", "CVX", "WFC", "MS", "C", "AXP", "IBM", "CAT",
    "GE", "MCD", "BA", "MMM",
    # Hong Kong stocks
    "0005.HK", "0700.HK", "9988.HK", "3690.HK", "1810.HK",
    "1299.HK", "0001.HK", "0011.HK", "0016.HK", "0012.HK",
]
DB_PATH = os.path.join(PROJECT_ROOT, "data", "market_data.duckdb")
PRICES_DB = os.path.join(PROJECT_ROOT, "data", "prices.ddb")
BATCH_SIZE = 100  # yfinance batch download size
BATCH_DELAY = 1   # seconds between batches

# Download window start, resolved in main() from the DB's oldest latest-date so a
# multi-day outage self-heals instead of leaving a permanent hole (a fixed 10-day
# lookback can never close a gap longer than 10 days). Clamped to MAX_LOOKBACK_DAYS.
DOWNLOAD_START = None
MAX_LOOKBACK_DAYS = 30



# ─── Database helpers ─────────────────────────────────────────────────

def get_market_db():
    """Open market_data.duckdb, ensure daily_prices table exists."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = duckdb.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS daily_prices (
            ticker    VARCHAR,
            date      DATE,
            open      DOUBLE,
            high      DOUBLE,
            low       DOUBLE,
            close     DOUBLE,
            adj_close DOUBLE,
            volume    BIGINT,
            PRIMARY KEY (ticker, date)
        )
    """)
    return con


def get_prices_db():
    """Open prices.ddb, ensure stock_prices table exists."""
    os.makedirs(os.path.dirname(PRICES_DB), exist_ok=True)
    con = duckdb.connect(PRICES_DB)
    con.execute("""
        CREATE TABLE IF NOT EXISTS stock_prices (
            trade_date DATE, symbol VARCHAR,
            open DECIMAL(12,4), high DECIMAL(12,4), low DECIMAL(12,4),
            "close" DECIMAL(12,4), volume BIGINT,
            currency VARCHAR,
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    return con


def load_all_tickers() -> list:
    """
    Return the full list of tickers to download:
    – CORE_STOCKS (always included)
    – All tickers from prices.ddb (signal_scanner universe)
    """
    tickers = set(CORE_STOCKS)
    if os.path.exists(PRICES_DB):
        try:
            con = duckdb.connect(PRICES_DB)
            rows = con.execute(
                "SELECT DISTINCT symbol FROM stock_prices ORDER BY symbol"
            ).fetchall()
            con.close()
            for r in rows:
                tickers.add(r[0])
            log.info("Loaded %d tickers from prices.ddb (total unique: %d)",
                     len(rows), len(tickers))
        except Exception as e:
            log.warning("Could not read prices.ddb tickers: %s", e)
    return sorted(tickers)


def get_latest_market_dates(con):
    """Return dict of {ticker: latest_date} from daily_prices."""
    rows = con.execute(
        "SELECT ticker, MAX(date) FROM daily_prices GROUP BY ticker"
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def get_latest_prices_dates(con):
    """Return dict of {symbol: latest_trade_date} from stock_prices."""
    rows = con.execute(
        "SELECT symbol, MAX(trade_date) FROM stock_prices GROUP BY symbol"
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def normalize_columns(df, ticker):
    """Normalize yfinance DataFrame to consistent column names."""
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]

    df = df.reset_index()
    col_map = {}
    for c in df.columns:
        c_lower = c.strip().lower()
        if c_lower in ("date", "index"):
            col_map[c] = "date"
        elif c_lower == "adj close":
            col_map[c] = "adj_close"
        elif c_lower in ("open", "high", "low", "close", "volume"):
            col_map[c] = c_lower

    df = df.rename(columns=col_map)
    df["ticker"] = ticker
    keep = [c for c in ["date", "ticker", "open", "high", "low", "close", "adj_close", "volume"]
            if c in df.columns]
    return df[keep]


def download_batch(tickers: list) -> dict:
    """
    Download a batch of tickers from yfinance.
    Returns {ticker: pd.DataFrame} with normalized data.
    If the batch fails (e.g. due to NaN tickers), retries in smaller sub-batches.
    """
    today = datetime.now().date()
    if DOWNLOAD_START is not None:
        start = DOWNLOAD_START
    else:
        start = today - timedelta(days=10)  # fallback: last ~7 trading days
    end = today + timedelta(days=1)     # yfinance end is exclusive

    try:
        data = yf.download(tickers, start=start, end=end,
                           auto_adjust=True, progress=False, group_by='ticker')
    except Exception as e:
        log.warning("Batch download failed for %d tickers: %s", len(tickers), e)
        data = pd.DataFrame()  # force empty to trigger retry

    if data.empty:
        # Retry in smaller sub-batches (some tickers cause yfinance to fail entirely)
        if len(tickers) <= 1:
            return {}
        mid = len(tickers) // 2
        log.info("  Empty batch, splitting into sub-batches of %d and %d…", mid, len(tickers) - mid)
        r1 = download_batch(tickers[:mid])
        r2 = download_batch(tickers[mid:])
        r1.update(r2)
        return r1

    results = {}
    for tk in tickers:
        try:
            if len(tickers) == 1:
                df = data.copy()
            else:
                # yfinance MultiIndex with group_by='ticker': (Ticker, Price) — tickers in level 0
                if tk not in data.columns.get_level_values(0):
                    continue
                df = data.xs(tk, axis=1, level=0).copy()

            if df.empty or len(df) == 0:
                continue

            df = df.reset_index()
            col_map = {}
            for c in df.columns:
                c_lower = c.strip().lower()
                if c_lower in ("date", "index"):
                    col_map[c] = "date"
                elif c_lower == "adj close":
                    col_map[c] = "adj_close"
                elif c_lower in ("open", "high", "low", "close", "volume"):
                    col_map[c] = c_lower
            df = df.rename(columns=col_map)
            df["ticker"] = tk
            keep = [c for c in ["date", "ticker", "open", "high", "low", "close", "adj_close", "volume"]
                    if c in df.columns]
            results[tk] = df[keep]
        except Exception:
            continue

    return results


def write_to_both_dbs(mkt_con, prices_con, ticker: str, df: pd.DataFrame):
    """Write the same data to both market_data.duckdb and prices.ddb."""
    currency = 'HKD' if ticker.endswith('.HK') else 'USD'

    # Write to market_data.duckdb (daily_prices)
    mkt_con.execute("BEGIN TRANSACTION")
    try:
        for _, row in df.iterrows():
            if not _has_valid_data(row):
                log.warning("  %s: all-NaN/zero row on %s — skipping insert", ticker, row.get("date"))
                continue
            d = row["date"]
            if hasattr(d, "date"):
                d = d.date()
            elif hasattr(d, "strftime"):
                d = d.strftime("%Y-%m-%d")
            mkt_con.execute("""
                INSERT OR REPLACE INTO daily_prices
                (ticker, date, open, high, low, close, adj_close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                row["ticker"], d,
                _f(row["open"]), _f(row["high"]), _f(row["low"]),
                _f(row["close"]),
                _f(row.get("adj_close", row["close"])),
                int(_f(row["volume"]))
            ))
        mkt_con.execute("COMMIT")
    except Exception:
        mkt_con.execute("ROLLBACK")
        raise

    # Write to prices.ddb (stock_prices)
    prices_con.execute("BEGIN TRANSACTION")
    try:
        for _, row in df.iterrows():
            if not _has_valid_data(row):
                continue  # already warned in market_data write above
            d = row["date"]
            if hasattr(d, "date"):
                d = d.date()
            elif hasattr(d, "strftime"):
                d = d.strftime("%Y-%m-%d")
            prices_con.execute("""
                INSERT OR REPLACE INTO stock_prices
                (trade_date, symbol, open, high, low, "close", volume, currency)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (d, ticker,
                  _f(row["open"]), _f(row["high"]), _f(row["low"]),
                  _f(row["close"]),
                  int(_f(row["volume"])),
                  currency))
        prices_con.execute("COMMIT")
    except Exception:
        prices_con.execute("ROLLBACK")
        raise


# ─── Main ─────────────────────────────────────────────────────────────

def _exit_code(updated, skipped, failed):
    """誠實的 exit code（2026-12-02 修正）。

    舊版 `return 0 if not failed else 1` 的問題：
      1. 1 隻 flaky ticker 失敗就 exit 1 → cron 當「腳本失敗」發錯誤通知，
         即使 1000+ 隻已成功更新（假警報）。
      2. 「全部 skipped（無新數據）」其實正常，但 exit code 分不出來。

    0 = 正常（無失敗；全 skipped 亦正常，例如非交易日）
    1 = 部分失敗（有失敗但仍有成功更新）→ 有警告的成功
    2 = 全滅（有失敗且 0 檔更新）→ 真正失敗
    """
    if not failed:
        return 0
    return 1 if updated else 2


def _status_label(rc):
    return {0: "ok", 1: "partial_fail", 2: "total_fail"}.get(rc, "unknown")


def main():
    # Build full ticker list
    all_tickers = load_all_tickers()
    # DL_LIMIT=N：只處理前 N 隻（測試 exit-code / 鎖 / 報告格式用，預設 0 = 全部）
    try:
        _limit = int(os.environ.get("DL_LIMIT", "0") or 0)
    except ValueError:
        _limit = 0
    if _limit > 0:
        all_tickers = all_tickers[:_limit]
        log.info("DL_LIMIT=%d — 只處理前 %d 隻（測試模式）", _limit, _limit)
    log.info("Total unique tickers to check: %d", len(all_tickers))

    mkt_con = get_market_db()
    prices_con = get_prices_db()

    # ── Check for recent stock splits (core only for speed) ──
    log.info("Checking for recent stock splits (core stocks)…")
    core_for_split = [t for t in all_tickers if not t.endswith('.HK')][:50]
    split_tickers = check_recent_splits(core_for_split)
    if split_tickers:
        log.info("Found %d stocks with recent splits: %s", len(split_tickers), split_tickers)
        for tk in split_tickers:
            log.info("  Re-downloading full history for %s (split detected)…", tk)
            if re_download_full_history(tk, mkt_con, prices_con):
                log.info("  %s: full history re-downloaded with adjusted prices", tk)
    else:
        log.info("No recent splits detected")

    # Get latest dates from both DBs to skip up-to-date tickers
    mkt_dates = get_latest_market_dates(mkt_con)
    today = datetime.now().date()

    # Resolve the download window from DB coverage so an outage longer than the
    # fixed 10-day lookback still gets healed (bounded by MAX_LOOKBACK_DAYS).
    global DOWNLOAD_START
    known = [d for d in mkt_dates.values() if d]
    earliest = min(known) if known else today
    DOWNLOAD_START = max(
        min(earliest - timedelta(days=3), today - timedelta(days=10)),
        today - timedelta(days=MAX_LOOKBACK_DAYS),
    )
    log.info("Download window starts %s (oldest latest date in DB: %s)", DOWNLOAD_START, earliest)

    # Also get latest close to detect $0 data that needs re-download
    mkt_closes = {}
    rows = mkt_con.execute(
        "SELECT ticker, close FROM daily_prices WHERE date = (SELECT MAX(date) FROM daily_prices) AND close IS NOT NULL"
    ).fetchall()
    for r in rows:
        mkt_closes[r[0]] = r[1]

    # Filter to tickers that might need updating
    stale = []
    for tk in all_tickers:
        ld = mkt_dates.get(tk)
        close_val = mkt_closes.get(tk)
        # Also re-download if latest close is $0 (yfinance failure on prior run)
        if ld is None or ld < today or (ld == today and close_val == 0.0):
            stale.append(tk)

    log.info("Tickers needing update (no data for today): %d / %d",
             len(stale), len(all_tickers))

    if not stale:
        log.info("All tickers are up to date!")
        print(f"📡 每日數據更新 | {today}\n- 更新: 0 檔\n- 所有 {len(all_tickers)} 檔已是最新\n- 最新數據日期: {today}\n\nSTATUS=ok EXIT_CODE=0")
        mkt_con.close()
        prices_con.close()
        return 0

    # Download in batches
    updated, skipped, failed = [], [], []
    for i in range(0, len(stale), BATCH_SIZE):
        batch = stale[i:i + BATCH_SIZE]
        log.info("Batch %d/%d (%d tickers): %s …",
                 i // BATCH_SIZE + 1,
                 (len(stale) + BATCH_SIZE - 1) // BATCH_SIZE,
                 len(batch), batch[0])

        results = download_batch(batch)
        if not results:
            log.info("  No new data for this batch")
            time.sleep(BATCH_DELAY)
            continue

        for tk, df in results.items():
            try:
                write_to_both_dbs(mkt_con, prices_con, tk, df)
                updated.append(tk)
                log.info("  %s: updated %d rows", tk, len(df))
            except Exception as e:
                failed.append((tk, str(e)))
                log.error("  %s: FAILED - %s", tk, e)

        # Fallback: retry tickers missing from batch results (solo download)
        missing = [tk for tk in batch if tk not in results and tk not in failed]
        if missing:
            log.info("  %d tickers missing from batch, retrying individually…", len(missing))
            for tk in missing:
                try:
                    df = download_batch([tk])
                    if tk in df and not df[tk].empty:
                        write_to_both_dbs(mkt_con, prices_con, tk, df[tk])
                        updated.append(tk)
                        log.info("  %s: updated (solo retry)", tk)
                    else:
                        skipped.append(tk)
                except Exception as e:
                    skipped.append(tk)
                    log.debug("  %s: solo retry failed: %s", tk, e)

        # Tickers in batch that got no results are skipped
        for tk in batch:
            if tk not in results and tk not in failed:
                skipped.append(tk)
                log.info("  %s: skipped (no new data)", tk)

        time.sleep(BATCH_DELAY)

    # Summary
    mkt_con.close()
    prices_con.close()

    row = duckdb.connect(DB_PATH).execute(
        "SELECT MAX(date) FROM daily_prices"
    ).fetchone()
    latest_overall = str(row[0]) if row and row[0] else "N/A"

    now_str = datetime.now().strftime("%Y-%m-%d")
    lines = [f"📡 每日數據更新 | {now_str}"]
    lines.append(f"- 總檔數: {len(all_tickers)}")
    lines.append(f"- 更新: {len(updated)} 檔")
    lines.append(f"- 跳過: {len(skipped)} 檔（無新數據）")
    lines.append(f"- 失敗: {len(failed)} 檔")
    lines.append(f"- 最新數據日期: {latest_overall}")
    if failed:
        lines.append("")
        lines.append("❌ 失敗股票：")
        for t, err in failed[:10]:
            lines.append(f"  • {t}: {err}")
        if len(failed) > 10:
            lines.append(f"  … 還有 {len(failed) - 10} 檔")
    rc = _exit_code(updated, skipped, failed)
    lines.append("")
    lines.append(f"STATUS={_status_label(rc)} EXIT_CODE={rc}")
    report = "\n".join(lines)
    print(report)

    report_path = os.path.join(PROJECT_ROOT, "data", "last_update_report.txt")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w") as f:
        f.write(report)

    return rc


if __name__ == "__main__":
    sys.exit(main())
