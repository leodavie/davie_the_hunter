from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_SEEN_JOBS = 5000


class SeenJobsStore:
    """Quản lý trạng thái các job đã quét trong data/seen_jobs.json."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self._seen: dict[str, str] = {}
        self._dirty: bool = False
        self.load()

    def load(self) -> None:
        if not self.file_path.exists():
            self._seen = {}
            return
        try:
            raw = self.file_path.read_text(encoding="utf-8").strip()
            if not raw:
                self._seen = {}
                return
            data = json.loads(raw)
            if isinstance(data, dict):
                self._seen = {str(k): str(v) for k, v in data.items()}
            elif isinstance(data, list):
                # Tương thích ngược nếu user tự sửa thành list ID
                now_iso = datetime.now(timezone.utc).isoformat()
                self._seen = {str(item): now_iso for item in data}
            else:
                self._seen = {}
        except Exception as exc:
            logger.warning("Không thể đọc %s (%s). Khởi tạo mới bộ nhớ.", self.file_path, exc)
            self._seen = {}

    def __len__(self) -> int:
        return len(self._seen)

    def is_seen(self, job_id: str) -> bool:
        return job_id in self._seen

    def mark_seen(self, job_id: str) -> None:
        if job_id not in self._seen:
            self._seen[job_id] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._dirty = True

    def mark_many_seen(self, job_ids: list[str]) -> int:
        added = 0
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for job_id in job_ids:
            if job_id not in self._seen:
                self._seen[job_id] = now_iso
                added += 1
        if added > 0:
            self._dirty = True
        return added

    def save(self) -> None:
        if not self._dirty and self.file_path.exists():
            return

        self.file_path.parent.mkdir(parents=True, exist_ok=True)

        # Giữ lại tối đa MAX_SEEN_JOBS bản ghi mới nhất theo timestamp để file không phình to
        if len(self._seen) > MAX_SEEN_JOBS:
            sorted_items = sorted(self._seen.items(), key=lambda kv: kv[1])
            self._seen = dict(sorted_items[-MAX_SEEN_JOBS:])

        tmp_path = self.file_path.with_suffix(".json.tmp")
        content = json.dumps(self._seen, indent=2, ensure_ascii=False) + "\n"
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, self.file_path)
        self._dirty = False
        logger.info("Đã lưu %d bản ghi vào %s", len(self._seen), self.file_path)


class RadarStateStore:
    """Lưu thống kê hoạt động trong ngày để gửi tin nhắn điểm danh mỗi sáng (data/radar_state.json)."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.data: dict[str, int | str] = {
            "last_morning_report_date": "",
            "runs_since_last_report": 0,
            "new_jobs_checked_since_last_report": 0,
            "alerts_sent_since_last_report": 0,
            "last_alert_at": "",
        }
        self._dirty = False
        self.load()

    def load(self) -> None:
        if not self.file_path.exists():
            return
        try:
            raw = self.file_path.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
        except Exception as exc:
            logger.warning("Không đọc được %s (%s), dùng mặc định.", self.file_path, exc)

    def record_run(self, new_jobs_checked: int, alerts_sent: int, now_vn_iso: str) -> None:
        self.data["runs_since_last_report"] = int(self.data.get("runs_since_last_report", 0)) + 1
        self.data["new_jobs_checked_since_last_report"] = (
            int(self.data.get("new_jobs_checked_since_last_report", 0)) + new_jobs_checked
        )
        self.data["alerts_sent_since_last_report"] = (
            int(self.data.get("alerts_sent_since_last_report", 0)) + alerts_sent
        )
        if alerts_sent > 0:
            self.data["last_alert_at"] = now_vn_iso
        self._dirty = True

    def should_send_morning_checkin(self, today_vn_str: str, hour_vn: int) -> bool:
        # Gửi 1 lần duy nhất mỗi ngày tại phiên quét đầu tiên từ 07:00 sáng giờ VN trở đi
        if hour_vn < 7:
            return False
        return str(self.data.get("last_morning_report_date", "")) != today_vn_str

    def mark_morning_checkin_sent(self, today_vn_str: str) -> None:
        self.data["last_morning_report_date"] = today_vn_str
        self.data["runs_since_last_report"] = 0
        self.data["new_jobs_checked_since_last_report"] = 0
        self.data["alerts_sent_since_last_report"] = 0
        self._dirty = True

    def save(self) -> None:
        if not self._dirty and self.file_path.exists():
            return
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.file_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.file_path)
        self._dirty = False
