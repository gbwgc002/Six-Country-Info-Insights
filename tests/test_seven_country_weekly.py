from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import main as seven_country_main
from collectors.base import NewsItem
from country_candidate_store import items_for_period, merge_and_save
from monitoring import empty_feishu_receipt
from publishers.feishu_publisher import FeishuPublisher


ROOT = Path(__file__).resolve().parents[1]
BEIJING = ZoneInfo("Asia/Shanghai")


class UbuntuPdfWorkflowDependencyTests(unittest.TestCase):
    def test_all_pdf_workflows_and_readme_avoid_removed_ubuntu_2604_package(self):
        pdf_workflows = [
            ".github/workflows/daily-digest.yml",
            ".github/workflows/country-insights-weekly.yml",
            ".github/workflows/ai-insights-weekly.yml",
            ".github/workflows/country-insight-preview.yml",
        ]
        for rel_path in pdf_workflows:
            content = (ROOT / rel_path).read_text(encoding="utf-8")
            self.assertNotIn("libgdk-pixbuf2.0-0", content, rel_path)
            self.assertIn("libgdk-pixbuf-2.0-0", content, rel_path)
            self.assertIn("libpangoft2-1.0-0", content, rel_path)
            self.assertIn("libharfbuzz-subset0", content, rel_path)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("libgdk-pixbuf2.0-0", readme)
        self.assertIn("libgdk-pixbuf-2.0-0", readme)


class SevenCountryWeeklyPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_collect_daily_candidates_persists_all_seven_countries(self):
        sample_items = [
            NewsItem(
                title="EE1 mobile payments shift",
                url="https://example.com/ee1",
                source="Moscow Times",
                category="commerce_economy",
                country="russia",
                published=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc),
            ),
            NewsItem(
                title="Kenya mobile money adoption grows",
                url="https://example.com/kenya",
                source="The Standard",
                category="digital_ecosystem",
                country="kenya",
                published=datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc),
            ),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "candidates.json"
            with patch.object(
                seven_country_main,
                "collect_all_sources",
                new=AsyncMock(return_value=sample_items),
            ):
                exit_code = await seven_country_main.collect_daily_candidates(
                    store_path=store_path
                )
            self.assertEqual(exit_code, 0)
            stored = items_for_period(
                start=datetime(2026, 11, 30, tzinfo=BEIJING).date(),
                end=datetime(2026, 12, 6, tzinfo=BEIJING).date(),
                path=store_path,
                timezone_info=BEIJING,
            )
            self.assertEqual({item.country for item in stored}, {"russia", "kenya"})

    async def test_publish_previous_week_merges_pool_and_uses_weekly_presentation(self):
        # Monday 2026-12-07 06:25 Beijing -> previous natural week is 2026-11-30..2026-12-06
        run_time = datetime(2026, 12, 7, 6, 25, tzinfo=BEIJING)
        cached_item = NewsItem(
            title="Mid-week Indonesia retail shift",
            url="https://example.com/indonesia-midweek",
            source="Local ID",
            category="commerce_economy",
            country="indonesia",
            published=datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc),
        )
        fresh_in_period = NewsItem(
            title="Sunday Kenya telecom policy update",
            url="https://example.com/kenya-sunday",
            source="Local KE",
            category="macro_infra",
            country="kenya",
            published=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
        )
        fresh_outside_period = NewsItem(
            title="Monday morning article outside previous week",
            url="https://example.com/monday-outside",
            source="Local IN",
            category="mobile_market",
            country="india",
            published=datetime(2026, 12, 7, 0, 10, tzinfo=timezone.utc),
        )

        captured_render = {}
        captured_card = {}

        class FakeEmailSender:
            def render_email(self, categories, category_names, highlights="", date_label=None, **kwargs):
                captured_render["categories"] = categories
                captured_render["date_label"] = date_label
                captured_render["kwargs"] = kwargs
                return "<html><body>weekly</body></html>"

            def generate_pdf(self, html_content, output_path):
                Path(output_path).write_bytes(b"%PDF-1.4 test")
                captured_render["pdf_path"] = output_path
                return True

        class FakePublisher:
            def is_configured(self):
                return True

            async def upload_pdf(self, pdf_path, title, chat_id):
                return "https://feishu.cn/file/fallback"

            async def send_digest_card(
                self,
                chat_id,
                title,
                highlights,
                categories,
                category_names,
                doc_url=None,
                bilingual=False,
                highlights_heading=None,
            ):
                captured_card.update(
                    {
                        "chat_id": chat_id,
                        "title": title,
                        "doc_url": doc_url,
                        "highlights_heading": highlights_heading,
                    }
                )
                return {
                    **empty_feishu_receipt("acknowledged"),
                    "api_ack_at": "2026-12-06T22:30:00Z",
                }

            async def cleanup_old_documents(self):
                return 0

        class FakeArchive:
            def __init__(self, publisher):
                self.publisher = publisher

            async def upload_pdf(self, pdf_path, title, chat_id, report_kind):
                captured_card["archive_kind"] = report_kind
                captured_card["archive_title"] = title
                return "https://feishu.cn/file/archived-weekly"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            store_path = root / "candidates.json"
            receipt_path = root / "receipt.json"
            merge_and_save(
                [cached_item],
                path=store_path,
                collected_at=datetime(2026, 12, 2, 23, 15, tzinfo=timezone.utc),
            )
            env = {
                "FEISHU_BOT_CHAT_ID": "oc_software_research",
                "REQUIRE_FEISHU_DELIVERY": "true",
                "MONITOR_DESTINATION_TIER": "production",
                "MONITOR_RECEIPT_PATH": str(receipt_path),
                "GOOGLE_SA_JSON": "",
                "TO_EMAIL": "",
            }
            with patch.dict(os.environ, env, clear=False), patch.object(
                seven_country_main,
                "collect_all_sources",
                new=AsyncMock(return_value=[fresh_in_period, fresh_outside_period]),
            ), patch.object(
                seven_country_main, "EmailSender", FakeEmailSender
            ), patch.object(
                seven_country_main, "FeishuPublisher", FakePublisher
            ), patch.object(
                seven_country_main, "FeishuArchiveManager", FakeArchive
            ), patch.object(
                seven_country_main, "WEASYPRINT_AVAILABLE", True
            ):
                exit_code = await seven_country_main.main_async(
                    previous_week=True,
                    store_path=store_path,
                    now=run_time,
                )
            self.assertEqual(exit_code, 0)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))

        included_urls = {
            item.url
            for items in captured_render["categories"].values()
            for item in items
        }
        self.assertEqual(
            included_urls,
            {cached_item.url, fresh_in_period.url},
        )
        self.assertEqual(
            captured_render["date_label"],
            "2026年11月30日 至 2026年12月06日",
        )
        self.assertEqual(
            captured_render["kwargs"]["report_title"],
            "七国用研洞察周报",
        )
        self.assertEqual(
            captured_render["kwargs"]["highlights_title"],
            "⚡ 本周要点",
        )
        self.assertEqual(
            captured_render["kwargs"]["toc_title"],
            "📑 本周目录",
        )
        self.assertIn(
            "周报统一保留近 7 天合格内容",
            " ".join(captured_render["kwargs"]["source_appendix"]["filter_rules"]),
        )
        self.assertEqual(
            captured_card["title"],
            "🔍 七国用研洞察周报 - 2026-11-30 至 2026-12-06",
        )
        self.assertEqual(captured_card["highlights_heading"], "本周要点")
        self.assertEqual(captured_card["archive_kind"], "six_country")
        self.assertEqual(
            receipt["deliveries"][0]["target_label"],
            "软件用研 · 七国周报",
        )
        self.assertEqual(receipt["deliveries"][0]["status"], "acknowledged")
        Path(captured_render["pdf_path"]).unlink(missing_ok=True)

    def test_feishu_card_supports_custom_weekly_highlights_heading(self):
        card_json = FeishuPublisher()._build_card_content(
            "🔍 七国用研洞察周报 - 2026-11-30 至 2026-12-06",
            "1. 核心趋势说明",
            {},
            {},
            doc_url="https://feishu.cn/file/weekly",
            highlights_heading="本周要点",
        )
        payload = json.loads(card_json)
        self.assertIn("**⚡ 本周要点**", payload["elements"][0]["text"]["content"])

    def test_seven_country_and_five_country_share_default_store_cleanly(self):
        import country_report
        from country_candidate_store import DEFAULT_STORE_PATH

        self.assertEqual(
            seven_country_main.parse_args([]).store_path,
            DEFAULT_STORE_PATH,
        )
        self.assertEqual(
            country_report.DEFAULT_STORE_PATH,
            DEFAULT_STORE_PATH,
        )
        shared_items = [
            NewsItem(
                title="EE1 market policy",
                url="https://example.com/ee1-policy",
                source="Moscow Times",
                category="macro_infra",
                country="russia",
            ),
            NewsItem(
                title="Kenya mobile money",
                url="https://example.com/kenya-money",
                source="The Standard",
                category="digital_ecosystem",
                country="kenya",
            ),
            NewsItem(
                title="India digital retail",
                url="https://example.com/india-retail",
                source="Inc42",
                category="commerce_economy",
                country="india",
            ),
        ]
        five_country_only = country_report._relevant_country_candidates(
            shared_items,
            list(country_report.COUNTRY_REPORTS),
        )
        self.assertEqual([item.country for item in five_country_only], ["india"])


if __name__ == "__main__":
    unittest.main()
