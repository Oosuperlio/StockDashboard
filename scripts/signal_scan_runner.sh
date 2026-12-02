#!/bin/bash
# signal_scan_runner.sh — 清除緩存 → 掃描信號 → 提交到 GitHub → 觸發 Railway 部署
#
# 用法：./scripts/signal_scan_runner.sh [args...]
# 會透傳參數給 signal_scanner.py 並附加 --save

set -euo pipefail

RAILWAY_CLI="${RAILWAY_CLI:-$(command -v railway || true)}"

# Python 解譯器：不可硬編碼 /usr/bin/python3（2026-12-02 修正）
# 在 Windows / 非 system-python 主機上該路徑不存在，perl exec 會靜默失敗並回傳 exit=0，
# 導致掃描「看似成功」但完全沒有輸出、也沒有產生 CSV。改為從 PATH 解析，找不到就大聲失敗。
PY_BIN="${PY_BIN:-$(command -v python3 || true)}"
if [ -z "$PY_BIN" ]; then
  echo "❌ 找不到 python3（PATH 中無可用解譯器）— 無法執行掃描" >&2
  exit 4
fi

# 每步硬性逾時（macOS 無 timeout/gtimeout，用 perl alarm 實作）
# 2026-11-30 修正：整支腳本曾在 cron 環境 900s 逾時而無任何輸出；
# 掃描實測僅 ~80s，故對每個外部步驟加上上限，避免單步卡死拖垮整支腳本。
run_limited() {
  local secs="$1"; shift
  perl -e 'alarm shift; exec @ARGV' "$secs" "$@"
}
# 可用環境變數覆寫（cron 想更保守可設 SCAN_TIMEOUT=300）
SCAN_TIMEOUT="${SCAN_TIMEOUT:-600}"
PUSH_TIMEOUT="${PUSH_TIMEOUT:-240}"
DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-300}"

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$SCRIPT_DIR"

# MSYS/git-bash 下原生 python/git 不做路徑轉換，需自行轉成 Windows 形式（2026-12-02 修正）
if command -v cygpath >/dev/null 2>&1; then
  SCAN_PY_PATH="$(cygpath -m "$SCRIPT_DIR/signal_scanner.py")"
else
  SCAN_PY_PATH="$SCRIPT_DIR/signal_scanner.py"
fi

echo "🔁 [$(date '+%Y-%m-%d %H:%M:%S %Z')] 信號掃描啟動..."

# 步驟 1：清除 Python 位元組碼緩存（確保不使用舊 .pyc）
echo "🧹 清除 Python 位元組碼緩存..."
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find . -type f -name "*.pyc" -delete 2>/dev/null || true

# 步驟 2：強制重新生成 timestamp 檔案
touch "$SCRIPT_DIR"/**/*.py 2>/dev/null || true

# 步驟 3：以純淨進程運行（-B 禁止寫入新 pyc），自動附加 --save
echo "🚀 啟動 signal_scanner.py $* --save"
echo "---"
set +e
# 等待 prices.ddb 解鎖（daily_downloader.py 可能同時在寫入；DuckDB 為獨佔鎖）
LOCK_WAIT="${LOCK_WAIT:-300}"
waited=0
while [ "$waited" -lt "$LOCK_WAIT" ]; do
  if "$PY_BIN" -c "import duckdb; duckdb.connect('data/prices.ddb', read_only=True).close()" >/dev/null 2>&1; then
    break
  fi
  echo "⏳ prices.ddb 被其他程序鎖定，等待 15s（已等 ${waited}s / 上限 ${LOCK_WAIT}s）"
  sleep 15
  waited=$((waited + 15))
done
run_limited "$SCAN_TIMEOUT" "$PY_BIN" -B "$SCAN_PY_PATH" "$@" --save
SCAN_EXIT=$?
set -e

if [ "$SCAN_EXIT" = "142" ]; then
    echo "❌ 掃描逾時（>${SCAN_TIMEOUT}s）— 已中止，未產生新信號" >&2
    exit 3
fi

echo "---"
echo "🔁 [$(date '+%Y-%m-%d %H:%M:%S %Z')] 掃描完成 (exit=$SCAN_EXIT)"

# 步驟 3b：掃描自檢 — exit=0 不代表有信號（歷史案例：解譯器路徑錯誤導致完全無輸出）
LATEST_CSV=$(ls -t "$SCRIPT_DIR"/data/signals/daily_signals_*.csv 2>/dev/null | head -1 || true)
if [ -n "${LATEST_CSV:-}" ]; then
  ROWS=$(( $(wc -l < "$LATEST_CSV") - 1 ))
  echo "📄 最新 CSV：$(basename "$LATEST_CSV")（${ROWS} 個信號）"
  if [ "$ROWS" -le 0 ]; then
    echo "❌ 警告：最新 CSV 為 header-only，掃描未真正產生信號" >&2
  fi
else
  echo "❌ 警告：找不到任何 daily_signals CSV" >&2
fi

# 步驟 4：提交信號 CSV 到 GitHub（版本歷史記錄）
PUSH_FAILED=0
if [ -d "$SCRIPT_DIR/data/signals" ]; then
    echo "📤 提交信號數據到 GitHub..."
    cd "$SCRIPT_DIR"
    git add data/signals/latest_signals_*.csv data/signals/daily_signals_*.csv data/signals/sector_counts_*.json data/signals/.gitkeep 2>/dev/null || true

    # 只在有變更時才 commit + push
    if ! git diff --cached --quiet; then
        git commit -m "🤖 auto: update daily signal results [$(date '+%Y-%m-%d %H:%M')]"
        echo "🚂 推送至 GitHub（版本歷史）..."
        # GIT_TERMINAL_PROMPT=0：cron 無 tty，避免卡在憑證/密語輸入
        if ! GIT_TERMINAL_PROMPT=0 run_limited "$PUSH_TIMEOUT" git push origin main 2>&1; then
            echo "❌ git push 失敗 — 詳細錯誤見上方輸出。請檢查 GitHub 憑證（remote URL / credential store）" >&2
            PUSH_FAILED=1
        else
            echo "✅ git push 成功"
        fi
    else
        echo "⏭️  信號數據無變更，跳過 git push"
    fi
else
    echo "⚠️ data/signals/ 目錄不存在，跳過 git push"
fi

# 步驟 5：直接上傳到 Railway 觸發部署（git push 的 webhook 已失效）
echo "🚀 上傳至 Railway 觸發部署..."
if [ -n "${RAILWAY_CLI:-}" ] && [ -x "$RAILWAY_CLI" ]; then
  run_limited "$DEPLOY_TIMEOUT" "$RAILWAY_CLI" up 2>&1 || echo "⚠️ railway up 失敗或逾時（>${DEPLOY_TIMEOUT}s），請檢查 Railway CLI 是否已登入"
else
  echo "⚠️ 找不到 railway CLI（RAILWAY_CLI 未設定或不可執行），跳過部署"
fi

if [ "$PUSH_FAILED" = "1" ]; then
    echo "❌ [$(date '+%Y-%m-%d %H:%M:%S %Z')] 掃描完成，但 git push 失敗 — 信號 CSV 未上傳 GitHub，請檢查憑證" >&2
    exit 2
fi

echo "✅ [$(date '+%Y-%m-%d %H:%M:%S %Z')] 完成"
exit $SCAN_EXIT
