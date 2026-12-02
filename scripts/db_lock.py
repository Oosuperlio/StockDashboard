#!/usr/bin/env python3
"""db_lock.py — 全域 DuckDB 寫入鎖（Python 版，與 scripts/db_lock.sh 共用同一協議）

協議與 db_lock.sh 完全相同：對 `$REPO/.db_write.lock.d` 做 mkdir（原子操作）。
誰 mkdir 成功誰持鎖；持鎖者寫 owner 檔並維持 heartbeat；崩潰後 heartbeat 停止，
等待者在 heartbeat 超過 stale 秒數後可回收殭屍鎖。

給 Python writer 用：
    from db_lock import DbLock, DbLockTimeout
    with DbLock(reason="daily_downloader"):
        ...寫 prices.ddb...

給 shell/CI 用：
    python3 scripts/db_lock.py acquire --timeout 900 --reason x   # exit 9 = 逾時
    python3 scripts/db_lock.py release
    python3 scripts/db_lock.py status
"""

from __future__ import annotations

import argparse
import errno
import os
import shutil
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

EXIT_TIMEOUT = 9
DEFAULT_TIMEOUT = 900
DEFAULT_POLL = 15
DEFAULT_STALE = 900
DEFAULT_MAX_HOLD = 3600

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCK_DIR = Path(os.environ.get("DB_LOCK_DIR") or (REPO_ROOT / ".db_write.lock.d"))


class DbLockTimeout(RuntimeError):
    """等鎖逾時 —— 呼叫者必須中止寫入，不可繼續開 DB。"""


def _log(msg: str) -> None:
    print(f"🔒 [{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


class DbLock:
    def __init__(self, reason: str = "unspecified", timeout: float | None = None,
                 poll: float | None = None, stale: float | None = None,
                 max_hold: float | None = None, lock_dir: Path | None = None):
        self.reason = reason
        self.timeout = float(timeout if timeout is not None else os.environ.get("DB_LOCK_TIMEOUT", DEFAULT_TIMEOUT))
        self.poll = float(poll if poll is not None else os.environ.get("DB_LOCK_POLL", DEFAULT_POLL))
        self.stale = float(stale if stale is not None else os.environ.get("DB_LOCK_STALE_SECS", DEFAULT_STALE))
        self.max_hold = float(max_hold if max_hold is not None else os.environ.get("DB_LOCK_MAX_HOLD", DEFAULT_MAX_HOLD))
        self.lock_dir = Path(lock_dir) if lock_dir else LOCK_DIR
        self.held = False
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None

    # ── internals ────────────────────────────────────────────────────
    def _owner_text(self) -> str:
        return (
            f"pid={os.getpid()}\n"
            f"host={socket.gethostname()}\n"
            f"started={datetime.now().astimezone().isoformat(timespec='seconds')}\n"
            f"reason={self.reason}\n"
            f"cwd={os.getcwd()}\n"
        )

    def _heartbeat(self, hb_path: Path) -> None:
        while not self._hb_stop.wait(30):
            try:
                os.utime(hb_path, None)
            except OSError:
                return

    def _reclaim_if_stale(self) -> bool:
        if not self.lock_dir.is_dir():
            return True
        hb = self.lock_dir / "heartbeat"
        try:
            age = time.time() - hb.stat().st_mtime
        except OSError:
            age = float("inf")
        try:
            held_for = time.time() - (self.lock_dir / "owner").stat().st_mtime
        except OSError:
            held_for = float("inf")
        # 絕對上限：持鎖超過 max_hold 一律回收（涵蓋硬殺後 heartbeat 仍跳動的邊界情況）
        if age < self.stale and held_for < self.max_hold:
            return False
        owner = ""
        try:
            owner = (self.lock_dir / "owner").read_text(encoding="utf-8", errors="replace").replace("\n", " ")
        except OSError:
            pass
        _log(f"⚠️ 偵測到殭屍鎖（heartbeat 已 {int(age) if age != float('inf') else '∞'}s 未更新）：{owner or 'unknown'}，回收中…")
        grave = self.lock_dir.with_name(self.lock_dir.name + f".stale.{os.getpid()}")
        try:
            os.rename(self.lock_dir, grave)
        except OSError:
            return False
        shutil.rmtree(grave, ignore_errors=True)
        return True

    # ── public API ───────────────────────────────────────────────────
    def acquire(self) -> "DbLock":
        if os.environ.get("DB_LOCK_HELD") == "1" and self.lock_dir.is_dir():
            _log("已在鎖內（DB_LOCK_HELD 繼承），略過重複取鎖")
            self.held = True
            return self

        waited = 0.0
        while True:
            try:
                os.mkdir(self.lock_dir)
            except OSError as exc:
                if exc.errno != errno.EEXIST:
                    raise
            else:
                (self.lock_dir / "owner").write_text(self._owner_text(), encoding="utf-8")
                hb = self.lock_dir / "heartbeat"
                hb.touch()
                self._hb_thread = threading.Thread(target=self._heartbeat, args=(hb,), daemon=True)
                self._hb_thread.start()
                os.environ["DB_LOCK_HELD"] = "1"
                self.held = True
                _log(f"✅ 取得 DB 寫入鎖（reason={self.reason}, pid={os.getpid()}）")
                return self

            if self._reclaim_if_stale():
                continue

            if waited >= self.timeout:
                try:
                    holder = (self.lock_dir / "owner").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    holder = "unknown"
                print(
                    f"❌ 等鎖逾時（已等 {int(waited)}s / 上限 {int(self.timeout)}s）：無法取得 {self.lock_dir}\n"
                    f"   持鎖者：{holder.strip()}\n"
                    f"   為避免併發寫入損毀 prices.ddb，本次寫入已中止（exit {EXIT_TIMEOUT}）",
                    file=sys.stderr, flush=True,
                )
                raise DbLockTimeout(f"db lock timeout after {int(self.timeout)}s")

            holder_brief = ""
            try:
                holder_brief = " ".join(
                    line for line in (self.lock_dir / "owner").read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.startswith(("pid=", "reason="))
                )
            except OSError:
                pass
            _log(f"⏳ DB 寫入鎖被佔用（{holder_brief}），等待 {int(self.poll)}s（已等 {int(waited)}s / 上限 {int(self.timeout)}s）")
            time.sleep(self.poll)
            waited += self.poll

    def release(self) -> None:
        if not self.held and not self.lock_dir.is_dir():
            return
        self._hb_stop.set()
        try:
            owner_pid = ""
            for line in (self.lock_dir / "owner").read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("pid="):
                    owner_pid = line.split("=", 1)[1].strip()
                    break
            if owner_pid in ("", str(os.getpid())) or os.environ.get("DB_LOCK_FORCE_RELEASE"):
                shutil.rmtree(self.lock_dir, ignore_errors=True)
                os.environ.pop("DB_LOCK_HELD", None)
                _log("🔓 已釋放 DB 寫入鎖")
        except OSError:
            pass
        self.held = False

    def __enter__(self) -> "DbLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()

    def status(self) -> None:
        if not self.lock_dir.is_dir():
            print(f"UNLOCKED: {self.lock_dir}")
            return
        print(f"LOCKED: {self.lock_dir}")
        try:
            print((self.lock_dir / "owner").read_text(encoding="utf-8", errors="replace").strip())
            print(f"heartbeat_age={int(time.time() - (self.lock_dir / 'heartbeat').stat().st_mtime)}s")
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="全域 DB 寫入鎖")
    ap.add_argument("cmd", choices=["acquire", "release", "status"])
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--reason", default="cli")
    args = ap.parse_args()

    lock = DbLock(reason=args.reason, timeout=args.timeout)
    if args.cmd == "acquire":
        try:
            lock.acquire()
        except DbLockTimeout:
            return EXIT_TIMEOUT
        return 0
    if args.cmd == "release":
        lock.held = True
        lock.release()
        return 0
    lock.status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
