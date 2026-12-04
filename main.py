from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
import httpx

from src.fetchers import enrich_micro1_job_detail, fetch_all_jobs, load_sources_config
from src.filters import CREATIVE_OR_GENERALIST_TITLE_RE, GeminiJobEvaluator, apply_layer1_filter
from src.models import JobItem
from src.notifier import TelegramNotifier, format_console_preview
from src.storage import RadarStateStore, SeenJobsStore

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCES_PATH = BASE_DIR / "sources.json"
DEFAULT_SEEN_PATH = BASE_DIR / "data" / "seen_jobs.json"
DEFAULT_STATE_PATH = BASE_DIR / "data" / "radar_state.json"
VN_TZ = timezone(timedelta(hours=7))

CREATIVE_SPECIALTY_RE = re.compile(
    r"\b(graphic|ux|ui|visual|video|film|cinema|cinematography|animation|animator|motion|vfx|3d|"
    r"audio|music|sound|voice|image|photo|photography|photographer|art|arts|artist|fine art|"
    r"illustrat\w*|painting|drawing|creative|aesthetic|curator|editorial|brand|styling|"
    r"photoshop|premiere|after effects|davinci|blender|figma|fruitloops)\b",
    re.IGNORECASE,
)


def setup_logging() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("google_genai").setLevel(logging.WARNING)


def prioritize_and_interleave(jobs: list[JobItem]) -> list[JobItem]:
    """
    Sắp xếp ưu tiên các job có tín hiệu Tiếng Việt / Thiết kế-Video-Audio-Mỹ thuật / Generalist lên đầu,
    sau đó đan xen (round-robin) giữa các nền tảng.
    """
    buckets: dict[str, list[JobItem]] = defaultdict(list)
    for job in jobs:
        buckets[job.platform].append(job)

    for platform_jobs in buckets.values():
        platform_jobs.sort(
            key=lambda j: (
                1 if re.search(r"\b(vietnam|vietnamese)\b", f"{j.title} {j.content[:300]}", re.I) else 0,
                1 if CREATIVE_SPECIALTY_RE.search(j.title) else 0,
                1 if CREATIVE_OR_GENERALIST_TITLE_RE.search(f"{j.title} {j.content[:200]}") else 0,
                j.published_at,
            ),
            reverse=True,
        )

    interleaved: list[JobItem] = []
    platform_lists = list(buckets.values())
    max_len = max((len(lst) for lst in platform_lists), default=0)
    for idx in range(max_len):
        for lst in platform_lists:
            if idx < len(lst):
                interleaved.append(lst[idx])
    return interleaved


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AI Job Radar - Quét kèo AI Training / Creative / Generalist cho người làm remote từ VN."
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Chế độ khởi tạo lần đầu: lưu toàn bộ job hiện có vào seen_jobs.json mà KHÔNG gọi AI và KHÔNG gửi Telegram.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chạy thử toàn bộ luồng quét & lọc, in kết quả ra terminal, KHÔNG gửi Telegram và KHÔNG ghi seen_jobs.json.",
    )
    parser.add_argument(
        "--only-sources",
        type=str,
        default="",
        help="Chỉ quét các nguồn khớp tên (phân cách bằng dấu phẩy, ví dụ: --only-sources mercor,micro1).",
    )
    parser.add_argument(
        "--max-ai-calls",
        type=int,
        default=int(os.getenv("MAX_AI_CALLS_PER_RUN", "25")),
        help="Giới hạn số lượt gọi Gemini tối đa mỗi phiên để bảo vệ quota miễn phí (mặc định: 25).",
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_PATH,
        help="Đường dẫn tới file sources.json.",
    )
    return parser.parse_args()


def _finalize_daily_state_and_morning_checkin(
    state_store: RadarStateStore,
    notifier: TelegramNotifier | None,
    total_fetched: int,
    new_jobs_checked: int,
    sent_count: int,
    logger: logging.Logger,
) -> None:
    """Cập nhật thống kê ngày và bắn tin điểm danh buổi sáng (1 lần/ngày từ 07:00 sáng giờ VN)."""
    now_vn = datetime.now(VN_TZ)
    today_key = now_vn.strftime("%Y-%m-%d")
    date_display = now_vn.strftime("%d/%m/%Y")

    state_store.record_run(
        new_jobs_checked=new_jobs_checked,
        alerts_sent=sent_count,
        now_vn_iso=now_vn.isoformat(),
    )

    if state_store.should_send_morning_checkin(today_key, now_vn.hour):
        try:
            active_notifier = notifier or TelegramNotifier()
            runs_count = int(state_store.data.get("runs_since_last_report", 1))
            checked_total = int(state_store.data.get("new_jobs_checked_since_last_report", 0))
            alerts_total = int(state_store.data.get("alerts_sent_since_last_report", 0))

            ok = active_notifier.send_morning_checkin(
                date_display=date_display,
                total_active_listings=total_fetched,
                runs_count=runs_count,
                new_jobs_checked=checked_total,
                alerts_sent=alerts_total,
            )
            if ok:
                state_store.mark_morning_checkin_sent(today_key)
                logger.info("[Điểm danh sáng] Đã gửi báo cáo điểm danh ngày %s về Telegram.", date_display)
        except Exception as exc:
            logger.warning("[Điểm danh sáng] Chưa gửi được tin điểm danh: %s", exc)

    state_store.save()


def main() -> int:
    load_dotenv(BASE_DIR / ".env")
    setup_logging()
    logger = logging.getLogger("ai-job-radar")
    args = parse_args()

    sources_path = args.sources
    if not sources_path.exists() and (BASE_DIR / "config" / "sources.json").exists():
        sources_path = BASE_DIR / "config" / "sources.json"

    only_sources = (
        {tok.strip().lower() for tok in args.only_sources.split(",") if tok.strip()}
        if args.only_sources
        else None
    )

    logger.info("Đang đọc cấu hình nguồn từ: %s", sources_path)
    if only_sources:
        logger.info("Chế độ lọc nguồn (--only-sources): %s", ", ".join(sorted(only_sources)))
    config = load_sources_config(sources_path)

    store = SeenJobsStore(DEFAULT_SEEN_PATH)
    state_store = RadarStateStore(DEFAULT_STATE_PATH)
    logger.info("Số job đã ghi nhận trước đó trong seen_jobs.json: %d", len(store))

    # Bước 1: Quét nguồn công khai
    fetched_jobs = fetch_all_jobs(config, only_sources=only_sources)
    logger.info("Tổng số tin thu thập được trong phiên này: %d", len(fetched_jobs))

    # Chế độ --seed: Đánh dấu toàn bộ job hiện có là đã xem rồi kết thúc ngay
    if args.seed:
        added = store.mark_many_seen([j.id for j in fetched_jobs])
        store.save()
        logger.info(
            "[SEED HOÀN TẤT] Đã thêm %d job mới vào %s (Tổng cộng: %d). Không gửi thông báo Telegram.",
            added,
            DEFAULT_SEEN_PATH,
            len(store),
        )
        return 0

    # Bước 2: Lọc ra các job hoàn toàn mới (chưa từng xuất hiện trong seen_jobs.json)
    unseen_jobs = [j for j in fetched_jobs if not store.is_seen(j.id)]
    logger.info("Số job mới chưa từng quét: %d", len(unseen_jobs))

    if not unseen_jobs:
        if not args.dry_run and only_sources is None:
            _finalize_daily_state_and_morning_checkin(
                state_store=state_store,
                notifier=None,
                total_fetched=len(fetched_jobs),
                new_jobs_checked=0,
                sent_count=0,
                logger=logger,
            )
        logger.info("Không có job mới nào. Kết thúc phiên quét.")
        return 0

    # Bước 3: Lọc Lớp 1 (Code thuần - chặn từ khóa rác/lập trình/khu vực cấm & strip sạch link ref)
    layer1_passed: list[JobItem] = []
    layer1_rejected = 0
    for job in unseen_jobs:
        passed, reason = apply_layer1_filter(job)
        if passed:
            layer1_passed.append(job)
        else:
            layer1_rejected += 1
            logger.debug("[Lớp 1 - Loại] %s (%s): %s", job.title, job.platform, reason)
            if not args.dry_run:
                store.mark_seen(job.id)

    logger.info(
        "Kết quả Lớp 1: %d đạt / %d bị loại sớm (tiết kiệm token AI).",
        len(layer1_passed),
        layer1_rejected,
    )

    if not layer1_passed:
        if not args.dry_run:
            store.save()
            if only_sources is None:
                _finalize_daily_state_and_morning_checkin(
                    state_store=state_store,
                    notifier=None,
                    total_fetched=len(fetched_jobs),
                    new_jobs_checked=len(unseen_jobs),
                    sent_count=0,
                    logger=logger,
                )
        logger.info("Không còn ứng viên nào sau Lớp 1. Kết thúc.")
        return 0

    ordered_candidates = prioritize_and_interleave(layer1_passed)

    # Bước 4: Khởi tạo Gemini (Lớp 2) & Telegram Notifier
    evaluator: GeminiJobEvaluator | None = None
    try:
        evaluator = GeminiJobEvaluator()
    except ValueError as exc:
        if args.dry_run:
            logger.warning(
                "[DRY-RUN] %s -> Sẽ in danh sách %d ứng viên vượt qua Lớp 1 ra màn hình.",
                exc,
                len(ordered_candidates),
            )
            for idx, job in enumerate(ordered_candidates[:10], start=1):
                ref_note = " [CÓ REF -> ĐÃ STRIP]" if job.has_ref else ""
                print(
                    f"  {idx:02d}. [{job.platform}] {job.title} | Loc: {job.location}{ref_note}\n"
                    f"      URL sạch: {job.url}"
                )
            return 0
        logger.error("Lỗi cấu hình AI: %s", exc)
        return 1

    notifier: TelegramNotifier | None = None
    if not args.dry_run:
        try:
            notifier = TelegramNotifier()
        except ValueError as exc:
            logger.error("Lỗi cấu hình Telegram: %s", exc)
            return 1

    # Bước 5: Chấm điểm Lớp 2 bằng Gemini & Gửi thông báo nếu score >= 7 và vn_eligible
    if len(ordered_candidates) > args.max_ai_calls:
        logger.info(
            "Giới hạn %d lượt gọi Gemini trong phiên này (còn %d job sẽ xử lý ở phiên kế tiếp).",
            args.max_ai_calls,
            len(ordered_candidates) - args.max_ai_calls,
        )

    sent_count = 0
    matched_count = 0
    ai_calls_made = 0

    with httpx.Client(timeout=15.0, follow_redirects=True) as detail_client:
        for job in ordered_candidates:
            if ai_calls_made >= args.max_ai_calls:
                break

            if job.source_type == "micro1":
                vn_allowed, detail_note = enrich_micro1_job_detail(detail_client, job)
                if not vn_allowed:
                    logger.info("[Micro1 Detail - Loại] %s -> %s", job.title, detail_note)
                    if not args.dry_run:
                        store.mark_seen(job.id)
                    continue

            if ai_calls_made > 0:
                time.sleep(0.8)

            eval_result = evaluator.evaluate(job)
            ai_calls_made += 1
            if eval_result is None:
                continue

            is_qualified = eval_result.score >= 7 and eval_result.vn_eligible
            if is_qualified:
                matched_count += 1

            if args.dry_run:
                print(format_console_preview(job, eval_result))
                continue

            if is_qualified and notifier is not None:
                ok = notifier.send_job_alert(job, eval_result)
                if ok:
                    sent_count += 1
                    logger.info(
                        "[Telegram] Đã báo kèo (%d/10): %s - %s",
                        eval_result.score,
                        job.platform,
                        job.title,
                    )
                    store.mark_seen(job.id)
                else:
                    logger.warning("[Telegram] Chưa đánh dấu seen cho '%s' để thử gửi lại sau.", job.id)
            else:
                store.mark_seen(job.id)

    if not args.dry_run:
        store.save()
        if only_sources is None:
            _finalize_daily_state_and_morning_checkin(
                state_store=state_store,
                notifier=notifier,
                total_fetched=len(fetched_jobs),
                new_jobs_checked=len(unseen_jobs),
                sent_count=sent_count,
                logger=logger,
            )
        logger.info(
            "Hoàn tất phiên quét: Đã chấm %d job | Đạt chuẩn: %d | Đã gửi Telegram: %d",
            ai_calls_made,
            matched_count,
            sent_count,
        )
    else:
        logger.info(
            "[DRY-RUN HOÀN TẤT] Đã chấm %d job | Đạt chuẩn (score >= 7 & vn_eligible): %d",
            ai_calls_made,
            matched_count,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
