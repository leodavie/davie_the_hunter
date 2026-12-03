from __future__ import annotations

import html
import json
import logging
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


def html_to_text(raw_html: str, max_chars: int = MAX_CONTENT_CHARS) -> str:
    """Chuyển HTML sang plain text gọn gàng để tiết kiệm token cho Gemini."""
    if not raw_html:
        return ""
    # Giải mã tối đa 2 lần phòng trường hợp Greenhouse/Reddit double-escape HTML entities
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

    # Atom 1.0 (chuẩn mặc định của Reddit .rss)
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

    # Dự phòng RSS 2.0 (<rss><channel><item>)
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
                has_ref=(url_has_ref or ext_has_ref),
            )
        )
    return items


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


def fetch_all_jobs(config: dict[str, Any]) -> list[JobItem]:
    """Quét tuần tự tất cả nguồn bật (enabled=true), cô lập lỗi từng nguồn."""
    all_jobs: list[JobItem] = []
    default_headers = {
        "User-Agent": "ai-job-radar/1.0 (+https://github.com)",
        "Accept": "application/json, text/plain, */*",
    }

    with httpx.Client(timeout=15.0, follow_redirects=True, headers=default_headers) as client:
        # 1. Luồng Reddit RSS
        reddit_feeds = config.get("reddit_rss", [])
        for idx, feed in enumerate(reddit_feeds):
            if not feed.get("enabled", True):
                continue
            name = feed.get("name") or feed.get("url", "Reddit")
            url = feed.get("url", "")
            if not url:
                continue
            if idx > 0:
                time.sleep(0.8)  # Tránh burst rate-limit trên Reddit
            fetched = fetch_reddit_rss_feed(client, name=name, url=url)
            logger.info("[Reddit RSS] %s -> %d bài viết", name, len(fetched))
            all_jobs.extend(fetched)

        # 2. Luồng Public ATS APIs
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
                if not slug:
                    continue
                fetched = handler(client, company_slug=slug, display_name=display_name)
                logger.info("[%s] %s -> %d tin tuyển dụng", ats_type.capitalize(), display_name, len(fetched))
                all_jobs.extend(fetched)

    return all_jobs
