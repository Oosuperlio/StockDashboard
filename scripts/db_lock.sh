#!/bin/bash
# db_lock.sh — 全域 DuckDB 寫入鎖（mkdir 原子鎖）
#
# 背景：2026-12-02 prices.ddb 併發寫入事故
#   daily_downloader.py 與 signal_scanner.py 同時開 data/prices.ddb（DuckDB 獨佔鎖），
#   且掃描器會覆寫當日 signals CSV → US 975 行被壓成 header-only。
#   舊 runner 只有「等鎖」（read_only 探測），冇「持鎖」：探測完解鎖後第二個 writer 仍可插入。
#
# 用法（shell）：
#   bash scripts/db_lock.sh acquire --timeout 900 --reason "signal_scan"
#   bash scripts/db_lock.sh release
#   bash scripts/db_lock.sh status
# 或 source 後用函數：
#   source scripts/db_lock.sh && db_lock_acquire "reason" && ... && db_lock_release
#
# 協議：mkdir 是原子操作 —— 只有一個程序能成功建立 $DB_LOCK_DIR。
#   持鎖者寫 owner 檔並啟動 heartbeat（每 30s touch），崩潰後 heartbeat 停止，
#   等待者在 heartbeat 超過 DB_LOCK_STALE_SECS（預設 900s）後可安全回收。
#
# 退出碼：0=成功取鎖 / 已持鎖；9=等鎖逾時（明確失敗，呼叫者必須中止寫入）

set -uo pipefail

DB_LOCK_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_LOCK_DIR="${DB_LOCK_DIR:-$DB_LOCK_REPO_ROOT/.db_write.lock.d}"
DB_LOCK_TIMEOUT="${DB_LOCK_TIMEOUT:-900}"
DB_LOCK_POLL="${DB_LOCK_POLL:-15}"
DB_LOCK_STALE_SECS="${DB_LOCK_STALE_SECS:-900}"
DB_LOCK_MAX_HOLD="${DB_LOCK_MAX_HOLD:-3600}"   # 硬殺/殭屍鎖的絕對上限（秒）
DB_LOCK_EXIT_TIMEOUT=9

_db_log() { echo "🔒 [$(date '+%H:%M:%S')] $*"; }

_db_owner_alive_heartbeat() {
  # 回傳 0 = heartbeat 仍新鮮（鎖活著）
  local hb="$DB_LOCK_DIR/heartbeat"
  [ -f "$hb" ] || return 1
  local now mtime
  now=$(date +%s)
  mtime=$(stat -c %Y "$hb" 2>/dev/null || echo 0)
  [ $(( now - mtime )) -lt "$DB_LOCK_STALE_SECS" ]
}

_db_reclaim_if_stale() {
  [ -d "$DB_LOCK_DIR" ] || return 0
  local now
  now=$(date +%s)
  # 絕對上限：持鎖超過 DB_LOCK_MAX_HOLD 一律視為殭屍（涵蓋「硬殺後 heartbeat keeper
  # 因父進程成 zombie 而繼續跳動」的邊界情況，避免鎖永久卡死）
  local owner_mtime
  owner_mtime=$(stat -c %Y "$DB_LOCK_DIR/owner" 2>/dev/null || echo "$now")
  if [ $(( now - owner_mtime )) -ge "$DB_LOCK_MAX_HOLD" ]; then
    _db_log "⚠️ 鎖已持有 $(( now - owner_mtime ))s ≥ 上限 ${DB_LOCK_MAX_HOLD}s，強制回收"
  else
    _db_owner_alive_heartbeat && return 1
  fi
  local owner_info=""
  [ -f "$DB_LOCK_DIR/owner" ] && owner_info="$(tr '\n' ' ' < "$DB_LOCK_DIR/owner" 2>/dev/null)"
  _db_log "⚠️ 偵測到殭屍鎖（heartbeat 超過 ${DB_LOCK_STALE_SECS}s 未更新）：${owner_info:-unknown}，回收中…"
  local grave="$DB_LOCK_DIR.stale.$$"
  if mv "$DB_LOCK_DIR" "$grave" 2>/dev/null; then
    rm -rf "$grave" 2>/dev/null || true
    return 0
  fi
  return 1
}

db_lock_acquire() {
  local reason="${1:-unspecified}"
  local timeout="${2:-$DB_LOCK_TIMEOUT}"
  local waited=0

  if [ -n "${DB_LOCK_HELD:-}" ] && [ -d "$DB_LOCK_DIR" ]; then
    _db_log "已在鎖內（DB_LOCK_HELD 繼承），略過重複取鎖"
    return 0
  fi

  mkdir -p "$(dirname "$DB_LOCK_DIR")" 2>/dev/null || true

  while :; do
    if mkdir "$DB_LOCK_DIR" 2>/dev/null; then
      {
        echo "pid=$$"
        echo "host=$(hostname 2>/dev/null || echo unknown)"
        echo "started=$(date '+%Y-%m-%dT%H:%M:%S%z')"
        echo "reason=$reason"
        echo "cwd=$PWD"
      } > "$DB_LOCK_DIR/owner" 2>/dev/null || true
      : > "$DB_LOCK_DIR/heartbeat" 2>/dev/null || true
      # heartbeat keeper：獨立進程，持鎖者死亡即停止（避免硬殺後鎖永久卡住）
      ( while :; do
          sleep 30
          kill -0 "$PPID" 2>/dev/null || exit 0
          touch "$DB_LOCK_DIR/heartbeat" 2>/dev/null || exit 0
        done ) &
      echo "$!" > "$DB_LOCK_DIR/heartbeat_pid" 2>/dev/null || true
      export DB_LOCK_HELD=1
      export DB_LOCK_OWNER_TOKEN="$$-$(date +%s)"
      _db_log "✅ 取得 DB 寫入鎖（reason=${reason}, pid=$$）"
      return 0
    fi

    _db_reclaim_if_stale && continue

    if [ "$waited" -ge "$timeout" ]; then
      echo "❌ 等鎖逾時（已等 ${waited}s / 上限 ${timeout}s）：無法取得 $DB_LOCK_DIR" >&2
      echo "   持鎖者：$(tr '\n' ' ' < "$DB_LOCK_DIR/owner" 2>/dev/null || echo unknown)" >&2
      echo "   為避免併發寫入損毀 prices.ddb，本次寫入已中止（exit ${DB_LOCK_EXIT_TIMEOUT}）" >&2
      return "$DB_LOCK_EXIT_TIMEOUT"
    fi

    _db_log "⏳ DB 寫入鎖被佔用（$(grep -h '^reason=\|^pid=' "$DB_LOCK_DIR/owner" 2>/dev/null | tr '\n' ' ')），等待 ${DB_LOCK_POLL}s（已等 ${waited}s / 上限 ${timeout}s）"
    sleep "$DB_LOCK_POLL"
    waited=$(( waited + DB_LOCK_POLL ))
  done
}

db_lock_release() {
  [ -d "$DB_LOCK_DIR" ] || return 0
  # 只有持有者才釋放（比對 owner 檔記錄的 pid）
  local owner_pid
  owner_pid=$(grep -h '^pid=' "$DB_LOCK_DIR/owner" 2>/dev/null | head -1 | cut -d= -f2)
  if [ -n "${DB_LOCK_FORCE_RELEASE:-}" ] || [ "$owner_pid" = "$$" ] || [ -z "$owner_pid" ]; then
    local hbpid
    hbpid=$(cat "$DB_LOCK_DIR/heartbeat_pid" 2>/dev/null || true)
    [ -n "$hbpid" ] && kill "$hbpid" 2>/dev/null || true
    rm -rf "$DB_LOCK_DIR" 2>/dev/null || true
    unset DB_LOCK_HELD
    _db_log "🔓 已釋放 DB 寫入鎖"
    return 0
  fi
  return 0
}

db_lock_status() {
  if [ -d "$DB_LOCK_DIR" ]; then
    echo "LOCKED: $DB_LOCK_DIR"
    cat "$DB_LOCK_DIR/owner" 2>/dev/null
    local hb="$DB_LOCK_DIR/heartbeat"
    [ -f "$hb" ] && echo "heartbeat_age=$(( $(date +%s) - $(stat -c %Y "$hb") ))s"
  else
    echo "UNLOCKED: $DB_LOCK_DIR"
  fi
}

# ── CLI ──────────────────────────────────────────────────────────────
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  cmd="${1:-status}"; shift || true
  case "$cmd" in
    acquire)
      reason="unspecified"; timeout="$DB_LOCK_TIMEOUT"
      while [ $# -gt 0 ]; do
        case "$1" in
          --reason) reason="$2"; shift 2 ;;
          --timeout) timeout="$2"; shift 2 ;;
          *) shift ;;
        esac
      done
      db_lock_acquire "$reason" "$timeout"
      ;;
    release) db_lock_release ;;
    status) db_lock_status ;;
    *) echo "usage: db_lock.sh {acquire [--reason R] [--timeout S]|release|status}" >&2; exit 2 ;;
  esac
fi
