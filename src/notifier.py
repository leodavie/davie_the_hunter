from __future__ import annotations

import logging
import os
import re

import httpx

from src.models import AIJobEvaluation, JobItem

logger = logging.getLogger(__name__)

# Tập ký tự đặc biệt bắt buộc escape theo chuẩn Telegram MarkdownV2
MD_V2_SPECIAL_RE = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


def escape_md_v2(text: str) -> str:
    """Escape ký tự đặc biệt để Telegram MarkdownV2 không bao giờ báo lỗi 400."""
    if not text:
        return ""
    return MD_V2_SPECIAL_RE.sub(r"\\\1", text)


def escape_md_v2_url(url: str) -> str:
    """Escape dấu đóng ngoặc và backslash bên trong phần URL của [text](url)."""
    return url.replace("\\", "\\\\").replace(")", "\\)")


def format_telegram_markdown(job: JobItem, eval_result: AIJobEvaluation) -> str:
    """Định dạng tin nhắn Telegram MarkdownV2 gọn gàng, rõ ràng."""
    category_badge = {
        "paid_assessment": "💰 PAID ASSESSMENT",
        "new_project": "🚀 DỰ ÁN MỚI",
        "discussion": "💬 THẢO LUẬN",
        "spam": "⚠️ SPAM",
    }.get(eval_result.category, "📌 KÈO MỚI")

    # Chuẩn hóa tóm tắt tối đa 2 dòng gọn gàng
    summary_lines = [line.strip() for line in eval_result.short_summary_vi.splitlines() if line.strip()]
    summary_clean = "\n".join(summary_lines[:2]) if summary_lines else eval_result.reason.strip()

    lines = [
        f"🎯 *{escape_md_v2(category_badge)}* \\| *Điểm: {eval_result.score}/10*",
        f"🏢 *Nền tảng:* {escape_md_v2(job.platform)}",
        f"📌 *Tiêu đề:* {escape_md_v2(job.title)}",
        f"💵 *Thù lao:* {escape_md_v2(eval_result.pay_rate or 'Không nêu rõ')}",
        "",
        f"📝 *Tóm tắt nhanh:*\n{escape_md_v2(summary_clean)}",
    ]

    if job.has_ref:
        lines.append(
            "\n⚠️ *Cảnh báo:* _Bài gốc có chứa tham số giới thiệu \\(referral\\) — hệ thống đã tự động lọc bỏ để lấy link sạch\\._"
        )

    # Ưu tiên hiển thị cả link ngoài sạch (nếu bài Reddit đính kèm link apply) và link bài gốc
    if job.external_urls:
        primary_ext = job.external_urls[0]
        lines.append(
            f"\n🔗 [Ứng tuyển \\(Link sạch\\)]({escape_md_v2_url(primary_ext)})  \\|  [Xem bài gốc]({escape_md_v2_url(job.url)})"
        )
    else:
        lines.append(f"\n🔗 [Mở link gốc sạch]({escape_md_v2_url(job.url)})")

    return "\n".join(lines)


def format_console_preview(job: JobItem, eval_result: AIJobEvaluation) -> str:
    """Định dạng bản xem trước dễ đọc trên Terminal cho chế độ --dry-run."""
    ref_warn = "CÓ (đã strip sạch ref)" if job.has_ref else "Không"
    notify_flag = (
        "✅ ĐỦ ĐIỀU KIỆN BÁO TELEGRAM"
        if (eval_result.score >= 7 and eval_result.vn_eligible)
        else "❌ BỎ QUA (Dưới ngưỡng)"
    )
    return (
        f"------------------------------------------------------------\n"
        f"{notify_flag}\n"
        f"  Điểm AI     : {eval_result.score}/10 ({eval_result.category})\n"
        f"  VN Eligible : {eval_result.vn_eligible}\n"
        f"  Nền tảng    : {job.platform}\n"
        f"  Tiêu đề     : {job.title}\n"
        f"  Thù lao     : {eval_result.pay_rate}\n"
        f"  Có link ref : {ref_warn}\n"
        f"  Tóm tắt VI  : {eval_result.short_summary_vi}\n"
        f"  Link sạch   : {job.url}\n"
        + (f"  Link ngoài  : {job.external_urls[0]}\n" if job.external_urls else "")
    )


class TelegramNotifier:
    """Gửi thông báo về Telegram qua Bot HTTP API."""

    def __init__(self, bot_token: str | None = None, chat_id: str | None = None) -> None:
        self.bot_token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.chat_id = (chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not self.bot_token or not self.chat_id:
            raise ValueError("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID trong biến môi trường.")

    def send_job_alert(self, job: JobItem, eval_result: AIJobEvaluation) -> bool:
        api_url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        text = format_telegram_markdown(job, eval_result)
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, 4):
            try:
                with httpx.Client(timeout=20.0) as client:
                    resp = client.post(api_url, json=payload)
                    if resp.status_code == 429:
                        retry_after = int(resp.json().get("parameters", {}).get("retry_after", 4))
                        import time
                        time.sleep(retry_after)
                        continue
                    if resp.status_code != 200:
                        logger.error(
                            "[Telegram] Gửi thất bại (HTTP %d): %s", resp.status_code, resp.text
                        )
                        return False
                    return True
            except (httpx.HTTPError, OSError) as exc:
                if attempt < 3:
                    import time
                    time.sleep(2.0 * attempt)
                    continue
                logger.error("[Telegram] Lỗi mạng khi gửi thông báo (sau 3 lần thử): %s", exc)
                return False
        return False

    def send_morning_checkin(
        self,
        date_display: str,
        total_active_listings: int,
        runs_count: int,
        new_jobs_checked: int,
        alerts_sent: int,
    ) -> bool:
        """Gửi tin nhắn điểm danh mỗi sáng để báo cáo trạng thái hoạt động sau 1 ngày."""
        if alerts_sent == 0:
            status_summary = (
                f"Trong 1 ngày qua đã quét {runs_count} phiên ({new_jobs_checked} tin mới mở), "
                f"nhưng CHƯA CÓ kèo Thiết kế / Video / Audio / Mỹ thuật / Generalist nào đủ chuẩn nên bot chưa báo tin."
            )
        else:
            status_summary = (
                f"Trong 1 ngày qua đã quét {runs_count} phiên ({new_jobs_checked} tin mới mở) "
                f"và đã gửi {alerts_sent} kèo phù hợp về cho bạn."
            )

        lines = [
            f"☀️ *ĐIỂM DANH BUỔI SÁNG \\({escape_md_v2(date_display)}\\)*",
            "✅ *Trạng thái:* Bot vẫn đang trực khỏe mạnh",
            f"📡 *Tổng nguồn đang canh:* {escape_md_v2(str(total_active_listings))} tin \\(Mercor, Micro1 & 6 cổng ATS\\)",
            f"📊 *Báo cáo 24h qua:* {escape_md_v2(status_summary)}",
            "⏱ _Hệ thống tiếp tục tự động quét ngầm mỗi 30 phút\\._",
        ]
        api_url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": "\n".join(lines),
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, 4):
            try:
                with httpx.Client(timeout=20.0) as client:
                    resp = client.post(api_url, json=payload)
                    if resp.status_code == 200:
                        return True
                    logger.error("[Telegram Checkin] HTTP %d: %s", resp.status_code, resp.text)
                    return False
            except (httpx.HTTPError, OSError) as exc:
                if attempt < 3:
                    import time
                    time.sleep(2.0 * attempt)
                    continue
                logger.error("[Telegram Checkin] Lỗi mạng: %s", exc)
                return False
        return False
