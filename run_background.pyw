from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "radar.log"
MAX_LOG_BYTES = 2 * 1024 * 1024  # 2 MB

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000 if os.name == "nt" else 0)


def resolve_git_exe() -> str:
    mingit = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "MinGit" / "cmd" / "git.exe"
    if mingit.exists():
        return str(mingit)
    return "git"


def run_git(git_exe: str, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return subprocess.run(
        [git_exe, *args],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )


def rotate_log_if_needed() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_LOG_BYTES:
        backup = LOG_DIR / "radar.log.1"
        if backup.exists():
            backup.unlink()
        LOG_FILE.replace(backup)


def main_background() -> int:
    os.chdir(BASE_DIR)
    rotate_log_if_needed()

    # Chống chạy chồng 2 tiến trình cùng lúc (ví dụ vừa mở máy trùng giờ lịch 30 phút)
    lock_path = LOG_DIR / "radar.lock"
    if lock_path.exists():
        age_sec = datetime.now().timestamp() - lock_path.stat().st_mtime
        if age_sec < 480:  # < 8 phút
            return 0
    lock_path.write_text(str(os.getpid()), encoding="utf-8")

    log_stream = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    # Khi chạy bằng pythonw.exe, sys.stdout/stderr là None -> trỏ thẳng vào file log
    sys.stdout = log_stream
    sys.stderr = log_stream

    print(f"\n==================== [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] BẮT ĐẦU PHIÊN QUÉT NGẦM ====================")

    git_exe = resolve_git_exe()

    # 1. Kéo bản seen_jobs.json & radar_state.json mới nhất từ GitHub (nếu có)
    try:
        pull_res = run_git(git_exe, ["pull", "--rebase", "--autostash", "origin", "main"], timeout=35)
        if pull_res.returncode != 0:
            logging.warning("[Git Pull] Không thể pull trước phiên quét: %s", pull_res.stderr.strip())
    except Exception as exc:
        print(f"[Git Pull] Bỏ qua đồng bộ đầu phiên ({exc})")

    # 2. Chạy luồng chính của AI Job Radar
    sys.argv = [str(BASE_DIR / "main.py")]
    from main import main as radar_main

    exit_code = 0
    try:
        exit_code = radar_main()
    except Exception as exc:
        logging.exception("[Fatal] Lỗi không mong muốn trong phiên quét ngầm: %s", exc)
        exit_code = 1

    # 3. Tự động commit & push seen_jobs.json và radar_state.json lên GitHub nếu có thay đổi
    try:
        diff_res = run_git(git_exe, ["diff", "--quiet", "data/"])
        if diff_res.returncode != 0:
            run_git(git_exe, ["add", "data/seen_jobs.json", "data/radar_state.json"])
            commit_res = run_git(
                git_exe,
                ["commit", "-m", "chore(radar-pc): update radar state & seen_jobs [skip ci]"],
            )
            if commit_res.returncode == 0:
                run_git(git_exe, ["pull", "--rebase", "origin", "main"], timeout=35)
                push_res = run_git(git_exe, ["push", "origin", "main"], timeout=45)
                if push_res.returncode == 0:
                    logging.info("[Git Sync] Đã đẩy data/ mới nhất lên GitHub.")
                else:
                    logging.warning("[Git Push] Chưa đẩy được lên GitHub: %s", push_res.stderr.strip())
    except Exception as exc:
        logging.warning("[Git Sync] Lỗi nhẹ khi đồng bộ data/: %s", exc)
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except Exception:
            pass

    log_stream.flush()
    log_stream.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main_background())
