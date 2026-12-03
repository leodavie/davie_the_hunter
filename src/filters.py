from __future__ import annotations

import logging
import os
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from google import genai
from google.genai import types

from src.models import AIJobEvaluation, JobItem

logger = logging.getLogger(__name__)

# Các tham số query dùng để gắn mã giới thiệu (referral)
REF_QUERY_KEYS = {
    "ref",
    "referral",
    "referralcode",
    "referral_code",
    "referrer",
    "via",
    "invited_by",
    "invite",
    "invite_code",
    "ambassador",
}

# Các tham số tracking rác cần dọn sạch (không tính là ref cảnh báo)
TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "gh_src", "returnpath")

# Lớp 1: Từ khóa lùa gà / giới hạn khu vực không hợp lệ cho người làm từ Việt Nam
BLOCKED_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("DM me", re.compile(r"\bdm\s+me\b", re.IGNORECASE)),
    ("inbox me", re.compile(r"\binbox\s+me\b", re.IGNORECASE)),
    ("WhatsApp", re.compile(r"\bwhatsapp\b", re.IGNORECASE)),
    ("comment interested", re.compile(r"\bcomment\s+[\"']?interested[\"']?\b", re.IGNORECASE)),
    ("US only", re.compile(r"\bu\.?s\.?a?\s+only\b", re.IGNORECASE)),
    ("US residents only", re.compile(r"\bu\.?s\.?a?\s+residents?\s+only\b", re.IGNORECASE)),
    ("W2 only", re.compile(r"\bw-?2\s+only\b", re.IGNORECASE)),
    ("UK only", re.compile(r"\bu\.?k\.?\s+only\b", re.IGNORECASE)),
]

INLINE_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+", re.IGNORECASE)

# Tối ưu riêng cho luồng ATS công ty: loại bỏ sớm vị trí văn phòng nội bộ
ATS_CORPORATE_ROLE_RE = re.compile(
    r"\b("
    r"account executive|director of sales|enterprise sales|business development|"
    r"corporate counsel|general counsel|legal counsel|controller|tax manager|payroll|"
    r"executive assistant|office manager|head of workplace|people experience|technical recruiter|"
    r"engagement manager|public sector|forward deployed|engineering manager|"
    r"air force|army|navy|space force|defense intelligence|clearance"
    r")\b",
    re.IGNORECASE,
)

# Chặn sớm các job đòi lý lịch an ninh/quân đội nước ngoài trên cả ATS lẫn Marketplace
SECURITY_CLEARANCE_OR_GOV_RE = re.compile(
    r"\b(nsa|sigint|signals intelligence|military operations|top secret|ts/sci|security clearance|medicare advantage)\b",
    re.IGNORECASE,
)

TITLE_FOREIGN_COUNTRY_TAG_RE = re.compile(
    r"(\(\s*(us|usa|uk|eu|canada|brazil|india)\s*\)|\b(us parents|south korea|brazil personal|united states|uk\b|eu\b))",
    re.IGNORECASE,
)

ATS_LOC_VN_OR_GLOBAL_RE = re.compile(
    r"\b(vietnam|vietnamese|vnm|hanoi|ho chi minh|global|worldwide|international|anywhere|apac|asia)\b",
    re.IGNORECASE,
)

ATS_TITLE_VN_SIGNAL_RE = re.compile(
    r"\b(vietnam|vietnamese|tiếng việt|multilingual)\b",
    re.IGNORECASE,
)

ATS_FOREIGN_SITE_ONLY_RE = re.compile(
    r"("
    r"\b(united states|u\.s\.|usa|canada|united kingdom|u\.k\.|european union|europe|"
    r"kuwait|saudi arabia|riyadh|qatar|doha|uae|dubai|abu dhabi|mexico|brazil|colombia|"
    r"india|bengaluru|bangalore|hyderabad|japan|tokyo|korea|seoul|australia|sydney|"
    r"san francisco|new york|washington,\s*dc|seattle|austin|chicago|boston|los angeles|"
    r"london|dublin|paris|berlin|amsterdam|toronto|onsite|on-site|hybrid)\b"
    r"|,\s*(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    r"NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|MX)\b"
    r")",
    re.IGNORECASE,
)

ATS_OTHER_LANGUAGE_TITLE_RE = re.compile(
    r"\b("
    r"assamese|bosnian|catalan|danish|icelandic|kyrgyz|lao|norwegian|swedish|finnish|"
    r"polish|dutch|czech|greek|hebrew|hungarian|romanian|slovak|slovenian|ukrainian|"
    r"bulgarian|croatian|lithuanian|latvian|estonian|georgian|armenian|kazakh|uzbek|"
    r"tagalog|thai|indonesian|malay|hindi|bengali|tamil|telugu|marathi|gujarati|urdu|"
    r"punjabi|maltese|luxembourgish|chinese|mandarin|cantonese|scottish|"
    r"arabic|swahili|hausa|yoruba|amharic|zulu|somali|pashto|farsi|persian|turkish|"
    r"french|german|spanish|italian|portuguese|russian|japanese|korean"
    r")\b",
    re.IGNORECASE,
)

GEMINI_SYSTEM_PROMPT = """Bạn là chuyên gia thẩm định cơ hội việc làm từ xa mảng AI Training / RLHF / Evaluation / Paid Assessment cho ứng viên ngồi làm remote từ Việt Nam.

Nhiệm vụ: Đọc kỹ tiêu đề, nền tảng, địa điểm và mô tả chi tiết, sau đó chấm điểm khắt khe từ 1–10:

1. TIÊU CHÍ CHẤM ĐIỂM (score: 1-10):
- Điểm cao (8-10) - ĐÁNG NỘP GẤP:
  + Kèo Paid Assessment / Paid Study / One-time / Per-task ngắn hạn trả tiền rõ ràng mà ứng viên từ Việt Nam tham gia được.
  + Kèo tuyển đích danh Tiếng Việt (Vietnamese) hoặc Multilingual có mức lương rõ ràng (>= $15/hr) — luôn chấm >= 8 điểm dù nền tảng gắn nhãn standard hay evergreen.
  + Dự án cụ thể mảng AI Rubric / RLHF Evaluation / Audio-Voice / STEM / Coding / Toán-Lý-Hóa, hoặc Generalist có yêu cầu cụ thể & mức trả cao rõ rệt (>= $50/hr).
- Điểm trung bình (5-6) - KHÔNG BÁO KHẨN:
  + Ngành nghề truyền thống hẹp ngoài AI/STEM/Ngôn ngữ (vd: Travel Agent, Procurement Clerk, HR, Kế toán...) dùng văn mẫu tuyển dụng chung chung.
- Điểm thấp (1-4) - LOẠI BỎ:
  + Tin đăng tuyển "Generalist" chung chung mang tính gom hồ sơ chờ ("talent pool", "waitlist", "future opportunities", hoặc tin tiêu đề chỉ ghi "Generalist" mức lương trung bình kèm văn mẫu chung chung kiểu "apply your expertise to help train next-generation AI systems... wide range of subject matter" mà không nêu dự án/nhiệm vụ cụ thể).
  + Công việc đòi hỏi giấy phép hành nghề hoặc lý lịch nội địa nước ngoài mà ứng viên ngồi tại Việt Nam không có (bác sĩ MD/DO Mỹ, mã hóa y tế ICD/AHIMA Mỹ, luật sư Bar Mỹ, quân sự/tình báo Ukraine/NATO...).
  + Bài thảo luận/hỏi đáp trên Reddit không có kèo mới, nhân sự văn phòng nội bộ, hoặc tin lùa gà.

2. TIÊU CHÍ ĐỊA LÝ VIỆT NAM (vn_eligible: bool):
- True: Cho phép ứng viên cư trú và làm remote từ Việt Nam (Global / Worldwide / VNM Allowed / Vietnam Eligible) VÀ không đòi hỏi giấy phép/quốc tịch nước ngoài.
- False: Khóa quốc gia ngoài Việt Nam, đòi hỏi chứng chỉ hành nghề/an ninh nội địa nước ngoài (như quân sự Ukraine, y tế Mỹ), hoặc ngôn ngữ bản địa nước khác.

3. ĐỊNH DẠNG ĐẦU RA:
- short_summary_vi: Viết ĐÚNG 2 dòng tiếng Việt súc tích nêu tên kèo, mức trả tiền, yêu cầu chính và lý do chấm điểm.
- pay_rate: Ghi rõ con số thù lao (vd: "$40/hr", "$85-$110/hr", "$120/task"), nếu không có ghi "Không nêu rõ".
"""


def sanitize_url(raw_url: str) -> tuple[str, bool]:
    """Loại bỏ tham số referral & tracking khỏi URL. Trả về (clean_url, has_ref)."""
    if not raw_url:
        return "", False

    try:
        parts = urlsplit(raw_url.strip())
    except ValueError:
        return raw_url.strip(), False

    if not parts.query:
        return raw_url.strip(), False

    kept_params: list[tuple[str, str]] = []
    has_ref = False

    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        key_lower = key.lower().strip()
        if key_lower in REF_QUERY_KEYS:
            has_ref = True
            continue
        if any(key_lower.startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES):
            continue
        kept_params.append((key, val))

    clean_query = urlencode(kept_params, doseq=True)
    clean_url = urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query, ""))
    return clean_url, has_ref


def scrub_inline_urls_in_text(text: str) -> tuple[str, bool]:
    """Làm sạch cả các link ref dán thẳng dạng plain-text trong nội dung bài viết."""
    if not text:
        return "", False

    found_ref = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal found_ref
        raw = match.group(0).rstrip(".,;:")
        clean, has_ref = sanitize_url(raw)
        if has_ref:
            found_ref = True
        return clean

    cleaned_text = INLINE_URL_RE.sub(_replace, text)
    return cleaned_text, found_ref


def apply_layer1_filter(job: JobItem) -> tuple[bool, str]:
    """
    Bộ lọc Lớp 1 (Code thuần, không tốn token AI):
    - Làm sạch URL & cập nhật cờ has_ref.
    - Chặn từ khóa lùa gà / giới hạn khu vực cấm.
    - Chặn sớm job bị Mercor/ATS khóa ngoài Việt Nam hoặc ngôn ngữ bản địa nước khác.
    Trả về: (passed: bool, reject_reason: str)
    """
    clean_main_url, main_ref = sanitize_url(job.url)
    job.url = clean_main_url
    cleaned_content, inline_ref = scrub_inline_urls_in_text(job.content)
    job.content = cleaned_content
    if main_ref or inline_ref:
        job.has_ref = True

    combined_haystack = f"{job.title}\n{job.location}\n{job.content}"

    # 1. Kiểm tra danh sách từ khóa cấm bắt buộc trên mọi nguồn
    for label, pattern in BLOCKED_PATTERNS:
        if pattern.search(combined_haystack):
            return False, f"Chứa từ khóa bị chặn: '{label}'"

    if SECURITY_CLEARANCE_OR_GOV_RE.search(job.title):
        return False, "Yêu cầu an ninh/quân sự/bảo hiểm nội địa nước ngoài"

    # 2. Bộ lọc riêng cho Mercor Explore & Micro1 Marketplace
    if job.source_type in ("mercor_explore", "micro1"):
        loc_lower = job.location.lower()
        if "ineligible for vietnam" in loc_lower or loc_lower.startswith("restricted"):
            return False, f"Khóa quốc gia ngoài Việt Nam ({job.location})"

        has_vn_title = bool(ATS_TITLE_VN_SIGNAL_RE.search(job.title))
        if TITLE_FOREIGN_COUNTRY_TAG_RE.search(job.title) and not has_vn_title:
            return False, f"Tiêu đề giới hạn quốc gia khác ({job.title})"

        if ATS_OTHER_LANGUAGE_TITLE_RE.search(job.title) and not has_vn_title:
            return False, "Tin tuyển ngôn ngữ bản địa quốc gia khác"

        return True, "OK"

    # 3. Bộ lọc tiết kiệm token riêng cho luồng Public ATS công ty
    if job.source_type in ("greenhouse", "lever", "ashby"):
        if ATS_CORPORATE_ROLE_RE.search(job.title):
            return False, "Vị trí vận hành/văn phòng nội bộ trên ATS"

        has_vn_or_global = bool(
            ATS_LOC_VN_OR_GLOBAL_RE.search(job.location)
            or ATS_TITLE_VN_SIGNAL_RE.search(job.title)
            or re.search(r"\b(vietnam|vietnamese)\b", job.content, re.IGNORECASE)
        )

        if ATS_FOREIGN_SITE_ONLY_RE.search(job.location) and not has_vn_or_global:
            return False, f"Địa điểm ATS giới hạn ngoài VN ({job.location})"

        if ATS_OTHER_LANGUAGE_TITLE_RE.search(job.title) and not ATS_TITLE_VN_SIGNAL_RE.search(job.title):
            return False, "Tin tuyển ngôn ngữ bản địa quốc gia khác"

    return True, "OK"


class GeminiJobEvaluator:
    """Bộ lọc Lớp 2 sử dụng google-genai với mặc định gemini-3.5-flash-lite & Structured Output."""

    FALLBACK_MODELS = (
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
    )

    def __init__(self, api_key: str | None = None, model_name: str | None = None) -> None:
        resolved_key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
        if not resolved_key or resolved_key == "your_gemini_api_key_here":
            raise ValueError("Chưa cấu hình GEMINI_API_KEY hợp lệ.")
        self.client = genai.Client(
            api_key=resolved_key,
            http_options=types.HttpOptions(timeout=25_000),
        )
        self.model_name = (model_name or os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
        self._unavailable_404: set[str] = set()

    def evaluate(self, job: JobItem) -> AIJobEvaluation | None:
        """Gửi thông tin job sang Gemini chấm điểm. Trả về None nếu lỗi API tạm thời."""
        ext_links_str = "\n".join(f"- {u}" for u in job.external_urls[:5]) if job.external_urls else "Không có"
        user_prompt = (
            f"NGUỒN: {job.platform} (loại: {job.source_type})\n"
            f"TIÊU ĐỀ: {job.title}\n"
            f"ĐỊA ĐIỂM GHI NHẬN: {job.location or 'Không ghi rõ'}\n"
            f"LINK GỐC: {job.url}\n"
            f"LINK NGOÀI ĐÍNH KÈM:\n{ext_links_str}\n"
            f"CÓ DẤU HIỆU LINK REFERRAL: {'Có' if job.has_ref else 'Không'}\n\n"
            f"NỘI DUNG CHI TIẾT:\n{job.content or '(Không có mô tả chi tiết)'}"
        )

        tried_this_call: set[str] = set()
        for attempt in range(1, 5):
            tried_this_call.add(self.model_name)
            try:
                response = self.client.models.generate_content(
                    model=self.model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=GEMINI_SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        response_schema=AIJobEvaluation,
                        temperature=0.1,
                    ),
                )
                if response.parsed and isinstance(response.parsed, AIJobEvaluation):
                    return response.parsed
                if response.text:
                    return AIJobEvaluation.model_validate_json(response.text)
                logger.warning("[Gemini] Phản hồi rỗng cho job '%s'", job.title)
                return None
            except Exception as exc:
                err_msg = str(exc)
                if any(code in err_msg for code in ("404", "NOT_FOUND", "503", "UNAVAILABLE", "timed out", "Timeout")):
                    if "404" in err_msg or "NOT_FOUND" in err_msg:
                        self._unavailable_404.add(self.model_name)
                    candidates = [
                        m
                        for m in self.FALLBACK_MODELS
                        if m not in self._unavailable_404 and m not in tried_this_call
                    ]
                    if candidates:
                        old_model = self.model_name
                        self.model_name = candidates[0]
                        logger.info(
                            "[Gemini] Model '%s' báo bận/không khả dụng -> chuyển sang '%s'.",
                            old_model,
                            self.model_name,
                        )
                        continue
                if "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg:
                    wait_sec = 6 * attempt
                    logger.warning(
                        "[Gemini] Chạm giới hạn tần suất (429), đợi %ds rồi thử lại...",
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                logger.error("[Gemini] Lỗi khi phân tích job '%s': %s", job.title, exc)
                return None
        return None
