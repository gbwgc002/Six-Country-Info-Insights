"""
Gemini-based summarizer for seven-country user research insights.
Uses Google GenAI SDK (Vertex AI) with service account authentication.

Translates, summarises, filters and highlights news from
Russia, India, Indonesia, Nigeria, Kenya, Pakistan, Bangladesh.
"""

import json
import os
import re
import asyncio
from pathlib import Path
from typing import Optional

from google.oauth2 import service_account
from google import genai
from google.genai import types

from collectors.base import NewsItem

# Default service account file path (project root)
_DEFAULT_SA_FILE = ""


def is_english(text: str) -> bool:
    """Check if text is primarily English (non-Chinese)."""
    if not text:
        return False
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    if chinese_chars >= 1:
        if len(text) > 30 and (chinese_chars / len(text)) < 0.05:
            return True
        return False
    return True


def _clean_json_response(text: str) -> str:
    """Clean Gemini JSON response (strip markdown code blocks)."""
    text = text.strip()
    if text.startswith("```json"):
        text = text[7:]
    if text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


# Target countries for filtering
TARGET_COUNTRIES = [
    "Russia", "India", "Indonesia", "Nigeria", "Kenya", "Pakistan", "Bangladesh",
    "Russian", "Indian", "Indonesian", "Nigerian", "Kenyan", "Pakistani", "Bangladeshi",
    "Moscow", "Delhi", "Mumbai", "Jakarta", "Lagos", "Abuja", "Nairobi",
    "Karachi", "Islamabad", "Lahore", "Kolkata", "Chennai", "Bangalore",
    "Hyderabad", "Surabaya", "Bandung", "Kano", "Mombasa", "Peshawar",
    "Dhaka", "Chattogram", "Chittagong",
    "Africa", "African", "South Asia", "Southeast Asia",
]

VALID_COUNTRY_CODES = {
    "russia", "india", "indonesia", "nigeria", "kenya", "pakistan",
    "bangladesh", "multi"
}
VALID_CATEGORIES = {
    "macro_infra",
    "commerce_economy",
    "digital_ecosystem",
    "pop_culture",
    "mobile_market",
    "country_news",
}


class GeminiSummarizer:
    """Use Gemini (Vertex AI) to summarize, translate and highlight insights."""

    # Default model. Gemini Helium (official ID: gemini-helium, no "4" prefix)
    # is Google's GA successor to gemini-4-hydrogen on Vertex AI (global / us).
    # Override via GEMINI_MODEL without code changes when future models land.
    DEFAULT_MODEL = "gemini-helium"
    # Tiered thinking levels for Gemini Helium / Gemini 4 models:
    # - MEDIUM for bulk per-item translation, screening, and deduplication
    # - XHIGH for weekly highlights and final editorial digest synthesis
    DEFAULT_THINKING_LEVEL = "MEDIUM"
    DEFAULT_SYNTHESIS_THINKING_LEVEL = "XHIGH"
    # On Gemini Helium / Gemini 4 models, max_output_tokens covers BOTH thinking
    # and final output tokens. Keep the 65,536 single-request ceiling to avoid truncation.
    DEFAULT_MAX_OUTPUT_TOKENS = 65536
    VALID_THINKING_LEVELS = frozenset({"LOW", "MEDIUM", "HIGH", "XHIGH"})
    HELIUM_THINKING_LEVELS = frozenset({"MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"})
    _THINKING_LEVEL_MODEL_PREFIXES = ("gemini-4", "gemini-helium")

    @classmethod
    def _uses_thinking_level_api(cls, model_name: str) -> bool:
        normalized = (model_name or "").strip().lower()
        return normalized.startswith(cls._THINKING_LEVEL_MODEL_PREFIXES)

    @staticmethod
    def _supports_minimal_thinking(model_name: str) -> bool:
        return (model_name or "").strip().lower().startswith("gemini-helium")

    @classmethod
    def _normalize_thinking_level(
        cls,
        value: Optional[str],
        fallback: str,
        *,
        model_name: Optional[str] = None,
    ) -> str:
        raw = (value or "").strip().upper()
        if not raw:
            return fallback
        effective_model = model_name if model_name is not None else cls.DEFAULT_MODEL
        valid_levels = (
            cls.HELIUM_THINKING_LEVELS
            if cls._supports_minimal_thinking(effective_model)
            else cls.VALID_THINKING_LEVELS
        )
        if raw not in valid_levels:
            allowed = ", ".join(sorted(valid_levels))
            raise ValueError(
                f"Invalid Gemini thinking level {value!r} for model "
                f"{effective_model!r}; expected one of: {allowed}"
            )
        return raw

    @staticmethod
    def _extract_response_text(response) -> str:
        """Join non-thought text parts from the first candidate."""
        if not response or not response.candidates:
            raise RuntimeError("Gemini returned no valid response")
        candidate = response.candidates[0]
        if not candidate.content or not candidate.content.parts:
            return ""
        return "".join(
            part.text
            for part in candidate.content.parts
            if getattr(part, "text", None) is not None
            and not getattr(part, "thought", False)
        ).strip()

    def _build_generation_config(
        self,
        *,
        json_mode: bool = False,
        temperature: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
        thinking_level: Optional[str] = None,
    ) -> types.GenerateContentConfig:
        model_name = getattr(self, "model_name", self.DEFAULT_MODEL)
        default_level = getattr(self, "thinking_level", self.DEFAULT_THINKING_LEVEL)
        if self._uses_thinking_level_api(model_name):
            level = self._normalize_thinking_level(
                thinking_level,
                default_level,
                model_name=model_name,
            )
            output_limit = max(
                int(max_output_tokens or 0),
                self.DEFAULT_MAX_OUTPUT_TOKENS,
            )
            # Gemini Helium / Gemini 4 ignore in-range temperature and reject
            # out-of-range values with HTTP 400; omit it per the official guide.
            config = types.GenerateContentConfig(
                max_output_tokens=output_limit,
                thinking_config=types.ThinkingConfig(thinking_level=level),
            )
        else:
            kwargs: dict = {
                "max_output_tokens": max_output_tokens or 4096,
            }
            if temperature is not None:
                kwargs["temperature"] = temperature
            config = types.GenerateContentConfig(**kwargs)
        if json_mode:
            config.response_mime_type = "application/json"
        return config

    def __init__(
        self,
        service_account_file: Optional[str] = None,
        model: Optional[str] = None,
        project: str = "",  # Set your Google Cloud project ID
        location: str = "global",
        thinking_level: Optional[str] = None,
        synthesis_thinking_level: Optional[str] = None,
    ):
        # Resolve model: explicit arg > GEMINI_MODEL env var > default
        model = model or os.environ.get("GEMINI_MODEL") or self.DEFAULT_MODEL

        # Resolve tiered thinking levels for Gemini Helium / Gemini 4 models
        self.thinking_level = self._normalize_thinking_level(
            thinking_level or os.environ.get("GEMINI_THINKING_LEVEL"),
            self.DEFAULT_THINKING_LEVEL,
            model_name=model,
        )
        self.synthesis_thinking_level = self._normalize_thinking_level(
            synthesis_thinking_level or os.environ.get("GEMINI_SYNTHESIS_THINKING_LEVEL"),
            self.DEFAULT_SYNTHESIS_THINKING_LEVEL,
            model_name=model,
        )

        # Resolve location: env var override > default ("global")
        location = os.environ.get("GOOGLE_CLOUD_LOCATION", location)

        # Resolve project from env or default
        project = os.environ.get("GOOGLE_CLOUD_PROJECT", project)
        if not project:
            raise ValueError(
                "Google Cloud project ID not set. "
                "Set GOOGLE_CLOUD_PROJECT env var or pass project= parameter."
            )

        sa_file = service_account_file or os.environ.get("GOOGLE_SA_FILE", _DEFAULT_SA_FILE)

        # Support injecting JSON content via env (for CI/CD)
        sa_json_content = os.environ.get("GOOGLE_SA_JSON")
        if sa_json_content and (not sa_file or not Path(sa_file).exists()):
            import tempfile
            tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
            tmp.write(sa_json_content)
            tmp.close()
            sa_file = tmp.name

        if not sa_file or not Path(sa_file).exists():
            raise FileNotFoundError(
                f"Service account file not found: {sa_file}\n"
                "Set GOOGLE_SA_FILE or GOOGLE_SA_JSON env var, "
                "or place the JSON file in project root."
            )

        credentials = service_account.Credentials.from_service_account_file(
            sa_file,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        self.client = genai.Client(
            vertexai=True,
            project=project,
            location=location,
            credentials=credentials,
        )
        self.model_name = model
        self.semaphore = asyncio.Semaphore(5)
        # Track whether we've already warned about a retired/unavailable model
        # so the log isn't flooded across dozens of concurrent calls.
        self._model_error_logged = False
        thinking_info = (
            f", thinking={self.thinking_level}/{self.synthesis_thinking_level}"
            if self._uses_thinking_level_api(self.model_name)
            else ""
        )
        print(
            f"   🧠 Gemini model: {self.model_name} "
            f"(project={project}, location={location}{thinking_info})"
        )

    # ──────────────────────────────────────────────
    #  Low-level call
    # ──────────────────────────────────────────────

    async def _call(
        self,
        prompt: str,
        *,
        json_mode: bool = False,
        thinking_level: Optional[str] = None,
    ) -> str:
        """Unified Gemini call, returns plain text."""
        config = self._build_generation_config(
            json_mode=json_mode,
            temperature=0.2,
            max_output_tokens=4096,
            thinking_level=thinking_level,
        )

        async with self.semaphore:
            try:
                response = await self.client.aio.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=config,
                )
            except Exception as e:
                # Make a retired / unavailable model obvious in the logs.
                msg = str(e)
                if not self._model_error_logged and (
                    "404" in msg or "NOT_FOUND" in msg or "not found" in msg.lower()
                    or "was not found" in msg.lower() or "deprecat" in msg.lower()
                    or "retired" in msg.lower()
                ):
                    self._model_error_logged = True
                    print(
                        f"   ❌ Gemini model '{self.model_name}' appears unavailable "
                        f"(retired/404). Set the GEMINI_MODEL env var to a current "
                        f"model (e.g. gemini-helium). Error: {msg[:200]}"
                    )
                raise

        return self._extract_response_text(response)

    # ──────────────────────────────────────────────
    #  Translation
    # ──────────────────────────────────────────────

    async def translate_to_chinese(self, text: str) -> str:
        """Translate text to Simplified Chinese."""
        if not text or len(text) < 2:
            return text or ""

        prompt = f"""Translate the following text into Simplified Chinese (简体中文).

Original Text:
"{text}"

Task Instructions:
1. Translate into natural-sounding Simplified Chinese.
2. Keep proper nouns, brand names and technical terms in their original language (e.g., M-Pesa, Flutterwave, Jumia, TikTok, Google Play, UPI).
3. Keep country and city names in Chinese (e.g., 尼日利亚, 肯尼亚, 印度, 印尼, 巴基斯坦, 孟加拉). For Russia, ALWAYS write EE1 and NEVER write the Chinese label 俄罗斯.
4. Return ONLY the translated Chinese string — no quotes, no explanations.
"""
        try:
            result = await self._call(prompt)
            if (result.startswith('"') and result.endswith('"')) or \
               (result.startswith("'") and result.endswith("'")):
                result = result[1:-1].strip()
            return result
        except Exception as e:
            print(f"Translation error: {e}")
            return text

    # ──────────────────────────────────────────────
    #  Core: Classify + Summarize + Translate + Content filter
    # ──────────────────────────────────────────────

    async def summarize_and_translate(self, item: NewsItem) -> tuple[str, str, bool]:
        """Generate summary and translate. Returns (title, summary, is_translated)."""
        title = item.title
        summary = item.summary or ""
        is_translated = False

        raw_content = item.content if item.content and len(item.content) > len(item.summary or "") else (item.summary or "")

        # Content quality threshold: discard items shorter than 80 chars
        if len(raw_content.strip()) < 80:
            print(f"   🗑️ Content too short, discarding: {item.title[:40]}")
            return item.title, "IRRELEVANT", False

        if len(raw_content) > 10000:
            raw_content = raw_content[:10000] + "..."

        prompt = f"""You are a professional bilingual analyst specialising in user-research insights for emerging markets.
Your job is to evaluate news from seven target countries: Russia, India, Indonesia, Nigeria, Kenya, Pakistan, Bangladesh.

Title: {item.title}
Source: {item.source}
Content: {raw_content.strip()}

═══ TASK ═══

1. **CONTENT SAFETY CHECK** (mandatory first step):
   Return is_relevant=false immediately if the content contains:
   - Sexually explicit or pornographic material
   - Graphic violence or gore
   - Extreme political propaganda or hate speech
   - Terrorism promotion
   - Content that is purely about domestic politics with no relevance to market/consumer/tech insights

2. **RELEVANCE CHECK** — Is this news genuinely useful for "Mobile UX & Product Desktop Research" (移动端用研与产品洞察)?
   Your goal is to find insights that could inspire new smartphone OS features, hardware designs, app localizations, or digital marketing strategies.

   Return is_relevant=true ONLY IF the news significantly relates to ANY of these dimensions for the target countries (Pakistan, Russia, India, Indonesia, Nigeria, Kenya, Bangladesh):

   - 🏛️ Macro & Digital Survival: government tech/app regulations, data privacy laws, telecom pricing/5G, severe power grid instability, or crisis events that change how people use mobile devices.
   - 💰 Tech-Driven Commerce: inflation driving new digital behavior (e.g., micro-loans, BNPL), local e-commerce shifts, mobile money adoption, or digital tools for local merchants/gig workers.
   - 🚀 Digital Ecosystem & Tools: local startup funding, breakout apps/widgets, Google Play/App Store dynamics, super apps, or shifts in local digital productivity.
   - 🎭 Digital Lifestyle & Subcultures: Gen Z digital behavior, online gaming/fandom communities, shifts in social media *usage* (not just the content), or cultural events that influence digital aesthetics and localized campaigns.
   - 📱 Mobile Market & Hardware: smartphone launches, market share, brand dynamics (Transsion/Tecno/Infinix/itel, Samsung, Xiaomi, OPPO, vivo, realme), or hardware supply chain news.

   🚫 EXCLUSION RULES (Return is_relevant=false IMMEDIATELY if the news is about):
   1. Celebrity gossip, entertainment industry drama, or influencer feuds (e.g., comedians arguing, movie reviews).
   2. Routine local crime, standard political bickering, or generic sports match results.
   3. Broad macro-economics or societal news that has ZERO clear connection to digital consumption, tech habits, or mobile phone usage.

   Return is_relevant=false if it hits any exclusion rules OR if the relevance to mobile/digital UX is too weak.

3. **BILINGUAL TITLE REWRITE** — Write informative Chinese and English headlines:
   - The Chinese title MUST be in Simplified Chinese (简体中文)
   - Prefix both titles with the country flag emoji: 🇷🇺🇮🇳🇮🇩🇳🇬🇰🇪🇵🇰🇧🇩 (or 🌍 for multi-country)
   - Be SPECIFIC: WHO did WHAT in WHERE
   - Keep brand names / proper nouns in original language
   - Target: 20-40 characters
   - For Russia, write EE1 and never use the Chinese label 俄罗斯
   - The English title must be natural professional English, not a transliteration

4. **BILINGUAL SUMMARY** — Write matching Chinese and English summaries:
   - Chinese: 60-120 Chinese characters; English: 55-100 words
   - Both must cover what happened, key details, and **why it matters for user research / product insights**
   - Lead with the core fact — no vague openers
   - Professional, factual tone

5. **COUNTRY CLASSIFICATION** — Assign exactly one value:
   - russia, india, indonesia, nigeria, kenya, pakistan, bangladesh
   - Use multi only when the same event materially covers multiple target countries.

6. **CATEGORY CLASSIFICATION** — Reclassify by the article's actual insight value, not by the feed it came from. Assign exactly one value:
   - macro_infra: regulation, connectivity, network, electricity, crisis infrastructure
   - commerce_economy: payments, fintech adoption, e-commerce, purchasing power, consumer prices
   - digital_ecosystem: apps, startups, platform rules, digital services, productivity tools
   - pop_culture: digital behaviour, social-media usage, gaming/fandom, Gen Z subcultures
   - mobile_market: handsets, brands, shipments, pricing, retail channels, components
   - country_news: only for relevant cross-domain news that cannot fit the five categories above

7. **IMPORTANCE SCORE** — Integer from 1 to 5 for mobile UX/product research actionability.

Return ONLY a valid JSON object:
{{
    "is_relevant": true or false,
    "title_zh": "Chinese headline with country flag",
    "title_en": "English headline with country flag",
    "summary_zh": "Chinese summary",
    "summary_en": "English summary",
    "country": "india",
    "category": "commerce_economy",
    "importance_score": 4
}}
"""

        try:
            text_response = _clean_json_response(await self._call(prompt, json_mode=True))

            try:
                data = json.loads(text_response)

                if not data.get("is_relevant", True):
                    return item.title, "IRRELEVANT", False

                country = str(data.get("country", "")).strip().lower()
                if country in VALID_COUNTRY_CODES:
                    item.country = country

                category = str(data.get("category", "")).strip().lower()
                if category in VALID_CATEGORIES:
                    item.category = category

                try:
                    importance = float(data.get("importance_score", 0.0))
                    item.relevance_score = min(5.0, max(0.0, importance))
                except (TypeError, ValueError):
                    item.relevance_score = 0.0

                json_title = (
                    data.get("title_zh", "") or data.get("title", "")
                ).strip()
                title = json_title if json_title else item.title

                summary = (
                    data.get("summary_zh", "") or data.get("summary", "")
                ).strip()
                item.title_en = data.get("title_en", "").strip() or item.title
                item.summary_en = (
                    data.get("summary_en", "").strip()
                    or item.summary
                    or ""
                )
                is_translated = is_english(item.title)

                title = re.sub(r'^AI[:：]\s*(YES|NO|Related).*?[:：]\s*', '', title, flags=re.IGNORECASE).strip()

                if not summary or len(summary.strip()) < 5:
                    if title:
                        summary = f"{title}（点击查看详情）"
                    else:
                        summary = "暂无详细摘要，请点击标题查看原文。"

                # Force translate if still English
                if is_english(summary) and len(summary) > 10:
                    try:
                        summary = await self.translate_to_chinese(summary)
                    except Exception:
                        pass

                if is_english(title) and len(title) >= 3:
                    try:
                        translated_title = await self.translate_to_chinese(title)
                        if translated_title and not is_english(translated_title):
                            title = translated_title
                    except Exception as e:
                        print(f"   Title translation failed: {e}")

                return title, summary, is_translated

            except json.JSONDecodeError:
                print(f"JSON Parse Error for '{item.title}': {text_response[:50]}...")
                return item.title, "Summary generation failed (JSON Error)", False

        except Exception as e:
            print(f"Translate & summarize error for '{item.title[:20]}...': {e}")
            if is_english(item.title):
                try:
                    translated = await self.translate_to_chinese(item.title)
                    if translated and not is_english(translated):
                        title = translated
                        is_translated = True
                except Exception:
                    pass
            if item.summary and is_english(item.summary):
                try:
                    summary = await self.translate_to_chinese(item.summary)
                except Exception:
                    summary = item.summary
            else:
                summary = item.summary or ""

        item.title_en = item.title_en or item.title
        item.summary_en = item.summary_en or item.summary or ""

        if summary and len(summary) > 300:
            summary = summary[:297] + "..."

        return title, summary, is_translated

    # ──────────────────────────────────────────────
    #  Highlights (daily / weekly)
    # ──────────────────────────────────────────────

    async def generate_weekly_highlights(
        self,
        items_by_category: dict[str, list[NewsItem]],
        category_names: dict[str, str],
    ) -> str:
        """Generate weekly seven-country highlights with HTML formatting."""
        return await self.generate_daily_highlights(
            items_by_category,
            category_names,
            weekly=True,
        )

    async def generate_daily_highlights(
        self,
        items_by_category: dict[str, list[NewsItem]],
        category_names: dict[str, str],
        *,
        weekly: bool = False,
    ) -> str:
        """Generate daily or weekly highlights with HTML formatting."""

        content_parts = []
        for category, items in items_by_category.items():
            cat_name = category_names.get(category, category)
            content_parts.append(f"\n## {cat_name}")
            for item in items[:5]:
                content_parts.append(f"- {item.title} ({item.source})")

        all_content = "\n".join(content_parts)
        cadence_prompt = (
            "select the top 3 most important weekly insights for product teams and user researchers from this week's news list."
            if weekly
            else "select the top 3 most important insights for product teams and user researchers today."
        )
        fallback_message = (
            "本周七国洞察收集完成，请查看下方详情。"
            if weekly
            else "今日七国洞察收集完成，请查看下方详情。"
        )

        prompt = f"""You are a senior user-research analyst covering seven emerging markets: Russia, India, Indonesia, Nigeria, Kenya, Pakistan, Bangladesh.

Based on the following news list, {cadence_prompt}

News List:
{all_content}

Task Instructions:
1. Select exactly 3 items that are most actionable for product/UX teams building for these markets.
2. Prioritise: infrastructure changes that affect device usage, consumer behaviour shifts, breakout apps or services, and cultural moments that reveal user needs.
3. When quality allows, cover at least 2 different target countries; do not select three near-duplicate India/Africa/global stories.
4. Write each highlight as a complete sentence in Simplified Chinese (简体中文).
5. Each highlight should explain WHY it matters for user research, not just WHAT happened.
6. For Russia, write EE1 and never use the Chinese label 俄罗斯.

Return ONLY a valid JSON object:
{{
    "highlights": [
        "First insight in Chinese — what happened and why it matters.",
        "Second insight in Chinese.",
        "Third insight in Chinese."
    ]
}}
"""

        try:
            text_response = _clean_json_response(
                await self._call(
                    prompt,
                    json_mode=True,
                    thinking_level=getattr(
                        self,
                        "synthesis_thinking_level",
                        self.DEFAULT_SYNTHESIS_THINKING_LEVEL,
                    ),
                )
            )

            try:
                data = json.loads(text_response)
                highlights_list = data.get("highlights", [])

                html_parts = []
                for i, highlight in enumerate(highlights_list, 1):
                    clean_highlight = re.sub(r'^(AI[:：]\s*(YES|NO|Related)|Title:|Summary:).*?[:：]\s*', '', highlight, flags=re.IGNORECASE).strip()
                    if clean_highlight:
                        html_parts.append(
                            f'<div class="highlight-item">'
                            f'<span class="highlight-number">{i}</span>'
                            f'<span class="highlight-text">{clean_highlight}</span>'
                            f'</div>'
                        )

                if html_parts:
                    return '\n'.join(html_parts)

            except json.JSONDecodeError:
                print(f"JSON Parse Error for highlights: {text_response[:50]}...")
                return self._format_highlights_html(text_response)

            return fallback_message

        except Exception as e:
            print(f"Highlights error: {e}")
            return fallback_message

    async def generate_country_highlights(
        self,
        items_by_category: dict[str, list[NewsItem]],
        category_names: dict[str, str],
        country_name_zh: str,
        country_name_en: str,
    ) -> str:
        """Generate matching Chinese-English highlights for one country report."""
        content_parts = []
        for category, items in items_by_category.items():
            content_parts.append(f"\n## {category_names.get(category, category)}")
            for item in items[:5]:
                content_parts.append(
                    f"- ZH: {item.title}; EN: {item.title_en or item.title} "
                    f"({item.source})"
                )

        news_list = "\n".join(content_parts)
        prompt = f"""You are a senior bilingual user-research analyst covering {country_name_en}.

Based on the following qualified news list, select the three most actionable weekly insights for mobile product and UX teams.

News List:
{news_list}

Instructions:
1. Select exactly three distinct insights when the material supports it.
2. Explain what happened and why it matters for user research or product decisions.
3. Return matching Simplified Chinese and professional English versions.
4. Mention the market as {country_name_zh} in Chinese and {country_name_en} in English.

Return ONLY valid JSON:
{{
  "highlights": [
    {{"zh": "中文核心判断", "en": "English core judgment"}},
    {{"zh": "中文核心判断", "en": "English core judgment"}},
    {{"zh": "中文核心判断", "en": "English core judgment"}}
  ]
}}
"""
        try:
            data = json.loads(
                _clean_json_response(
                    await self._call(
                        prompt,
                        json_mode=True,
                        thinking_level=getattr(
                            self,
                            "synthesis_thinking_level",
                            self.DEFAULT_SYNTHESIS_THINKING_LEVEL,
                        ),
                    )
                )
            )
            html_parts = []
            for index, highlight in enumerate(data.get("highlights", []), 1):
                zh = str(highlight.get("zh", "")).strip()
                en = str(highlight.get("en", "")).strip()
                if not zh and not en:
                    continue
                html_parts.append(
                    '<div class="highlight-item bilingual-highlight">'
                    f'<span class="highlight-number">{index}</span>'
                    '<span class="highlight-text">'
                    f'<span class="highlight-zh">{zh}</span>'
                    f'<span class="highlight-en">{en}</span>'
                    '</span></div>'
                )
            if html_parts:
                return "\n".join(html_parts)
        except Exception as exc:
            print(f"Country highlights error: {exc}")

        return (
            '<div class="highlight-item bilingual-highlight">'
            '<span class="highlight-text">'
            f'<span class="highlight-zh">本周{country_name_zh}洞察已整理，请查看下方详情。</span>'
            f'<span class="highlight-en">This week\'s {country_name_en} insights are summarized below.</span>'
            '</span></div>'
        )

    def _format_highlights_html(self, text: str) -> str:
        """Convert highlight text to HTML format."""
        html_parts = []

        pattern_num = r'(\d+)[.、．]\s*'
        parts_num = re.split(pattern_num, text)

        if len(parts_num) > 1:
            i = 1
            while i < len(parts_num):
                if parts_num[i].isdigit():
                    number = parts_num[i]
                    content = parts_num[i + 1].strip() if i + 1 < len(parts_num) else ""
                    if content:
                        html_parts.append(
                            f'<div class="highlight-item">'
                            f'<span class="highlight-number">{number}</span>'
                            f'<span class="highlight-text">{content}</span>'
                            f'</div>'
                        )
                    i += 2
                else:
                    i += 1
        else:
            lines = text.split('\n')
            counter = 1
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                clean_line = re.sub(r'^[-*•]\s*', '', line)
                if clean_line:
                    html_parts.append(
                        f'<div class="highlight-item">'
                        f'<span class="highlight-number">{counter}</span>'
                        f'<span class="highlight-text">{clean_line}</span>'
                        f'</div>'
                    )
                    counter += 1

        if html_parts:
            return '\n'.join(html_parts)
        else:
            return f'<div class="highlight-item"><span class="highlight-text">{text}</span></div>'

    # ──────────────────────────────────────────────
    #  Batch processing
    # ──────────────────────────────────────────────

    async def process_and_filter_items(
        self,
        items: list[NewsItem],
        max_items: int = 30,
    ) -> tuple[list[NewsItem], int]:
        """Process items with translation, filter irrelevant content.
        Returns (valid_items, translated_count)."""
        print(f"🌐 Translating {len(items)} items...")

        tasks = []
        for item in items:
            tasks.append(self.summarize_and_translate(item))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        valid_items = []
        translated_count = 0

        for i, result in enumerate(results):
            item = items[i]

            if isinstance(result, Exception):
                print(f"   Translation error for '{item.title[:30]}...': {result}")
                valid_items.append(item)
                continue

            title, summary, is_translated = result

            if summary and "IRRELEVANT" in summary:
                print(f"   🚫 Skipping irrelevant item: {item.title}")
                continue

            if not title or not title.strip() or not summary or len(summary.strip()) < 5:
                print(f"   🚫 Skipping item with missing title/summary: {item.title[:30]}")
                continue

            item.title = title
            item.summary = summary
            item.is_translated = is_translated
            if is_translated:
                translated_count += 1

            valid_items.append(item)

        print(f"   Translated {translated_count} items (Filtered {len(items) - len(valid_items)} irrelevant)\n")
        return valid_items, translated_count

    # ──────────────────────────────────────────────
    #  Semantic deduplication
    # ──────────────────────────────────────────────

    async def semantic_deduplicate(
        self,
        categories: dict[str, list['NewsItem']],
    ) -> dict[str, list['NewsItem']]:
        """Use Gemini to identify cross-source duplicate stories."""

        all_items: list[tuple[str, 'NewsItem']] = []
        for cat, items in categories.items():
            for item in items:
                all_items.append((cat, item))

        if len(all_items) <= 1:
            return categories

        titles_text = "\n".join(
            f"{i}: {item.title} [{item.source}]"
            for i, (_, item) in enumerate(all_items)
        )

        prompt = f"""You are a professional news editor. Group the following headlines into identical topics/events.

News Headlines:
{titles_text}

Task Instructions:
1. Identify groups of headlines reporting on the EXACT SAME specific event.
2. Only group if they are clearly about the same release, event, or announcement.
3. If no identical events exist, return an empty array.

Return ONLY a valid JSON object:
{{
    "groups": [[0, 3, 7], [2, 5]]
}}
Each sub-array contains index numbers of news items about the same event.
"""

        try:
            text_response = _clean_json_response(await self._call(prompt, json_mode=True))

            data = json.loads(text_response)
            groups = data.get("groups", [])

            if not groups:
                return categories

            indices_to_remove: set[int] = set()
            for group in groups:
                if len(group) < 2:
                    continue
                best_idx = max(
                    group,
                    key=lambda idx: len((all_items[idx][1].content or "") + (all_items[idx][1].summary or ""))
                    if 0 <= idx < len(all_items) else 0,
                )
                for idx in group:
                    if idx != best_idx and 0 <= idx < len(all_items):
                        removed = all_items[idx][1]
                        kept = all_items[best_idx][1]
                        print(f"   🔗 Dedup: removed「{removed.title[:30]}」({removed.source}), kept「{kept.title[:30]}」({kept.source})")
                        indices_to_remove.add(idx)

            new_categories: dict[str, list['NewsItem']] = {cat: [] for cat in categories}
            for i, (cat, item) in enumerate(all_items):
                if i not in indices_to_remove:
                    new_categories[cat].append(item)

            new_categories = {cat: items for cat, items in new_categories.items() if items}

            removed_count = len(indices_to_remove)
            if removed_count:
                print(f"   ✅ Semantic dedup done: removed {removed_count} duplicates")

            return new_categories

        except Exception as e:
            print(f"   ⚠️ Semantic dedup failed (keeping all): {e}")
            return categories

    async def batch_summarize(
        self,
        items: list[NewsItem],
        max_items: int = 20
    ) -> list[NewsItem]:
        """Batch summarize multiple items."""
        valid, _ = await self.process_and_filter_items(items, max_items)
        return valid
