#!/usr/bin/env python3
"""
Seven-Country Info Insights (七国用研洞察)

Collects user-research insights from Russia, India, Indonesia,
Nigeria, Kenya, Pakistan, and Bangladesh — covering macro environment, commerce,
digital ecosystems, pop culture, and mobile markets.

Daily runs accumulate a persistent candidate pool without pushing.
Weekly runs (Monday) merge the week's candidate pool with a final collection,
summarise with Gemini AI, and push via Feishu bot / email.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

# Load environment variables from .env file if it exists
load_dotenv()

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from collectors import (
    collect_all_rss,
    NewsItem,
)
from country_candidate_store import (
    SEVEN_COUNTRY_STORE_PATH,
    items_for_period,
    merge_and_save,
)
from processors import (
    GeminiSummarizer,
    finalize_categories,
    infer_country,
    process_items,
)
from email_sender import send_digest_email, EmailSender, WEASYPRINT_AVAILABLE
from publishers.feishu_archive import (
    SIX_COUNTRY,
    FeishuArchiveError,
    FeishuArchiveManager,
)
from publishers.feishu_publisher import FeishuPublisher
from publishers.feishu_publisher import FeishuSendError
from reporting import (
    REPORT_TIMEZONE,
    ReportPeriod,
    build_source_appendix,
    get_report_period,
)
from monitoring import (
    new_run_receipt,
    record_delivery,
    require_all_required_primary,
    write_receipt_atomic,
)


def report_now() -> datetime:
    """Use Beijing time for report dates, including the 22:25 UTC schedule."""
    return datetime.now(REPORT_TIMEZONE)


def load_config(config_path: str = "config/sources.yaml") -> dict:
    """Load configuration from YAML file."""
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


async def collect_all_sources(config: dict) -> list[NewsItem]:
    """Collect news from all configured sources."""
    tasks = []

    # RSS sources (primary collection method)
    if config.get("rss_sources"):
        tasks.append(collect_all_rss(config["rss_sources"]))

    # Run all collectors concurrently
    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_items = []
    for result in results:
        if isinstance(result, list):
            all_items.extend(result)
        elif isinstance(result, Exception):
            print(f"Collector error: {result}")

    return all_items


def _weekly_collection_config(config: dict) -> dict:
    """Raise per-source item caps slightly so daily/weekly collection preserves coverage."""
    weekly_config = copy.deepcopy(config)
    for source in weekly_config.get("rss_sources", {}).values():
        if source.get("enabled", True):
            source["max_items"] = max(int(source.get("max_items", 10)), 20)
    return weekly_config


def _deduplicate_items(items: list[NewsItem]) -> list[NewsItem]:
    selected: dict[str, NewsItem] = {}
    for item in items:
        key = item.url.strip().casefold() if item.url else item.title.casefold()
        if key:
            selected[key] = item
    return list(selected.values())


def _items_in_period(
    items: list[NewsItem],
    period: ReportPeriod,
    *,
    collected_at: datetime,
) -> list[NewsItem]:
    filtered = []
    for item in items:
        event_time = item.published or collected_at
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        local_date = event_time.astimezone(REPORT_TIMEZONE).date()
        if period.start <= local_date <= period.end:
            filtered.append(item)
    return filtered


async def collect_daily_candidates(
    *,
    store_path: Path = SEVEN_COUNTRY_STORE_PATH,
    config_path: Path | None = None,
) -> int:
    """Collect one daily seven-country snapshot into the persistent candidate pool."""
    resolved_config_path = config_path or (
        Path(__file__).parent / "config" / "sources.yaml"
    )
    config = load_config(str(resolved_config_path))
    print("📡 Collecting daily seven-country candidate pool (no group push)...")
    all_items = await collect_all_sources(_weekly_collection_config(config))
    if not all_items:
        raise RuntimeError("No source items were collected; candidate pool unchanged")
    total = merge_and_save(all_items, path=store_path, max_items=8000)
    print(
        f"✅ Collected {len(all_items)} raw items; "
        f"stored {total} deduplicated seven-country candidates"
    )
    return 0


async def main_async(
    *,
    previous_week: bool = False,
    store_path: Path = SEVEN_COUNTRY_STORE_PATH,
    now: datetime | None = None,
    config_path: Path | None = None,
) -> int:
    """Weekly publish entry point (Async)."""
    monitor_receipt = new_run_receipt(
        "seven-country-daily", ["seven-country-daily"]
    )
    write_receipt_atomic(monitor_receipt)
    delivery_required = os.environ.get("REQUIRE_FEISHU_DELIVERY", "").lower() in {
        "1", "true", "yes", "on"
    }
    current = now or report_now()
    period = get_report_period(current, previous_week=previous_week)
    print(f"\n{'='*60}")
    print(f"🔍 七国用研洞察周报 - {current.strftime('%Y-%m-%d %H:%M')}")
    print(f"   周期：{period.iso_range_label}")
    print("   EE1 · India · Indonesia · Nigeria · Kenya · Pakistan · Bangladesh")
    print(f"{'='*60}\n")

    # Load config
    resolved_config_path = config_path or (
        Path(__file__).parent / "config" / "sources.yaml"
    )
    config = load_config(str(resolved_config_path))

    # Get output settings
    output_config = config.get("output", {})
    category_names = output_config.get("category_names", {})
    max_per_category = output_config.get("max_per_category", 15)
    pre_ai_max_per_category = output_config.get(
        "pre_ai_max_per_category",
        max_per_category * 2,
    )
    category_order = output_config.get("category_order", [])

    # Load daily candidate pool for the target week and merge a final collection
    cached_items = items_for_period(
        start=period.start,
        end=period.end,
        path=store_path,
        timezone_info=REPORT_TIMEZONE,
    )
    print(
        f"📚 Loaded {len(cached_items)} daily candidates for "
        f"{period.start}–{period.end}"
    )

    print("📡 Running final collection from sources...")
    fresh_raw = await collect_all_sources(_weekly_collection_config(config))
    fresh_items = _items_in_period(fresh_raw, period, collected_at=current)
    all_items = _deduplicate_items(cached_items + fresh_items)
    print(
        f"   Weekly pool: {len(all_items)} items "
        f"({len(fresh_items)} from final collection)\n"
    )

    if not all_items:
        print("❌ No items available for the weekly period. Check configuration and network.")
        record_delivery(
            monitor_receipt,
            "seven-country-daily",
            status="blocked",
            error_code="content_missing",
        )
        write_receipt_atomic(monitor_receipt)
        require_all_required_primary(monitor_receipt, delivery_required)
        return 1

    # Process items (dedupe, rank across the 7-day period, group)
    print("🔄 Processing items...")
    categories = process_items(
        all_items,
        max_per_category=pre_ai_max_per_category,
        apply_date_filter=False,
    )
    total_items = sum(len(items) for items in categories.values())
    print(f"   After processing: {total_items} items in {len(categories)} categories\n")

    # Initialize summarizer (service account file or GOOGLE_SA_JSON env var)
    highlights = ""
    sa_file = None
    # Look for any service account JSON file in project root
    for f in Path(__file__).parent.glob("*-sa-*.json"):
        sa_file = f
        break
    sa_available = (sa_file and sa_file.exists()) or os.environ.get("GOOGLE_SA_JSON")

    if sa_available:
        print("🧠 Initializing Gemini AI...")
        try:
            sa_path = str(sa_file) if (sa_file and sa_file.exists()) else None
            summarizer = GeminiSummarizer(service_account_file=sa_path)

            # Semantic dedup BEFORE translation (saves API calls)
            print("🔍 Semantic deduplication...")
            categories = await summarizer.semantic_deduplicate(categories)
            total_items = sum(len(items) for items in categories.values())
            print(f"   After dedup: {total_items} items\n")

            # Translate items in each category
            for cat_name, items in categories.items():
                valid_items, _ = await summarizer.process_and_filter_items(items)
                categories[cat_name] = valid_items

            # Regroup using AI's actual category, balance countries, then cap.
            categories = finalize_categories(
                categories,
                max_per_category=max_per_category,
                category_order=category_order,
            )

            # Generate weekly highlights
            print("✨ Generating weekly highlights...")
            highlights = await summarizer.generate_weekly_highlights(
                categories,
                category_names,
            )
            print("   Highlights generated\n")
        except Exception as e:
            print(f"   AI error: {e}\n")
    else:
        print("⚠️  Service account not found (no file or GOOGLE_SA_JSON), skipping AI processing\n")

    # Also enforce final caps if AI was unavailable or failed partway through.
    categories = finalize_categories(
        categories,
        max_per_category=max_per_category,
        category_order=category_order,
    )
    if not categories:
        print("❌ No qualified items remained after processing.")
        record_delivery(
            monitor_receipt,
            "seven-country-daily",
            status="blocked",
            error_code="content_missing",
        )
        write_receipt_atomic(monitor_receipt)
        require_all_required_primary(monitor_receipt, delivery_required)
        return 1

    country_counts: dict[str, int] = {}
    for items in categories.values():
        for item in items:
            country = infer_country(item) or "unassigned"
            country_counts[country] = country_counts.get(country, 0) + 1
    print(f"🌍 Final country coverage: {country_counts}\n")

    # Send email
    to_email = os.environ.get("TO_EMAIL", "")
    if to_email:
        print(f"📧 Sending email to {to_email}...")
    else:
        print("📧 TO_EMAIL not set, skipping email...")

    # Generate PDF for both email and Feishu
    email_sender = EmailSender()
    source_appendix = build_source_appendix(
        config,
        report_days=7,
        max_per_category=max_per_category,
        pre_ai_max_per_category=pre_ai_max_per_category,
    )
    html_content = email_sender.render_email(
        categories,
        category_names,
        highlights,
        date_label=period.zh_label,
        report_title="七国用研洞察周报",
        highlights_title="⚡ 本周要点",
        toc_title="📑 本周目录",
        source_appendix=source_appendix,
    )
    pdf_path = None

    if WEASYPRINT_AVAILABLE:
        pdf_dir = Path(__file__).parent / "output"
        pdf_dir.mkdir(exist_ok=True)
        pdf_path = str(
            pdf_dir / f"Seven_Country_Weekly_Insights_{period.filename_label}.pdf"
        )
        email_sender.generate_pdf(html_content, pdf_path)

    # Send email with PDF attachment
    email_success = False
    if to_email:
        subject = f"🔍 七国用研洞察周报 - {period.start:%m/%d}-{period.end:%m/%d}"
        email_success = email_sender.send(to_email, subject, html_content, pdf_path)

        if email_success:
            print("✅ Email sent successfully!")
        else:
            print("❌ Failed to send email. Check SMTP configuration.")

    # Publish to Feishu (independent of email)
    publishers_config = config.get("publishers", {})
    feishu_config = publishers_config.get("feishu", {})

    if feishu_config.get("enabled", False):
        print("\n🚀 Publishing to Feishu...")
        publisher = FeishuPublisher()
        archive = FeishuArchiveManager(publisher)
        if publisher.is_configured():
            title = feishu_config.get(
                "title_format", "🔍 七国用研洞察周报 - {date}"
            ).format(date=period.iso_range_label)

            # Publish to Feishu Bot (Push)
            bot_config = publishers_config.get("feishu_bot", {})
            if bot_config.get("enabled", False):
                chat_id_str = bot_config.get("chat_id") or os.environ.get("FEISHU_BOT_CHAT_ID")
                if chat_id_str:
                    chat_ids = [cid.strip() for cid in chat_id_str.split(',') if cid.strip()]

                    if chat_ids:
                        first_chat_id = chat_ids[0]
                        doc_url = None

                        # Upload PDF to Feishu (same content as email)
                        if pdf_path and Path(pdf_path).exists():
                            try:
                                doc_url = await archive.upload_pdf(
                                    pdf_path,
                                    title,
                                    first_chat_id,
                                    SIX_COUNTRY,
                                )
                            except FeishuArchiveError as exc:
                                print(
                                    "   ⚠️ Archive upload failed; using the existing "
                                    f"Feishu upload path: {exc}"
                                )
                                doc_url = await publisher.upload_pdf(
                                    pdf_path,
                                    title,
                                    first_chat_id,
                                )
                            if doc_url:
                                print(f"   PDF available at: {doc_url}")
                        else:
                            print("   ⚠️ PDF not available, skipping Feishu upload")

                        print(f"\n🤖 Pushing to {len(chat_ids)} Feishu Bot Group(s)...")
                        for cid in chat_ids:
                            try:
                                send_receipt = await publisher.send_digest_card(
                                    cid,
                                    title,
                                    highlights,
                                    categories,
                                    category_names,
                                    doc_url,
                                    highlights_heading="本周要点",
                                )
                            except FeishuSendError as exc:
                                record_delivery(
                                    monitor_receipt,
                                    "seven-country-daily",
                                    exc.receipt,
                                )
                                write_receipt_atomic(monitor_receipt)
                                raise
                            record_delivery(
                                monitor_receipt,
                                "seven-country-daily",
                                send_receipt,
                            )
                            write_receipt_atomic(monitor_receipt)

                        # Cleanup old documents (older than 180 days)
                        print("\n🧹 Checking for old documents to clean up...")
                        await publisher.cleanup_old_documents()
                    else:
                        print("   ⚠️ Feishu bot enabled but no valid chat IDs found")
                        record_delivery(
                            monitor_receipt,
                            "seven-country-daily",
                            status="not_attempted",
                            error_code="destination_missing",
                        )
                        write_receipt_atomic(monitor_receipt)
                else:
                    print("   ⚠️ Feishu bot enabled but FEISHU_BOT_CHAT_ID not set")
                    record_delivery(
                        monitor_receipt,
                        "seven-country-daily",
                        status="blocked",
                        error_code="destination_missing",
                    )
                    write_receipt_atomic(monitor_receipt)
            else:
                record_delivery(
                    monitor_receipt,
                    "seven-country-daily",
                    status="not_attempted",
                    error_code="delivery_not_attempted",
                )
                write_receipt_atomic(monitor_receipt)
        else:
            print("   ⚠️ Feishu publisher enabled but credentials not found (FEISHU_APP_ID/SECRET)")
            record_delivery(
                monitor_receipt,
                "seven-country-daily",
                status="blocked",
                error_code="credentials_missing",
            )
            write_receipt_atomic(monitor_receipt)
    else:
        record_delivery(
            monitor_receipt,
            "seven-country-daily",
            status="not_attempted",
            error_code="delivery_not_attempted",
        )
        write_receipt_atomic(monitor_receipt)

    require_all_required_primary(monitor_receipt, delivery_required)

    print("\n✅ Weekly seven-country insights digest completed!")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("collect", "publish"),
        default="publish",
        help="Daily collection updates the candidate pool; publish sends the weekly digest.",
    )
    parser.add_argument(
        "--previous-week",
        action="store_true",
        help="Publish the previous Monday–Sunday natural week.",
    )
    parser.add_argument(
        "--store-path",
        type=Path,
        default=SEVEN_COUNTRY_STORE_PATH,
        help="Persistent daily candidate pool JSON path.",
    )
    return parser.parse_args(argv)


def main():
    """Wrapper for async collect/publish entry points."""
    args = parse_args()
    if args.mode == "collect":
        result = collect_daily_candidates(store_path=args.store_path)
    else:
        result = main_async(
            previous_week=args.previous_week,
            store_path=args.store_path,
        )
    sys.exit(asyncio.run(result))


if __name__ == "__main__":
    main()
