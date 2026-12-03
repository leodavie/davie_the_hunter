from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

from src.fetchers import extract_external_urls, fetch_reddit_rss_feed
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
