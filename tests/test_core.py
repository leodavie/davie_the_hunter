from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

from src.fetchers import (
    fetch_mercor_explore,
    fetch_micro1_portal,
    fetch_reddit_rss_feed,
)
from src.filters import apply_layer1_filter, sanitize_url
from src.models import AIJobEvaluation, JobItem
from src.notifier import format_telegram_markdown
from src.storage import SeenJobsStore


SAMPLE_REDDIT_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>t3_xyz999</id>
    <title>[Hiring] Vietnamese AI Rubric Evaluator - $30/hr Paid Assessment</title>
    <link href="https://www.reddit.com/r/mercor_ai/comments/xyz999/hiring/?utm_source=share&amp;ref=sneaky123"/>
    <updated>2026-12-03T02:00:00+00:00</updated>
    <content type="html">&lt;div&gt;Apply here: &lt;a href="https://work.mercor.com/jobs/job_123?referralCode=abc999&amp;source=reddit"&gt;Mercor Link&lt;/a&gt;&lt;/div&gt;</content>
  </entry>
</feed>
"""


class TestAIJobRadarCore(unittest.TestCase):
    def test_sanitize_url_strips_ref_and_flags(self) -> None:
        clean, has_ref = sanitize_url("https://work.mercor.com/jobs/123?ref=user42&lang=vi&utm_source=reddit")
        self.assertEqual(clean, "https://work.mercor.com/jobs/123?lang=vi")
        self.assertTrue(has_ref)

        clean2, has_ref2 = sanitize_url("https://alignerr.com/apply?via=john&referral=xyz")
        self.assertEqual(clean2, "https://alignerr.com/apply")
        self.assertTrue(has_ref2)

        clean3, has_ref3 = sanitize_url("https://boards.greenhouse.io/toloka/jobs/111?utm_medium=rss")
        self.assertEqual(clean3, "https://boards.greenhouse.io/toloka/jobs/111")
        self.assertFalse(has_ref3)

    def test_layer1_blocks_scam_and_geo_keywords(self) -> None:
        blocked_samples = [
            "Easy $50/hr AI training, DM me for link!",
            "Please inbox me to get onboarded",
            "Contact my WhatsApp +123456",
            "Drop a comment interested below",
            "Great project ($40/hr) - US only",
            "Open to US residents only with SSN",
            "Contract is W2 only",
            "Hiring AI Raters - UK only",
        ]
        for text in blocked_samples:
            job = JobItem(
                id="reddit:test",
                source_type="reddit",
                platform="r/beermoneyglobal",
                title=text,
                url="https://www.reddit.com/r/beermoneyglobal/comments/1",
                content="",
            )
            passed, _ = apply_layer1_filter(job)
            self.assertFalse(passed, f"Lẽ ra phải chặn câu: {text}")

    def test_layer1_passes_clean_vn_job_and_strips_inline_ref(self) -> None:
        job = JobItem(
            id="reddit:vn1",
            source_type="reddit",
            platform="r/Alignerr",
            title="New Vietnamese Audio Paid Assessment ($25/hr)",
            url="https://www.reddit.com/r/Alignerr/comments/vn1",
            content="Apply fast at https://app.alignerr.com/jobs/audio-vn?referral=mycode before slots fill!",
        )
        passed, reason = apply_layer1_filter(job)
        self.assertTrue(passed, reason)
        self.assertTrue(job.has_ref)
        self.assertIn("https://app.alignerr.com/jobs/audio-vn", job.content)
        self.assertNotIn("referral=", job.content)

    def test_reddit_atom_parser_extracts_clean_links(self) -> None:
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-type": "application/atom+xml; charset=UTF-8"}
        mock_resp.text = SAMPLE_REDDIT_ATOM
        mock_client.get.return_value = mock_resp

        items = fetch_reddit_rss_feed(mock_client, "r/mercor_ai", "https://www.reddit.com/r/mercor_ai/new/.rss")
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.id, "reddit:t3_xyz999")
        self.assertTrue(item.has_ref)
        self.assertEqual(item.url, "https://www.reddit.com/r/mercor_ai/comments/xyz999/hiring/")
        self.assertEqual(item.external_urls, ["https://work.mercor.com/jobs/job_123?source=reddit"])

    def test_mercor_explore_fetcher_and_vnm_geo_filter(self) -> None:
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "listings": [
                {
                    "listingId": "list_vn_1",
                    "title": "Vietnamese Linguistic Expert",
                    "description": "Evaluate Vietnamese AI prompts.",
                    "rateMin": 40,
                    "rateMax": 40,
                    "payRateFrequency": "hourly",
                    "commitment": "part-time",
                    "listingType": "standard",
                    "status": "active",
                    "eligibleResidenceLocation": [],
                    "ineligibleResidenceLocation": [],
                    "postedAt": "2026-12-03T01:00:00",
                },
                {
                    "listingId": "list_us_only",
                    "title": "Clinicians Survey",
                    "description": "US clinicians survey.",
                    "rateMin": 90,
                    "rateMax": 90,
                    "payRateFrequency": "one-time",
                    "commitment": "task-based",
                    "listingType": "standard",
                    "status": "active",
                    "eligibleResidenceLocation": ["USA"],
                    "ineligibleResidenceLocation": ["VNM"],
                    "postedAt": "2026-12-03T02:00:00",
                },
            ]
        }
        mock_client.get.return_value = mock_resp
        jobs = fetch_mercor_explore(mock_client)
        self.assertEqual(len(jobs), 2)

        by_id = {j.id: j for j in jobs}
        passed_vn, _ = apply_layer1_filter(by_id["mercor_explore:list_vn_1"])
        passed_us, _ = apply_layer1_filter(by_id["mercor_explore:list_us_only"])
        self.assertTrue(passed_vn)
        self.assertFalse(passed_us)

    def test_layer1_blocks_coding_and_passes_creative_generalist(self) -> None:
        coding_titles = [
            "Large Codebases and Frameworks (SWE)",
            "Life Sciences Research Expert (Python)",
            "Materials Science Expert (Coding)",
            "Senior Software Engineer",
            "Application Users - Visual Studio Code on macOS - Code",
        ]
        for title in coding_titles:
            job = JobItem(
                id="micro1:code1",
                source_type="micro1",
                platform="Micro1 Jobs",
                title=title,
                url="https://jobs.micro1.ai/post/1",
                location="Remote",
            )
            passed, _ = apply_layer1_filter(job)
            self.assertFalse(passed, f"Lẽ ra phải chặn job lập trình: {title}")

        creative_titles = [
            "Graphic and Editorial Design Expert",
            "Film & Video Craft Expert (Camera, VFX, Editing & Performance)",
            "Application Users - Photoshop on Windows - Generalist",
            "Photo and Visual Editors",
            "Generalist",
        ]
        for title in creative_titles:
            job = JobItem(
                id="mercor_explore:cr1",
                source_type="mercor_explore",
                platform="Mercor Explore",
                title=title,
                url="https://work.mercor.com/jobs/list_1/test",
                location="Remote (Global / VNM Allowed)",
            )
            passed, reason = apply_layer1_filter(job)
            self.assertTrue(passed, f"Lẽ ra phải giữ job sáng tạo/generalist '{title}': {reason}")

    def test_micro1_portal_fetcher(self) -> None:
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": True,
            "total": 1,
            "data": [
                {
                    "job_id": "abc-123",
                    "job_name": "Multilingual Audio Rubric Trainer",
                    "ideal_hourly_rate": {"min": 25, "max": 45},
                    "role_type": "specialist",
                    "domain_slug": "linguistics",
                    "job_type": "REGULAR",
                    "skills": ["Vietnamese", "RLHF", "Audio"],
                    "apply_url": "https://jobs.micro1.ai/post/abc-123?utm_source=micro1&utm_medium=job_portal",
                    "date_posted": "2026-12-03 03:00:00",
                }
            ],
        }
        mock_client.post.return_value = mock_resp
        jobs = fetch_micro1_portal(mock_client, max_pages=1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].id, "micro1:abc-123")
        self.assertEqual(jobs[0].url, "https://jobs.micro1.ai/post/abc-123")
        self.assertIn("$25-$45/hr", jobs[0].content)

    def test_seen_jobs_store_persistence(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "seen_jobs.json"
            store = SeenJobsStore(path)
            added = store.mark_many_seen(["job:1", "job:2", "job:1"])
            self.assertEqual(added, 2)
            store.save()

            reloaded = SeenJobsStore(path)
            self.assertTrue(reloaded.is_seen("job:1"))
            self.assertFalse(reloaded.is_seen("job:3"))

    def test_telegram_markdown_escaping(self) -> None:
        job = JobItem(
            id="ashby:mercor:1",
            source_type="ashby",
            platform="Mercor (Ashby)",
            title="[Urgent] C++ & Python_Trainer ($35-$50/hr)!",
            url="https://jobs.ashbyhq.com/mercor/123",
            has_ref=True,
        )
        ev = AIJobEvaluation(
            score=9,
            category="paid_assessment",
            pay_rate="$35-$50/hr",
            vn_eligible=True,
            reason="Tuyển Global có trả tiền bài test",
            short_summary_vi="Mercor mở kèo Paid Assessment cho lập trình viên Python/C++ ($35-$50/hr).\nHỗ trợ remote từ Việt Nam, nên nộp sớm trước khi đóng form.",
        )
        msg = format_telegram_markdown(job, ev)
        self.assertIn("9/10", msg)
        self.assertIn("\\[Urgent\\]", msg)
        self.assertIn("Python\\_Trainer", msg)
        self.assertIn("Cảnh báo:", msg)


if __name__ == "__main__":
    unittest.main()
