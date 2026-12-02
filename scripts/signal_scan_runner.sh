#!/bin/bash
# signal_scan_runner.sh — 清除緩存 → 掃描信號 → 提交到 GitHub → 觸發 Railway 部署
#
# 用法：./scripts/signal_scan_runner.sh [args...]
# 會透傳參數給 signal_scanner.py 並附加 --save
#
# 2026-12-02 修正（併發事故後）：
#   1. 掃描段改用「持鎖」而非「等鎖」：舊版只用 read_only 探測等 prices.ddb 解鎖，
#      探測通過後仍可能有第二個 writer（daily_downloader）插入，導致 CSV 被覆寫成 header-only。
#      現以 scripts/db_lock.sh 的 mkdir 原子鎖覆蓋「掃描 + 寫 CSV」整段。
#   2. git commit/push 前檢查必須在 main；push 前 fetch+rebase；永不 force push。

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

# ── 全域 DB 寫入鎖（與 daily_downloader 共用同一把鎖）───────────────
# 鎖目錄：$SCRIPT_DIR/.db_write.lock.d（mkdir 原子操作；見 scripts/db_lock.sh）
# shellcheck source=scripts/db_lock.sh
source "$SCRIPT_DIR/scripts/db_lock.sh"

# Railway CLI：PATH 找不到時回退到已知的 hermes tools 安裝位置
if [ -z "${RAILWAY_CLI:-}" ]; then
  for cand in "$HOME/AppData/Local/hermes/tools"/node-*/railway; do
    if [ -x "$cand" ]; then RAILWAY_CLI="$cand"; break; fi
  done
fi

# Railway 憑證：容許以檔案提供 token，避免 token 出現在 cron 命令列或對話紀錄中。
# 依序：(1) 已有 RAILWAY_TOKEN env → 直接用；(2) 讀 profile state 的 railway_token.txt。
# 絕對不 echo / log token 值，只講「已載入 / 未設定」。
PROFILE_STATE_DIR="${HERMES_PROFILE_DIR:-$HOME/AppData/Local/hermes/profiles/the-brain}/state"
if [ -z "${RAILWAY_TOKEN:-}" ] && [ -f "$PROFILE_STATE_DIR/railway_token.txt" ]; then
  RAILWAY_TOKEN="$(tr -d '\r\n' < "$PROFILE_STATE_DIR/railway_token.txt")"
  export RAILWAY_TOKEN
  echo "🔑 已從 $PROFILE_STATE_DIR/railway_token.txt 載入 RAILWAY_TOKEN（值不顯示）"
fi

echo "🔁 [$(date '+%Y-%m-%d %H:%M:%S %Z')] 信號掃描啟動..."

# 步驟 1：清除 Python 位元組碼緩存（確保不使用舊 .pyc）
echo "🧹 清除 Python 位元組碼緩存..."
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find . -type f -name "*.pyc" -delete 2>/dev/null || true

# 步驟 2：強制重新生成 timestamp 檔案
touch "$SCRIPT_DIR"/**/*.py 2>/dev/null || true

# 步驟 3：取全域 DB 寫入鎖（等不到就明確失敗，絕不靜默繼續寫）
DB_LOCK_WAIT="${DB_LOCK_TIMEOUT:-900}"
set +e
db_lock_acquire "signal_scan:${SCAN_PY_ARGS_LABEL:-$*}" "$DB_LOCK_WAIT"
LOCK_RC=$?
set -e
if [ "$LOCK_RC" != "0" ]; then
  echo "❌ 無法取得 DB 寫入鎖（exit=$LOCK_RC）— 中止掃描：避免與 daily_downloader 併發寫入 prices.ddb / 覆寫 signals CSV" >&2
  exit "$LOCK_RC"
fi
# 任何提早結束（逾時、訊號、錯誤）都要釋放鎖
trap 'db_lock_release' EXIT

# 步驟 4：以純淨進程運行（-B 禁止寫入新 pyc），自動附加 --save
echo "🚀 啟動 signal_scanner.py $* --save"
echo "---"
set +e
run_limited "$SCAN_TIMEOUT" "$PY_BIN" -B "$SCAN_PY_PATH" "$@" --save
SCAN_EXIT=$?
set -e

if [ "$SCAN_EXIT" = "142" ]; then
    echo "❌ 掃描逾時（>${SCAN_TIMEOUT}s）— 已中止，未產生新信號" >&2
    exit 3
fi

echo "---"
echo "🔁 [$(date '+%Y-%m-%d %H:%M:%S %Z')] 掃描完成 (exit=$SCAN_EXIT)"

# 步驟 4b：掃描自檢 — exit=0 不代表有信號（歷史案例：解譯器路徑錯誤導致完全無輸出）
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

# 掃描與 CSV 寫入已完成 → 立刻釋鎖，讓 daily_downloader 可以進場（git 操作不需持 DB 鎖）
db_lock_release
trap - EXIT

# 步驟 5：提交信號 CSV 到 GitHub（版本歷史記錄）
PUSH_FAILED=0
if [ -d "$SCRIPT_DIR/data/signals" ]; then
    echo "📤 提交信號數據到 GitHub..."
    cd "$SCRIPT_DIR"

    # 5a：必須在 main 分支（detached HEAD 曾導致 commit 落在無名分支 → push non-fast-forward 失敗）
    BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    if [ "$BRANCH" != "main" ]; then
        echo "❌ 目前 HEAD 不在 main（HEAD=${BRANCH}）— 拒絕 commit/push。" >&2
        echo "   可能原因：runner 在 detached HEAD 上執行。請人工執行 'git switch main' 修復後重跑。" >&2
        exit 5
    fi

    git add data/signals/latest_signals_*.csv data/signals/daily_signals_*.csv data/signals/sector_counts_*.json data/signals/.gitkeep 2>/dev/null || true

    # 只在有變更時才 commit + push
    if ! git diff --cached --quiet; then
        git commit -m "🤖 auto: update daily signal results [$(date '+%Y-%m-%d %H:%M')]"
        echo "🚂 推送至 GitHub（版本歷史）..."

        # 5b：push 前同步遠端（pull --rebase --autostash），消除 non-fast-forward
        # autostash：cron 工作樹常有其他 job 未提交的 data 檔變更（如 last_update_report.txt），
        # 不帶 autostash 的 rebase 會直接失敗 "cannot rebase: You have unstaged changes"。
        # 絕不使用 --force / reset --hard。
        SYNC_OK=1
        if ! GIT_TERMINAL_PROMPT=0 run_limited "$PUSH_TIMEOUT" git -c rebase.autoStash=true pull --rebase origin main 2>&1; then
            git rebase --abort 2>/dev/null || true
            echo "❌ git pull --rebase origin main 失敗（網絡或衝突）— 已 abort，未 push，未覆蓋任何 commit" >&2
            SYNC_OK=0
        fi

        if [ "$SYNC_OK" = "1" ]; then
            # GIT_TERMINAL_PROMPT=0：cron 無 tty，避免卡在憑證/密語輸入
            if GIT_TERMINAL_PROMPT=0 run_limited "$PUSH_TIMEOUT" git push origin main 2>&1; then
                echo "✅ git push 成功"
            else
                echo "⚠️ 首次 push 被拒（可能期間有別的 writer 推送）— 重試一次：pull --rebase 後再 push" >&2
                if GIT_TERMINAL_PROMPT=0 run_limited "$PUSH_TIMEOUT" git -c rebase.autoStash=true pull --rebase origin main 2>&1 \
                   && GIT_TERMINAL_PROMPT=0 run_limited "$PUSH_TIMEOUT" git push origin main 2>&1; then
                    echo "✅ git push 成功（重試後）"
                else
                    git rebase --abort 2>/dev/null || true
                    echo "❌ git push 失敗（重試後仍失敗）— 未使用 --force，請檢查 GitHub 憑證（remote URL / credential store）" >&2
                    PUSH_FAILED=1
                fi
            fi
        else
            PUSH_FAILED=1
        fi
    else
        echo "⏭️  信號數據無變更，跳過 git push"
    fi

    # 5c：驗證同步狀態（落後/超前都應該是 0 0）
    SYNC="$(git rev-list --left-right --count origin/main...HEAD 2>/dev/null || echo 'unknown')"
    echo "🔎 origin/main...HEAD = $SYNC"
else
    echo "⚠️ data/signals/ 目錄不存在，跳過 git push"
fi

# 步驟 6：直接上傳到 Railway 觸發部署（git push 的 webhook 已失效）
echo "🚀 上傳至 Railway 觸發部署..."
if [ -n "${RAILWAY_CLI:-}" ] && [ -x "$RAILWAY_CLI" ]; then
  # 6a：驗證憑證 — 注意 project token 下 `whoami`（帳號層）必然 Unauthorized，
  # 但 `status --json`（專案層）會成功。所以以 status 為準，whoami 只用於診斷。
  set +e
  run_limited 30 "$RAILWAY_CLI" status --json >/dev/null 2>&1
  RAILWAY_AUTH=$?
  set -e
  if [ "$RAILWAY_AUTH" != "0" ]; then
    echo "⚠️ Railway 憑證不可用（status exit=$RAILWAY_AUTH）— 跳過部署。"
    echo "   設定 RAILWAY_TOKEN（project token）至 state/railway_token.txt，或 RAILWAY_API_TOKEN，或執行 railway login。"
  else
    # --detach：唔跟 build log（Hobby build 30+ 分鐘，會撞 DEPLOY_TIMEOUT）
    run_limited "$DEPLOY_TIMEOUT" "$RAILWAY_CLI" up --service stock-dashboard --environment production --detach -y 2>&1 \
      || echo "⚠️ railway up 失敗或逾時（>${DEPLOY_TIMEOUT}s）"
  fi
else
  echo "⚠️ 找不到 railway CLI（RAILWAY_CLI 未設定或不可執行），跳過部署"
fi

if [ "$PUSH_FAILED" = "1" ]; then
    echo "❌ [$(date '+%Y-%m-%d %H:%M:%S %Z')] 掃描完成，但 git push 失敗 — 信號 CSV 未上傳 GitHub，請檢查憑證" >&2
    exit 2
fi

echo "✅ [$(date '+%Y-%m-%d %H:%M:%S %Z')] 完成"
exit $SCAN_EXIT
