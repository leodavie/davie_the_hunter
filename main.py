from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from src.fetchers import fetch_all_jobs, load_sources_config
from src.filters import GeminiJobEvaluator, apply_layer1_filter
from src.notifier import TelegramNotifier, format_console_preview
from src.storage import SeenJobsStore

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCES_PATH = BASE_DIR / "sources.json"
DEFAULT_SEEN_PATH = BASE_DIR / "data" / "seen_jobs.json"


def setup_logging() -> None:
    # Đảm bảo console Windows in tiếng Việt / emoji UTF-8 không bị lỗi UnicodeEncodeError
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
    )
    # Giảm log ồn của httpx
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("google_genai").setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AI Job Radar - Quét kèo AI Training / Generalist / Paid Assessment cho người làm remote từ VN."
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


def main() -> int:
    load_dotenv(BASE_DIR / ".env")
    setup_logging()
    logger = logging.getLogger("ai-job-radar")
    args = parse_args()

    sources_path = args.sources
    if not sources_path.exists() and (BASE_DIR / "config" / "sources.json").exists():
        sources_path = BASE_DIR / "config" / "sources.json"

    logger.info("Đang đọc cấu hình nguồn từ: %s", sources_path)
    config = load_sources_config(sources_path)

    store = SeenJobsStore(DEFAULT_SEEN_PATH)
    logger.info("Số job đã ghi nhận trước đó trong seen_jobs.json: %d", len(store))

    # Bước 1: Quét tất cả nguồn công khai
    fetched_jobs = fetch_all_jobs(config)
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
        logger.info("Không có job mới nào. Kết thúc phiên quét.")
        return 0

    # Bước 3: Lọc Lớp 1 (Code thuần - chặn từ khóa rác/khu vực cấm & strip sạch link ref)
    layer1_passed = []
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
        logger.info("Không còn ứng viên nào sau Lớp 1. Kết thúc.")
        return 0

    # Bước 4: Khởi tạo Gemini (Lớp 2) & Telegram Notifier
    evaluator: GeminiJobEvaluator | None = None
    try:
        evaluator = GeminiJobEvaluator()
    except ValueError as exc:
        if args.dry_run:
            logger.warning(
                "[DRY-RUN] %s -> Sẽ in danh sách %d ứng viên vượt qua Lớp 1 ra màn hình.",
                exc,
                len(layer1_passed),
            )
            for idx, job in enumerate(layer1_passed[:10], start=1):
                ref_note = " [CÓ REF -> ĐÃ STRIP]" if job.has_ref else ""
                print(
                    f"  {idx:02d}. [{job.platform}] {job.title} | Loc: {job.location}{ref_note}\n"
                    f"      URL sạch: {job.url}"
                )
            if len(layer1_passed) > 10:
                print(f"  ... và {len(layer1_passed) - 10} job khác vượt qua Lớp 1.")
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

    # Bước 5: Chấm điểm Lớp 2 bằng Gemini 2.5 Flash & Gửi thông báo nếu score >= 7 và vn_eligible
    candidates = layer1_passed[: args.max_ai_calls]
    if len(layer1_passed) > args.max_ai_calls:
        logger.info(
            "Giới hạn %d lượt gọi Gemini trong phiên này (còn %d job sẽ xử lý ở phiên kế tiếp). "
            "Mẹo: Hãy chạy 'python main.py --seed' ở lần đầu tiên!",
            args.max_ai_calls,
            len(layer1_passed) - args.max_ai_calls,
        )

    sent_count = 0
    matched_count = 0

    for idx, job in enumerate(candidates, start=1):
        if idx > 1:
            time.sleep(1.0)  # Nhịp nghỉ nhẹ tránh burst RPM trên Gemini Free Tier

        eval_result = evaluator.evaluate(job)
        if eval_result is None:
            # Lỗi mạng/quota tạm thời -> KHÔNG đánh dấu seen để lần chạy sau quét lại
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
                # Nếu gửi Telegram lỗi mạng tạm thời, giữ lại chưa mark seen để thử lại phiên sau
                logger.warning("[Telegram] Chưa đánh dấu seen cho '%s' để thử gửi lại sau.", job.id)
        else:
            # Job không đủ điểm hoặc không hợp lệ cho VN -> đánh dấu seen để không chấm lại
            store.mark_seen(job.id)

    if not args.dry_run:
        store.save()
        logger.info(
            "Hoàn tất phiên quét: Đã chấm %d job | Đạt chuẩn: %d | Đã gửi Telegram: %d",
            len(candidates),
            matched_count,
            sent_count,
        )
    else:
        logger.info(
            "[DRY-RUN HOÀN TẤT] Đã chấm %d job | Đạt chuẩn (score >= 7 & vn_eligible): %d",
            len(candidates),
            matched_count,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
