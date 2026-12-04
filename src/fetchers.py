from __future__ import annotations

import html
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx

from src.filters import sanitize_url
from src.models import JobItem

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 3500
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}

HTML_TAG_RE = re.compile(r"<[^>]+>")
HREF_RE = re.compile(r'href=["\'](https?://[^"\'\s>]+)["\']', re.IGNORECASE)
WHITESPACE_RE = re.compile(r"[ \t]+")
MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
NEXT_RSC_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)')

BROWSER_LIKE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def slugify_title(title: str) -> str:
    slug = SLUG_NON_ALNUM_RE.sub("-", title.lower()).strip("-")
    return slug[:80] or "job"


def html_to_text(raw_html: str, max_chars: int = MAX_CONTENT_CHARS) -> str:
    """Chuyển HTML sang plain text gọn gàng để tiết kiệm token cho Gemini."""
    if not raw_html:
        return ""
    unescaped = html.unescape(html.unescape(raw_html))
    unescaped = re.sub(r"<br\s*/?>", "\n", unescaped, flags=re.IGNORECASE)
    unescaped = re.sub(r"</(p|div|li|tr|h[1-6])>", "\n", unescaped, flags=re.IGNORECASE)
    text = HTML_TAG_RE.sub(" ", unescaped)
    text = html.unescape(text)
    lines = [WHITESPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + "..."
    return cleaned


def extract_external_urls(raw_html: str) -> tuple[list[str], bool]:
    """Trích xuất các link ngoài từ nội dung bài Reddit và strip tham số ref."""
    if not raw_html:
        return [], False
    unescaped = html.unescape(raw_html)
    found_urls: list[str] = []
    any_ref = False
    seen: set[str] = set()

    for match in HREF_RE.finditer(unescaped):
        candidate = match.group(1).strip()
        lower = candidate.lower()
        if any(
            domain in lower
            for domain in ("reddit.com/", "redd.it/", "redditmedia.com/", "imgur.com/")
        ):
            continue
        clean_link, has_ref = sanitize_url(candidate)
        if has_ref:
            any_ref = True
        if clean_link not in seen:
            seen.add(clean_link)
            found_urls.append(clean_link)

    return found_urls, any_ref


def load_sources_config(config_path: Path) -> dict[str, Any]:
    """Đọc cấu hình nguồn từ sources.json."""
    if not config_path.exists():
        raise FileNotFoundError(f"Không tìm thấy file cấu hình nguồn: {config_path}")
    return json.loads(config_path.read_text(encoding="utf-8"))


def fetch_reddit_rss_feed(client: httpx.Client, name: str, url: str) -> list[JobItem]:
    """Đọc 1 nguồn Reddit RSS công khai (hỗ trợ cả Atom 1.0 và RSS 2.0)."""
    headers = {
        "User-Agent": "python:ai-job-radar:v1.0.0 (public rss job scanner)",
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9",
    }
    try:
        resp = client.get(url, headers=headers)
        if resp.status_code in (403, 429):
            logger.warning(
                "[Reddit RSS] '%s' bị giới hạn hoặc chặn từ IP hiện tại (HTTP %d) -> bỏ qua tạm thời.",
                name,
                resp.status_code,
            )
            return []
        if resp.status_code >= 400:
            logger.warning(
                "[Reddit RSS] '%s' trả về mã lỗi HTTP %d -> bỏ qua nguồn này.",
                name,
                resp.status_code,
            )
            return []
    except httpx.HTTPError as exc:
        logger.warning("[Reddit RSS] Lỗi mạng khi quét '%s': %s", name, exc)
        return []

    body = resp.text.lstrip()
    content_type = resp.headers.get("content-type", "").lower()
    if "text/html" in content_type or body[:20].lower().startswith(("<!doctype html", "<html")):
        logger.warning(
            "[Reddit RSS] '%s' trả về trang chắn HTML thay vì XML (IP có thể bị Reddit chặn) -> bỏ qua.",
            name,
        )
        return []

    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        logger.warning("[Reddit RSS] XML không hợp lệ từ '%s': %s", name, exc)
        return []

    items: list[JobItem] = []

    entries = root.findall("atom:entry", ATOM_NS)
    if entries:
        for entry in entries:
            raw_id = (entry.findtext("atom:id", "", ATOM_NS) or "").strip()
            title = html.unescape((entry.findtext("atom:title", "", ATOM_NS) or "").strip())
            link_el = entry.find("atom:link", ATOM_NS)
            raw_link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            raw_content = (
                entry.findtext("atom:content", "", ATOM_NS)
                or entry.findtext("atom:summary", "", ATOM_NS)
                or ""
            )
            published = (
                entry.findtext("atom:updated", "", ATOM_NS)
                or entry.findtext("atom:published", "", ATOM_NS)
                or ""
            ).strip()

            if not title or not raw_link:
                continue

            clean_url, url_has_ref = sanitize_url(raw_link)
            ext_urls, ext_has_ref = extract_external_urls(raw_content)
            job_id = f"reddit:{raw_id or clean_url}"

            items.append(
                JobItem(
                    id=job_id,
                    source_type="reddit",
                    platform=name,
                    title=title,
                    url=clean_url,
                    raw_url=raw_link,
                    external_urls=ext_urls,
                    content=html_to_text(raw_content),
                    location="Remote / Online",
                    published_at=published,
                    has_ref=(url_has_ref or ext_has_ref),
                )
            )
        return items

    for item_el in root.findall(".//item"):
        raw_id = (item_el.findtext("guid") or "").strip()
        title = html.unescape((item_el.findtext("title") or "").strip())
        raw_link = (item_el.findtext("link") or "").strip()
        raw_desc = item_el.findtext("description") or ""
        published = (item_el.findtext("pubDate") or "").strip()

        if not title or not raw_link:
            continue

        clean_url, url_has_ref = sanitize_url(raw_link)
        ext_urls, ext_has_ref = extract_external_urls(raw_desc)
        job_id = f"reddit:{raw_id or clean_url}"

        items.append(
            JobItem(
                id=job_id,
                source_type="reddit",
                platform=name,
                title=title,
                url=clean_url,
                raw_url=raw_link,
                external_urls=ext_urls,
                content=html_to_text(raw_desc),
                location="Remote / Online",
                published_at=published,
                has_ref=has_ref if (has_ref := (url_has_ref or ext_has_ref)) else False,
            )
        )
    return items


def _format_mercor_rate(item: dict[str, Any]) -> str:
    r_min = item.get("rateMin")
    r_max = item.get("rateMax")
    hourly = item.get("hourlyPayRate")
    freq = str(item.get("payRateFrequency") or "hourly").strip()
    freq_label = {
        "hourly": "/hr",
        "per-task": "/task (Paid Task)",
        "one-time": " one-time (Paid Study/Assessment)",
    }.get(freq, f" ({freq})")

    if r_min is not None and r_max is not None:
        if float(r_min) == float(r_max):
            return f"${r_min:g}{freq_label}"
        return f"${r_min:g}-${r_max:g}{freq_label}"
    if hourly is not None:
        return f"${hourly:g}/hr"
    return "Không nêu rõ"


def _resolve_mercor_vn_location(item: dict[str, Any]) -> str:
    inel_res = item.get("ineligibleResidenceLocation") or []
    inel_loc = item.get("ineligibleLocation") or []
    el_res = item.get("eligibleResidenceLocation") or []
    el_loc = item.get("eligibleLocation") or []

    if "VNM" in inel_res or "VNM" in inel_loc:
        return "Ineligible for Vietnam (VNM blocked)"
    if el_res and "VNM" not in el_res:
        sample = ", ".join(str(c) for c in el_res[:4])
        return f"Restricted Residence ({sample})"
    if el_loc and "VNM" not in el_loc:
        sample = ", ".join(str(c) for c in el_loc[:4])
        return f"Restricted Location ({sample})"
    if "VNM" in el_res or "VNM" in el_loc:
        return "Vietnam Eligible (Remote)"
    base_loc = str(item.get("location") or "Remote").strip()
    return f"{base_loc} (Global / VNM Allowed)"


def fetch_mercor_explore(client: httpx.Client, display_name: str = "Mercor Explore") -> list[JobItem]:
    """
    Quét trang việc làm công khai https://work.mercor.com/explore qua API JSON công khai
    https://aws.api.mercor.com/work/listings-explore-page (không đăng nhập).
    """
    api_url = "https://aws.api.mercor.com/work/listings-explore-page"
    headers = {
        "User-Agent": BROWSER_LIKE_UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://work.mercor.com",
        "Referer": "https://work.mercor.com/",
    }
    try:
        resp = client.get(api_url, headers=headers)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("[Mercor Explore] Không thể quét API công khai: %s", exc)
        return []

    listings = payload.get("listings", []) if isinstance(payload, dict) else []
    results: list[JobItem] = []

    for item in listings:
        if str(item.get("status") or "active").lower() != "active":
            continue
        listing_id = str(item.get("listingId") or "").strip()
        title = str(item.get("title") or "").strip()
        if not listing_id or not title:
            continue

        slug = slugify_title(title)
        clean_url = f"https://work.mercor.com/jobs/{listing_id}/{slug}"
        rate_str = _format_mercor_rate(item)
        listing_type = str(item.get("listingType") or "standard").strip()
        commitment = str(item.get("commitment") or "").strip()
        freq = str(item.get("payRateFrequency") or "hourly").strip()
        domain = str(item.get("listingDomain") or "").strip()
        hours = item.get("hoursPerWeek")
        location = _resolve_mercor_vn_location(item)

        type_note = (
            "evergreen (tin thường trực / gom hồ sơ talent pool)"
            if listing_type == "evergreen"
            else "standard (dự án đang mở tuyển)"
        )
        meta_header = (
            f"Mức trả thù lao: {rate_str}\n"
            f"Phân loại Mercor: {type_note}\n"
            f"Hình thức: {commitment} | Tần suất trả: {freq}"
            + (f" | Số giờ/tuần: {hours}" if hours else "")
            + (f"\nLĩnh vực: {domain}" if domain else "")
        )
        desc_text = html_to_text(str(item.get("description") or ""), max_chars=3000)
        full_content = f"{meta_header}\n\n{desc_text}".strip()

        results.append(
            JobItem(
                id=f"mercor_explore:{listing_id}",
                source_type="mercor_explore",
                platform=display_name,
                title=title,
                url=clean_url,
                raw_url=clean_url,
                content=full_content,
                location=location,
                published_at=str(item.get("postedAt") or item.get("createdAt") or ""),
                has_ref=False,
            )
        )

    # Sắp xếp bài đăng mới nhất lên đầu để ưu tiên chấm kèo mới mở
    results.sort(key=lambda j: j.published_at, reverse=True)
    return results


def _format_micro1_rate(item: dict[str, Any]) -> str:
    rate_obj = item.get("ideal_hourly_rate")
    if isinstance(rate_obj, dict):
        r_min = rate_obj.get("min")
        r_max = rate_obj.get("max")
        if r_min is not None and r_max is not None:
            if float(r_min) == float(r_max):
                return f"${r_min:g}/hr"
            return f"${r_min:g}-${r_max:g}/hr"
        if r_max is not None:
            return f"Up to ${r_max:g}/hr"
        if r_min is not None:
            return f"From ${r_min:g}/hr"
    return "Không nêu rõ"


def fetch_micro1_portal(
    client: httpx.Client,
    display_name: str = "Micro1 Jobs",
    max_pages: int = 4,
) -> list[JobItem]:
    """
    Quét trang việc làm công khai https://www.micro1.ai/jobs (redirect tới /experts/opportunities)
    thông qua API JSON công khai POST https://prod-api.micro1.ai/api/v1/job/portal (không đăng nhập).
    """
    headers = {
        "User-Agent": BROWSER_LIKE_UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://www.micro1.ai",
        "Referer": "https://www.micro1.ai/",
    }
    body = {"action": "get_all_jobs", "filters": {"type": ["EXPERT"]}}
    results: list[JobItem] = []
    seen_ids: set[str] = set()
    limit = 100

    for page in range(1, max_pages + 1):
        if page > 1:
            time.sleep(0.4)
        api_url = f"https://prod-api.micro1.ai/api/v1/job/portal?page={page}&limit={limit}&keyword="
        try:
            resp = client.post(api_url, json=body, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[Micro1] Lỗi khi quét trang %d: %s", page, exc)
            if page == 1 and "403" in str(exc) and os.getenv("GITHUB_ACTIONS") == "true":
                logger.info("[Micro1] Chuyển sang phương án dự phòng Playwright headless trên đám mây...")
                return _fetch_micro1_playwright_fallback(display_name=display_name)
            break

        rows = payload.get("data", []) if isinstance(payload, dict) else []
        total = int(payload.get("total") or 0) if isinstance(payload, dict) else 0
        if not isinstance(rows, list) or not rows:
            break

        for item in rows:
            job_uuid = str(item.get("job_id") or "").strip()
            title = str(item.get("job_name") or "").strip()
            if not job_uuid or not title or job_uuid in seen_ids:
                continue
            seen_ids.add(job_uuid)

            raw_url = str(
                item.get("apply_url") or f"https://jobs.micro1.ai/post/{job_uuid}"
            ).strip()
            clean_url, has_ref = sanitize_url(raw_url)
            rate_str = _format_micro1_rate(item)
            role_type = str(item.get("role_type") or "").strip()
            domain_slug = str(item.get("domain_slug") or "").strip()
            job_type = str(item.get("job_type") or "").strip()
            loc_type = str(item.get("location_type") or "Remote").strip()
            skills = [str(s).strip() for s in (item.get("skills") or []) if str(s).strip()]
            tags = [str(t).strip() for t in (item.get("job_tags") or []) if str(t).strip()]

            meta_lines = [
                f"Mức trả thù lao: {rate_str}",
                f"Role type: {role_type or 'N/A'} | Domain: {domain_slug or 'N/A'} | Job type: {job_type or 'N/A'}",
            ]
            if skills:
                meta_lines.append(f"Kỹ năng yêu cầu: {', '.join(skills[:15])}")
            if tags:
                meta_lines.append(f"Tags: {', '.join(tags[:10])}")

            results.append(
                JobItem(
                    id=f"micro1:{job_uuid}",
                    source_type="micro1",
                    platform=display_name,
                    title=title,
                    url=clean_url,
                    raw_url=raw_url,
                    content="\n".join(meta_lines),
                    location=loc_type or "Remote",
                    published_at=str(item.get("date_posted") or ""),
                    has_ref=has_ref,
                )
            )

        if len(rows) < limit or (total and page * limit >= total):
            break

    return results


def _fetch_micro1_playwright_fallback(display_name: str = "Micro1 Jobs") -> list[JobItem]:
    """
    Phương án dự phòng chỉ chạy trên GitHub Actions khi API JSON trả 403 cho IP đám mây:
    Mở trang công khai https://www.micro1.ai/experts/opportunities bằng Playwright headless
    để đọc các thẻ a.jobs_item hiển thị sẵn (tuyệt đối không giải/vượt CAPTCHA nếu bị chặn).
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("[Micro1 Playwright] Chưa cài đặt playwright -> bỏ qua.")
        return []

    results: list[JobItem] = []
    seen_ids: set[str] = set()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=BROWSER_LIKE_UA)
            page = context.new_page()
            page.goto(
                "https://www.micro1.ai/experts/opportunities",
                wait_until="domcontentloaded",
                timeout=25_000,
            )

            title_lower = page.title().lower()
            if "just a moment" in title_lower or "attention required" in title_lower:
                logger.warning(
                    "[Micro1 Playwright] Trang bật cổng chặn tự động trên IP đám mây -> dừng và bỏ qua an toàn."
                )
                browser.close()
                return []

            try:
                page.wait_for_selector("a.jobs_item, a[href*='jobs.micro1.ai/post/']", timeout=12_000)
                for _ in range(2):
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(1200)
            except Exception:
                logger.warning("[Micro1 Playwright] Không thấy danh sách thẻ job công khai -> bỏ qua.")
                browser.close()
                return []

            cards = page.locator("a.jobs_item, a[href*='jobs.micro1.ai/post/']").all()
            for card in cards:
                href = (card.get_attribute("href") or "").strip()
                if "jobs.micro1.ai/post/" not in href:
                    continue
                clean_url, has_ref = sanitize_url(href)
                job_uuid = clean_url.rstrip("/").split("/")[-1]
                if not job_uuid or job_uuid in seen_ids:
                    continue
                seen_ids.add(job_uuid)

                name_loc = card.locator("h2.jobs_name, h2, h3").first
                title = (name_loc.inner_text(timeout=1000) if name_loc.count() else "").strip()
                if not title:
                    continue

                sal_loc = card.locator(".job_salary-bold, .jobs_salary").first
                rate_str = (
                    sal_loc.inner_text(timeout=500) if sal_loc.count() else ""
                ).strip() or "Không nêu rõ"
                skills_els = card.locator(".jobs_skill-cap").all()
                skills = [el.inner_text(timeout=300).strip() for el in skills_els[:8] if el.count()]

                content = f"Mức trả thù lao: {rate_str}"
                if skills:
                    content += f"\nKỹ năng yêu cầu: {', '.join(skills)}"

                results.append(
                    JobItem(
                        id=f"micro1:{job_uuid}",
                        source_type="micro1",
                        platform=display_name,
                        title=title,
                        url=clean_url,
                        raw_url=href,
                        content=content,
                        location="Remote",
                        has_ref=has_ref,
                    )
                )
            browser.close()
    except Exception as exc:
        logger.warning("[Micro1 Playwright] Không thể đọc trang trên đám mây: %s", exc)
        return []

    logger.info("[Micro1 Playwright] Đọc được %d job mới nhất từ trang công khai.", len(results))
    return results


def enrich_micro1_job_detail(client: httpx.Client, job: JobItem) -> tuple[bool, str]:
    """
    Lấy thêm mô tả chi tiết & danh sách quốc gia hợp lệ (JSON-LD trong SSR HTML)
    cho các ứng viên Micro1 vượt qua Lớp 1 trước khi gọi Gemini.
    Trả về (vn_allowed, note).
    """
    if job.source_type != "micro1":
        return True, "OK"

    try:
        resp = client.get(job.url, headers={"User-Agent": BROWSER_LIKE_UA})
        if resp.status_code >= 400:
            return True, "Không đọc được trang chi tiết, giữ nguyên dữ liệu tóm tắt"
    except httpx.HTTPError:
        return True, "Lỗi mạng nhẹ khi tải chi tiết, giữ nguyên dữ liệu tóm tắt"

    chunks: list[str] = []
    for match in NEXT_RSC_CHUNK_RE.finditer(resp.text):
        try:
            chunks.append(json.loads(match.group(1)))
        except ValueError:
            continue

    for chunk in chunks:
        if '"@type":"JobPosting"' not in chunk and '"@type": "JobPosting"' not in chunk:
            continue
        try:
            start = chunk.find("{")
            ld_data = json.loads(chunk[start:])
        except ValueError:
            continue

        reqs = ld_data.get("applicantLocationRequirements") or []
        if isinstance(reqs, dict):
            reqs = [reqs]
        countries = [
            str(r.get("name", "")).strip()
            for r in reqs
            if isinstance(r, dict) and r.get("name")
        ]
        if countries:
            vn_ok = any(c.lower() in ("vietnam", "viet nam", "global", "worldwide") for c in countries)
            if not vn_ok:
                sample = ", ".join(countries[:5])
                job.location = f"Restricted ({sample})"
                return False, f"Micro1 giới hạn quốc gia ứng tuyển (không có Vietnam: {sample})"
            job.location = "Vietnam Eligible (Remote)"

        desc_html = str(ld_data.get("description") or "")
        if desc_html:
            desc_plain = html_to_text(desc_html, max_chars=2800)
            job.content = f"{job.content}\n\nChi tiết công việc:\n{desc_plain}"
        break

    return True, "OK"


def fetch_greenhouse_board(client: httpx.Client, company_slug: str, display_name: str) -> list[JobItem]:
    """Đọc API công khai của Greenhouse: boards-api.greenhouse.io/v1/boards/{company}/jobs"""
    url = f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs?content=true"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("[Greenhouse] Không thể quét '%s' (%s): %s", display_name, company_slug, exc)
        return []

    jobs_list = payload.get("jobs", []) if isinstance(payload, dict) else []
    results: list[JobItem] = []
    for job in jobs_list:
        ext_id = str(job.get("id", "")).strip()
        title = str(job.get("title", "")).strip()
        raw_url = str(job.get("absolute_url", "")).strip()
        if not ext_id or not title or not raw_url:
            continue

        loc_obj = job.get("location") or {}
        location = str(loc_obj.get("name", "")).strip() if isinstance(loc_obj, dict) else ""
        raw_html = str(job.get("content", ""))
        clean_url, has_ref = sanitize_url(raw_url)

        results.append(
            JobItem(
                id=f"greenhouse:{company_slug}:{ext_id}",
                source_type="greenhouse",
                platform=f"{display_name} (Greenhouse)",
                title=title,
                url=clean_url,
                raw_url=raw_url,
                content=html_to_text(raw_html),
                location=location,
                published_at=str(job.get("updated_at") or job.get("first_published") or ""),
                has_ref=has_ref,
            )
        )
    return results


def fetch_lever_board(client: httpx.Client, company_slug: str, display_name: str) -> list[JobItem]:
    """Đọc API công khai của Lever: api.lever.co/v0/postings/{company}"""
    url = f"https://api.lever.co/v0/postings/{company_slug}?mode=json"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("[Lever] Không thể quét '%s' (%s): %s", display_name, company_slug, exc)
        return []

    if not isinstance(payload, list):
        return []

    results: list[JobItem] = []
    for job in payload:
        ext_id = str(job.get("id", "")).strip()
        title = str(job.get("text", "")).strip()
        raw_url = str(job.get("hostedUrl") or job.get("applyUrl") or "").strip()
        if not ext_id or not title or not raw_url:
            continue

        cats = job.get("categories") or {}
        loc_parts = []
        if isinstance(cats, dict) and cats.get("location"):
            loc_parts.append(str(cats["location"]))
        if job.get("country"):
            loc_parts.append(str(job["country"]))
        if job.get("workplaceType"):
            loc_parts.append(str(job["workplaceType"]))
        location = " | ".join(loc_parts)

        desc_plain = str(job.get("descriptionPlain") or "")
        extra_plain = str(job.get("additionalPlain") or "")
        lists_text = ""
        for lst in job.get("lists") or []:
            if isinstance(lst, dict):
                heading = lst.get("text", "")
                items_html = lst.get("content", "")
                lists_text += f"\n{heading}:\n{html_to_text(items_html, max_chars=1500)}"

        combined_text = "\n\n".join(p for p in (desc_plain, lists_text.strip(), extra_plain) if p)
        if len(combined_text) > MAX_CONTENT_CHARS:
            combined_text = combined_text[:MAX_CONTENT_CHARS] + "..."

        clean_url, has_ref = sanitize_url(raw_url)
        created_ms = job.get("createdAt")
        published_at = str(created_ms) if created_ms else ""

        results.append(
            JobItem(
                id=f"lever:{company_slug}:{ext_id}",
                source_type="lever",
                platform=f"{display_name} (Lever)",
                title=title,
                url=clean_url,
                raw_url=raw_url,
                content=combined_text,
                location=location,
                published_at=published_at,
                has_ref=has_ref,
            )
        )
    return results


def fetch_ashby_board(client: httpx.Client, company_slug: str, display_name: str) -> list[JobItem]:
    """Đọc API công khai của Ashby: api.ashbyhq.com/posting-api/job-board/{company}"""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{company_slug}"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("[Ashby] Không thể quét '%s' (%s): %s", display_name, company_slug, exc)
        return []

    jobs_list = payload.get("jobs", []) if isinstance(payload, dict) else []
    results: list[JobItem] = []
    for job in jobs_list:
        if job.get("isListed") is False:
            continue
        ext_id = str(job.get("id", "")).strip()
        title = str(job.get("title", "")).strip()
        raw_url = str(job.get("jobUrl") or job.get("applyUrl") or "").strip()
        if not ext_id or not title or not raw_url:
            continue

        loc_parts = []
        if job.get("location"):
            loc_parts.append(str(job["location"]))
        if job.get("workplaceType"):
            loc_parts.append(str(job["workplaceType"]))
        elif job.get("isRemote") is True:
            loc_parts.append("Remote")
        location = " | ".join(loc_parts)

        desc_plain = str(job.get("descriptionPlain") or "")
        if not desc_plain and job.get("descriptionHtml"):
            desc_plain = html_to_text(str(job["descriptionHtml"]))
        elif len(desc_plain) > MAX_CONTENT_CHARS:
            desc_plain = desc_plain[:MAX_CONTENT_CHARS] + "..."

        clean_url, has_ref = sanitize_url(raw_url)
        results.append(
            JobItem(
                id=f"ashby:{company_slug}:{ext_id}",
                source_type="ashby",
                platform=f"{display_name} (Ashby)",
                title=title,
                url=clean_url,
                raw_url=raw_url,
                content=desc_plain,
                location=location,
                published_at=str(job.get("publishedAt") or ""),
                has_ref=has_ref,
            )
        )
    return results


def _matches_source_filter(tokens: set[str] | None, *names: str) -> bool:
    if not tokens:
        return True
    lowered = " ".join(names).lower()
    return any(tok in lowered for tok in tokens)


def fetch_all_jobs(config: dict[str, Any], only_sources: set[str] | None = None) -> list[JobItem]:
    """Quét tuần tự tất cả nguồn bật (enabled=true), cô lập lỗi từng nguồn."""
    all_jobs: list[JobItem] = []
    default_headers = {
        "User-Agent": "ai-job-radar/1.0 (+https://github.com)",
        "Accept": "application/json, text/plain, */*",
    }

    with httpx.Client(timeout=20.0, follow_redirects=True, headers=default_headers) as client:
        # 1. Luồng Reddit RSS
        reddit_feeds = config.get("reddit_rss", [])
        reddit_idx = 0
        for feed in reddit_feeds:
            if not feed.get("enabled", True):
                continue
            name = feed.get("name") or feed.get("url", "Reddit")
            url = feed.get("url", "")
            if not url or not _matches_source_filter(only_sources, "reddit", name):
                continue
            if reddit_idx > 0:
                time.sleep(0.8)
            reddit_idx += 1
            fetched = fetch_reddit_rss_feed(client, name=name, url=url)
            logger.info("[Reddit RSS] %s -> %d bài viết", name, len(fetched))
            all_jobs.extend(fetched)

        # 2. Luồng Chợ việc làm AI công khai (Mercor Explore & Micro1)
        marketplaces = config.get("marketplaces", {})

        mercor_cfg = marketplaces.get("mercor_explore", {})
        if mercor_cfg.get("enabled", False) and _matches_source_filter(
            only_sources, "mercor", "mercor_explore", str(mercor_cfg.get("name", ""))
        ):
            m_name = str(mercor_cfg.get("name") or "Mercor Explore")
            fetched = fetch_mercor_explore(client, display_name=m_name)
            logger.info("[Marketplace] %s -> %d tin tuyển dụng", m_name, len(fetched))
            all_jobs.extend(fetched)

        micro1_cfg = marketplaces.get("micro1", {})
        if micro1_cfg.get("enabled", False) and _matches_source_filter(
            only_sources, "micro1", str(micro1_cfg.get("name", ""))
        ):
            u_name = str(micro1_cfg.get("name") or "Micro1 Jobs")
            max_pages = int(micro1_cfg.get("max_pages") or 4)
            fetched = fetch_micro1_portal(client, display_name=u_name, max_pages=max_pages)
            logger.info("[Marketplace] %s -> %d tin tuyển dụng", u_name, len(fetched))
            all_jobs.extend(fetched)

        # 3. Luồng Public ATS APIs
        ats_boards = config.get("ats_boards", {})
        ats_dispatch = {
            "greenhouse": fetch_greenhouse_board,
            "lever": fetch_lever_board,
            "ashby": fetch_ashby_board,
        }
        for ats_type, handler in ats_dispatch.items():
            boards = ats_boards.get(ats_type, [])
            for board in boards:
                if not board.get("enabled", True):
                    continue
                slug = str(board.get("company", "")).strip()
                display_name = str(board.get("name") or slug).strip()
                if not slug or not _matches_source_filter(only_sources, ats_type, slug, display_name):
                    continue
                fetched = handler(client, company_slug=slug, display_name=display_name)
                logger.info("[%s] %s -> %d tin tuyển dụng", ats_type.capitalize(), display_name, len(fetched))
                all_jobs.extend(fetched)

    return all_jobs
