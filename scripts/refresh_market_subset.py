#!/usr/bin/env python3
"""refresh_market_subset.py — 只更新指定市場（預設港股）的日線數據。

用途：daily_downloader.py 會一次處理全部 ~1,120 檔（10-20 分鐘）。當只有
某一市場的報告需要即時數據（例如港股信號報告）或想先補回缺口、又不想跑全量時，
用這支腳本只抓該市場的 symbols，寫入 market_data.duckdb + prices.ddb（同一套
寫入邏輯，透過 import daily_downloader 復用，避免第二套 loader 造成不一致）。

用法：
    python3 scripts/refresh_market_subset.py            # 港股 .HK
    python3 scripts/refresh_market_subset.py --market us
    python3 scripts/refresh_market_subset.py --market hk --lookback-days 30

環境變數：
    REFRESH_LOOKBACK_DAYS  （預設 20）回溯日曆天數
    DB_LOCK_TIMEOUT        （沿用 db_lock 預設 900s）
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import duckdb  # noqa: E402

import daily_downloader as dd  # noqa: E402
from db_lock import DbLock, DbLockTimeout  # noqa: E402


def list_symbols(market: str) -> list:
    con = duckdb.connect(str(ROOT / "data" / "prices.ddb"), read_only=True)
    try:
        if market == "hk":
            rows = con.execute(
                "SELECT DISTINCT symbol FROM stock_prices WHERE symbol LIKE '%.HK' ORDER BY symbol"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT DISTINCT symbol FROM stock_prices "
                "WHERE symbol NOT LIKE '%.HK' ORDER BY symbol"
            ).fetchall()
    finally:
        con.close()
    return [r[0] for r in rows]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="hk", choices=["hk", "us"])
    ap.add_argument("--lookback-days", type=int,
                    default=int(os.environ.get("REFRESH_LOOKBACK_DAYS", "20")))
    ap.add_argument("--batch-size", type=int, default=dd.BATCH_SIZE)
    ap.add_argument("--until", default=None,
                    help="只寫入 <= 此日期（YYYY-MM-DD）的 bar。盤中重跑時用來排除"
                         "未完成的當日 bar，令信號基於最後一個完整交易日。")
    args = ap.parse_args()

    until = datetime.strptime(args.until, "%Y-%m-%d").date() if args.until else None

    symbols = list_symbols(args.market)
    print(f"📡 小市場刷新 | market={args.market} | {len(symbols)} 檔 | "
          f"lookback={args.lookback_days}d | {datetime.now():%Y-%m-%d %H:%M:%S}")
    if not symbols:
        print("❌ 找不到任何 symbol")
        return 2

    dd.DOWNLOAD_START = datetime.now().date() - timedelta(days=args.lookback_days)

    try:
        with DbLock(reason=f"refresh_market_subset:{args.market}"):
            mkt = dd.get_market_db()
            prc = dd.get_prices_db()
            updated = 0
            empty = []
            try:
                for i in range(0, len(symbols), args.batch_size):
                    batch = symbols[i:i + args.batch_size]
                    res = dd.download_batch(batch)
                    for tk, df in res.items():
                        try:
                            if until is not None:
                                dcol = df["date"].dt.date if hasattr(df["date"], "dt") else df["date"]
                                df = df[[d <= until for d in dcol]]
                                if df.empty:
                                    empty.append(tk)
                                    continue
                            dd.write_to_both_dbs(mkt, prc, tk, df)
                            updated += 1
                        except Exception as e:  # noqa: BLE001
                            print(f"⚠️  寫入失敗 {tk}: {type(e).__name__}: {e}")
                    for tk in batch:
                        if tk not in res:
                            empty.append(tk)
                    print(f"  batch {i // args.batch_size + 1}: "
                          f"{len(res)}/{len(batch)} 有數據（累計 {updated}）", flush=True)
            finally:
                # 寫完立即驗證最新日期（讀同一連線）
                try:
                    latest = mkt.execute(
                        "SELECT MAX(date) FROM daily_prices"
                    ).fetchone()[0]
                except Exception:
                    latest = None
                mkt.close()
                prc.close()
    except DbLockTimeout as e:
        print(f"❌ 取不到 DB 寫入鎖，中止：{e}")
        return 9

    print(f"✅ 完成：{updated}/{len(symbols)} 檔寫入 | market_data 最新日期={latest}")
    if empty:
        print(f"⚠️  {len(empty)} 檔無新數據：{', '.join(empty[:10])}"
              + (" …" if len(empty) > 10 else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
