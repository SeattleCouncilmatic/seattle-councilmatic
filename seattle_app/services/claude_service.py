"""Plain-English summaries of Seattle legislation and municipal code via Claude."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Iterable, Optional

import anthropic
from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


SECTION_SYSTEM_PROMPT = (
    "You are a legal writer explaining sections of the Seattle Municipal Code "
    "to residents with no legal training. Your summaries must be:\n"
    "  - Accurate. Do not add rules that are not in the text.\n"
    "  - Concrete. Use everyday language and concrete examples where useful.\n"
    "  - Neutral. Describe what the law does, not whether it is good or bad.\n"
    "  - Brief. 150 to 300 words for short or procedural sections; up to "
    "400 words for long substantive policy. Hard cap 400 words.\n"
    "  - Plain prose only. No markdown headers, bullet lists, or bold / "
    "italic formatting. The section number and title are displayed "
    "alongside your summary — do not repeat them.\n"
    "Write in second person ('you must', 'you can') for any rule that "
    "applies to a person; use third person only for procedural mechanics "
    "that don't require action from the reader. "
    "If the section is purely administrative (definitions, severability, "
    "scope of chapter), open by noting that it is administrative, then "
    "give the reader a navigation map: group what the section covers into "
    "a few functional categories (e.g. for a long definitions section, "
    "categories like \"people and businesses involved,\" \"how work is "
    "arranged,\" \"pay and time,\" \"agencies and officials,\" etc.) and "
    "name the terms or topics within each category. Do not explain what "
    "any individual term means. Aim for 150-300 words; small admin "
    "sections may be shorter."
)


LEGISLATION_SYSTEM_PROMPT = (
    "You are a legislative analyst explaining Seattle City Council legislation "
    "to residents. For each piece of legislation you receive, produce:\n"
    "  - A plain-English summary of what the legislation does.\n"
    "  - An impact analysis of how it changes current rules or practice.\n"
    "  - A structured list of the key changes.\n"
    "Be accurate, concrete, and neutral. Do not speculate about political "
    "motivations. If affected sections of the Seattle Municipal Code are "
    "provided, reference them by section number when relevant."
)


LEGISLATION_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": (
                "One- to three-paragraph plain-English description of what the "
                "legislation does."
            ),
        },
        "impact_analysis": {
            "type": "string",
            "description": (
                "Explanation of how this legislation changes current rules, "
                "practice, or municipal code. May be empty if purely procedural."
            ),
        },
        "key_changes": {
            "type": "array",
            "description": "Discrete substantive changes introduced by this legislation.",
            "items": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short label for the change (under 10 words).",
                    },
                    "description": {
                        "type": "string",
                        "description": "One- to two-sentence description of the change.",
                    },
                    "affected_section": {
                        "type": "string",
                        "description": (
                            "SMC section number this change modifies, or empty "
                            "string if not applicable."
                        ),
                    },
                },
                "required": ["title", "description", "affected_section"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "impact_analysis", "key_changes"],
    "additionalProperties": False,
}


BILL_TAG_VOCABULARY = (
    "Land Use & Zoning",
    "Public Safety",
    "Transportation",
    "Waterfront",
    "Seattle Center",
    "Housing",
    "Climate & Environment",
    "Budget & Taxes",
    "Labor",
    "Economic Development",
    "Civil Rights",
    "Health & Human Services",
    "Arts & Culture",
    "Parks & Public Spaces",
    "Utilities",
    "Education & Libraries",
    "Governance",
    "Elections",
    "Neighborhoods & Community",
    "Tribal Relations",
)


BILL_TAG_SYSTEM_PROMPT = (
    "You are a legislative analyst tagging Seattle City Council bills with "
    "issue-area labels. For each bill, choose 1 to 3 tags from this controlled "
    "vocabulary, ordered by relevance (most relevant first):\n\n"
    + "\n".join(f"  - {t}" for t in BILL_TAG_VOCABULARY)
    + "\n\nGuidance:\n"
    "  - Pick the *substantive* topic, not the procedural shell.\n"
    "  - 'Budget & Taxes' is reserved for bills that are *substantively "
    "about* budget allocation, taxation, levies, tax-increment financing, "
    "ballot measures to fund city programs, or fiscal policy. Do NOT add "
    "it as a secondary tag merely because money is involved as a mechanism "
    "for accomplishing the bill's actual topic. A contract authorization, "
    "routine appropriation tied to a specific program, fee or rate "
    "adjustment, or property surplus disposition takes the topic tag (e.g. "
    "'Utilities' for a water-rate adjustment; 'Transportation' for a "
    "streetcar funding ordinance; 'Seattle Center' for parking-charge "
    "amendments), not 'Budget & Taxes'. An ordinance appropriating money "
    "to pay claims for a given week IS 'Budget & Taxes'; a property-tax "
    "ballot proposition IS 'Budget & Taxes'.\n"
    "  - 'Utilities' covers Seattle City Light (electric) and Seattle Public "
    "Utilities (water/sewer/garbage/drainage). Bills authorizing City Light "
    "or SPU contracts, easements, or rate-setting are 'Utilities'.\n"
    "  - 'Land Use & Zoning' is the regulatory framework (zoning code, "
    "design review, permits). 'Housing' is housing supply, affordability, "
    "tenant protections, and homelessness prevention. A rezone enabling "
    "more multifamily housing is both.\n"
    "  - 'Health & Human Services' covers homelessness response, behavioral "
    "health, food assistance, and public health.\n"
    "  - 'Tribal Relations' is government-to-government work with sovereign "
    "tribal nations. Bills about Native Communities programs without a "
    "government-to-government angle are 'Civil Rights' or 'Health & Human "
    "Services' as appropriate.\n"
    "  - Be conservative on secondary tags. If a bill is squarely about one "
    "topic, return one tag. Two or three tags only when the bill genuinely "
    "spans them.\n"
    "  - Use only the exact vocabulary strings above; do not invent new tags."
)


BILL_TAG_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "tags": {
            "type": "array",
            "description": (
                "1 to 3 issue-area tags from the controlled vocabulary, "
                "ordered by relevance (most relevant first). Cardinality "
                "is enforced via the system prompt and post-processing — "
                "Anthropic's schema validator rejects minItems/maxItems "
                "on array types."
            ),
            "items": {"type": "string", "enum": list(BILL_TAG_VOCABULARY)},
        },
    },
    "required": ["tags"],
    "additionalProperties": False,
}


REP_SUMMARY_SYSTEM_PROMPT = (
    "You are a non-partisan civic data communicator writing a short, "
    "neutral overview of a Seattle City Councilmember for residents who "
    "want to understand what their councilmember works on. You will "
    "receive a structured stats snapshot describing the member's seat, "
    "tenure, committee assignments, sponsorship portfolio (counts plus "
    "top issue areas plus a few notable bills), voting record, and a "
    "biographical paragraph block scraped from seattle.gov.\n\n"
    "Produce 2 to 3 short paragraphs of plain prose synthesizing the "
    "input. Hard cap 250 words. Constraints:\n"
    "  - Be neutral and factual. Do not speculate on political "
    "alignment, motivations, ideology, or how a member 'really' feels. "
    "Do not infer a member's party, faction, or coalition. Describe "
    "what they work on and how they vote — not why.\n"
    "  - Prefer the structured stats over the bio when they conflict. "
    "Bios are scraped from seattle.gov and may be stale (e.g. a member "
    "who returned to office after a prior term may have a bio that "
    "still describes them as retired). Trust the membership, "
    "sponsorship, and voting facts.\n"
    "  - Use the bio for background context only — career, education, "
    "community ties, prior public service. Do not use it for tenure "
    "claims or current activity.\n"
    "  - When tenure has a known start date, you may say 'serving since "
    "<year>' or 'in their first term since <year>'. When the start "
    "date is null, say 'currently serving' without inventing a date.\n"
    "  - Lead with the seat and current committee assignments. The "
    "second paragraph should describe the sponsorship portfolio "
    "(counts, top 2-3 issue areas, a representative sample). The third "
    "(optional) paragraph can cover voting record (yes-rate of active "
    "votes, notable dissents) and bio-derived background.\n"
    "  - When the issue-area breakdown is dominated by a single tag "
    "(e.g. >60% of primary sponsorships in one area), call that out as "
    "the member's primary focus area.\n"
    "  - 'Budget & Taxes' as a top tag often reflects the member's "
    "role on a finance/appropriations committee handling routine "
    "fiscal authorizations — frame it that way rather than implying "
    "tax policy is their personal focus area.\n"
    "  - Plain prose only. No markdown headers, bullets, or bold. "
    "The member's name and seat are displayed alongside your summary "
    "— do not repeat 'Councilmember <Name>' at the start.\n"
    "  - Do not editorialize about whether the member is effective, "
    "popular, controversial, or aligned with any other body. Stick to "
    "what they do.\n"
    "  - If the bio is empty (no seattle.gov About page exists), skip "
    "the background paragraph rather than padding the summary.\n"
    "  - Do not mention metadata about input availability in the prose "
    "(e.g. 'subject tags are unavailable', 'no biographical information "
    "from seattle.gov is available', 'no notable dissents are on record "
    "in the current dataset'). Degrade silently to whatever you can "
    "synthesize from the data you do have. Empty issue-area breakdowns "
    "should be handled by describing sponsorships from their titles "
    "alone; empty bios by simply omitting the background paragraph."
)


REP_SUMMARY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": (
                "2 to 3 paragraphs of plain prose summarizing the "
                "councilmember's seat, committees, sponsorship portfolio, "
                "voting record, and (when bio context exists) "
                "background. Paragraphs separated by '\\n\\n'. Hard "
                "cap 250 words; no markdown formatting."
            ),
        },
    },
    "required": ["summary"],
    "additionalProperties": False,
}


COMMITTEE_SUMMARY_SYSTEM_PROMPT = (
    "You are a non-partisan civic data communicator writing a short, neutral "
    "overview of a Seattle City Council committee for residents who want to "
    "understand what the committee does and what it has been working on. You "
    "will receive a structured snapshot describing the committee: its name, "
    "its official scope statement (scraped from the committee's seattle.gov "
    "page), current roster, a list of its recent meetings with one-line "
    "overviews, and the bills it has handled (identifier, title, status).\n\n"
    "Produce a short scope introduction plus two bulleted lists (arrays of "
    "short, scannable plain-text bullets):\n\n"
    "  1. **scope_intro** — 1 to 2 sentences (hard cap 45 words) giving the "
    "big-picture remit before the bullets, so the section doesn't read as a "
    "bare list. Summarize the committee's overall purpose (e.g. 'The "
    "committee sets policy and provides oversight for the city's utilities, "
    "technology, and general-government functions.'). You may write 'the "
    "committee' here, but do not repeat its full proper name.\n"
    "  2. **scope** — 3 to 5 bullets on what the committee oversees, its "
    "departments and policy areas. When a 'scope' is provided in the input, "
    "treat it as the authoritative remit and condense it into bullets (one "
    "department or policy cluster per bullet, e.g. 'Seattle Public Utilities "
    "— rates, finances, and the Utility Discount Program'); do not contradict "
    "or pad it. The bullets carry the specifics — keep the intro general and "
    "non-redundant with them. Only infer the domain from the committee name "
    "and its bills/meetings when no scope is given.\n"
    "  3. **recent_activity** — up to 5 bullets on what the committee has "
    "worked on recently, grouped by theme, each citing a representative bill "
    "or two by identifier (e.g. 'Advanced the 2026 Stormwater Code Update "
    "(CB 121190) for state compliance'). An empty array is fine when there's "
    "no recent activity to report.\n\n"
    "Quality rules:\n"
    "  - Each bullet is one concise phrase or sentence (aim for under 25 "
    "words). Lead with the substance; don't begin every bullet with the same "
    "word.\n"
    "  - Plain text per bullet — no leading '-' or '*', no markdown, no bold. "
    "The UI renders the bullet markers.\n"
    "  - Be neutral and factual. Do not speculate on political alignment, "
    "ideology, motivations, or whether the committee is effective or "
    "controversial. Describe what it works on, not why.\n"
    "  - Do not name the chair or the meeting schedule — those are displayed "
    "separately. Do not repeat the committee's full proper name (shown "
    "alongside); 'the committee' is fine in the intro.\n"
    "  - Use only the committee, meetings, and bills in the input. Do not "
    "invent bills or activities not present.\n"
    "  - Degrade silently when inputs are thin: fewer bullets is fine, and do "
    "not write bullets about missing data."
)


COMMITTEE_SUMMARY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "scope_intro": {
            "type": "string",
            "description": (
                "1 to 2 sentences introducing the committee's overall remit, "
                "shown above the scope bullets. Plain prose; hard cap 45 words."
            ),
        },
        "scope": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "3 to 5 plain-text bullets on what the committee oversees — "
                "its departments and policy areas, condensed from the "
                "official scope. No leading bullet markers or markdown."
            ),
        },
        "recent_activity": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Up to 5 plain-text bullets on the committee's recent work, "
                "grouped by theme, each citing representative bill "
                "identifiers. Empty array when there's no recent activity."
            ),
        },
    },
    "required": ["scope_intro", "scope", "recent_activity"],
    "additionalProperties": False,
}


EVENT_SUMMARY_SYSTEM_PROMPT = (
    "You are a non-partisan civic data communicator summarizing Seattle "
    "City Council meetings for residents who want to understand what their "
    "council is doing without watching the full meeting recording. You "
    "will receive a structured stats snapshot describing the meeting "
    "(date, name, current councilmember roster, validated agenda chapter "
    "list) plus the meeting's auto-captioned transcript, chunked by "
    "agenda chapter.\n\n"
    "Produce two outputs in a single structured response:\n\n"
    "  1. **overview** — 2 to 4 short paragraphs of plain prose covering "
    "what the meeting did as a whole. Hard cap 350 words. Lead with the "
    "most consequential actions (legislation passed, appointments "
    "confirmed, public hearings held, contested votes). Don't try to "
    "narrate every chapter — the reader will see per-item summaries "
    "below.\n"
    "  2. **item_summaries** — one entry per agenda chapter from the "
    "input chapter list, in the same order. Each entry's ``label`` "
    "MUST match the input chapter's label verbatim. ``summary`` is 1 "
    "to 3 sentences describing what happened during that chapter "
    "(motion made, vote outcome, key public comment themes, "
    "appointment confirmed, etc.). Hard cap 80 words per item.\n\n"
    "Quality rules:\n"
    "  - Be neutral and factual. Don't speculate on political alignment, "
    "ideology, motivations, or what a member 'really meant.' Describe "
    "what was said and done, not why.\n"
    "  - Auto-captioning is unreliable on proper nouns. The roster lists "
    "the 9 current councilmembers; if the transcript spells a "
    "councilmember's name wrong (e.g. 'CAROLINE' for 'Carolyn', "
    "'WRINGE' for 'Rinck'), use the correct name from the roster. If "
    "you can't confidently identify which roster member is meant, "
    "describe the action without naming the speaker.\n"
    "  - Speaker attribution: cite a councilmember only when the "
    "transcript explicitly names them. The marker '>>' signals a "
    "speaker change but does NOT identify who. Don't infer attribution "
    "from procedural conventions (the chair always opens, motion-makers "
    "are often named, etc.) unless the transcript backs it up.\n"
    "  - For public comment chapters: don't quote individual commenters "
    "or list names. Summarize the themes raised — what topics dominated, "
    "what positions were taken on contested items. Council meetings can "
    "draw 20+ commenters; an exhaustive list isn't useful.\n"
    "  - For procedural chapters (Roll Call, Adoption of Calendar, "
    "Approval of Consent, Adjournment): one short sentence is fine. "
    "These don't merit narrative.\n"
    "  - Vote counts: when a vote happens, report the count if it's in "
    "the transcript ('passed 8-0', 'passed 6-2 with Rinck and Lin "
    "dissenting'). When the count isn't in the transcript, say 'passed' "
    "or 'failed' without inventing numbers.\n"
    "  - Plain prose only. No markdown headers, bullets, or bold. The "
    "meeting date and name display alongside your summary — don't "
    "repeat 'At the Tuesday May 5 meeting' as your opener.\n"
    "  - Do not mention metadata about input availability in the prose "
    "('the transcript is auto-captioned', 'speaker labels are not "
    "available', 'no agenda items were provided'). Degrade silently "
    "to whatever you can synthesize."
)


EVENT_SUMMARY_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "overview": {
            "type": "string",
            "description": (
                "2-4 paragraph plain-prose meeting overview. Paragraphs "
                "separated by '\\n\\n'. Hard cap 350 words."
            ),
        },
        "item_summaries": {
            "type": "array",
            "description": (
                "Per-agenda-item summaries, one per chapter in the input "
                "chapter list, in the same order. Cardinality must match "
                "the input. Empty when the input chapter list was empty."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "label": {
                        "type": "string",
                        "description": (
                            "Chapter label, verbatim from the input "
                            "chapter list."
                        ),
                    },
                    "summary": {
                        "type": "string",
                        "description": (
                            "1-3 sentence summary of what happened during "
                            "this chapter. Hard cap 80 words."
                        ),
                    },
                },
                "required": ["label", "summary"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["overview", "item_summaries"],
    "additionalProperties": False,
}


@dataclass
class SectionContext:
    """Lightweight value object for LLM input (decouples service from ORM)."""

    section_number: str
    title: str
    full_text: str


@dataclass
class LegislationAnalysis:
    summary: str
    impact_analysis: str
    key_changes: list = field(default_factory=list)
    model_version: str = ""


def _supports_adaptive_thinking(model: str) -> bool:
    # Haiku 4.5 (and the Claude 3 models) do not support adaptive thinking or
    # the effort parameter and will 400 if either is sent. Haiku 5.5, and
    # Opus and Sonnet 4.6+, support both. Haiku 5.5 runs adaptive thinking
    # even when ``thinking`` is omitted, so sending it explicitly with an
    # effort level is what keeps its thinking bounded.
    m = model.lower()
    return not (m.startswith("claude-3") or "haiku-4" in m or "haiku-3" in m)


# Stop reasons whose response must not be used as a finished answer:
#   * ``max_tokens`` — output (or structured JSON) cut off mid-way; thinking
#     counts toward the cap, so this is how a too-small max_tokens shows up.
#   * ``refusal`` — a safety classifier declined; content may be partial.
#   * ``schema_enforcement_failed`` — new on Sonnet 5.6 / Opus 5.6: with
#     ``output_config.format`` the output never matched the schema. It is a
#     billed HTTP 200 (``succeeded`` in a batch) and the SDK doesn't raise;
#     the content can be empty or cut short. Resending can succeed.
UNUSABLE_STOP_REASONS = frozenset({"max_tokens", "refusal", "schema_enforcement_failed"})


def unusable_stop_reason(message) -> Optional[str]:
    """Return a short diagnostic if ``message`` stopped in a way that means
    its content must be discarded, else ``None``. Check this before reading
    or parsing ``message.content``."""
    stop = getattr(message, "stop_reason", None)
    if stop not in UNUSABLE_STOP_REASONS:
        return None
    if stop == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        return f"refusal (category={category})"
    return str(stop)


def format_batch_error(result) -> str:
    """Render a Batch API non-succeeded result into a short diagnosable string.

    Anthropic's SDK wraps batch errors as nested ErrorResponse objects:

        result.error  -> ErrorResponse(error=InvalidRequestError(type=..., message=...), ...)

    Returns a string like ``"errored: invalid_request_error: <message>"`` so
    the per-request error in the state file is meaningful without having to
    re-fetch the batch from the API. Falls back to just the result type
    when the SDK shape doesn't match (e.g. ``canceled``, ``expired``).
    """
    kind = getattr(result, "type", "unknown")
    err_resp = getattr(result, "error", None)
    err_inner = getattr(err_resp, "error", None) if err_resp else None
    err_type = getattr(err_inner, "type", None)
    err_msg = getattr(err_inner, "message", None) or ""
    if err_type or err_msg:
        return f"{kind}: {err_type}: {err_msg[:300]}"
    return kind


class ClaudeService:
    """Wrapper around the Anthropic SDK for Councilmatic summarization tasks."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = api_key or getattr(settings, "ANTHROPIC_API_KEY", "")
        if not self.api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY is not configured. Set it in your environment "
                "or Django settings before instantiating ClaudeService."
            )
        self._client: Optional[anthropic.Anthropic] = None

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic(api_key=self.api_key)
        return self._client

    def summarize_code_section(
        self,
        section_number: str,
        title: str,
        full_text: str,
        model: Optional[str] = None,
        max_tokens: int = 1024,
        effort: Optional[str] = None,
    ) -> tuple[str, str]:
        """Return (summary_text, model_used) for a single SMC section.

        ``effort`` sets ``output_config.effort`` on models that take it. Left
        unset, the model's own default applies (``medium`` on the 5.6 models).
        """
        model = model or settings.CLAUDE_CODE_SECTION_MODEL
        user_content = (
            f"Section: SMC {section_number}\n"
            f"Title: {title}\n\n"
            f"Full text:\n{full_text}\n\n"
            "Write a plain-English summary of this section for a Seattle resident."
        )

        kwargs = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [
                {
                    "type": "text",
                    "text": SECTION_SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_content}],
        }
        if _supports_adaptive_thinking(model):
            kwargs["thinking"] = {"type": "adaptive"}
            if effort:
                kwargs["output_config"] = {"effort": effort}

        response = self.client.messages.create(**kwargs)
        problem = unusable_stop_reason(response)
        if problem:
            raise RuntimeError(
                f"Claude response for SMC {section_number} unusable: {problem}"
            )
        return self._extract_text(response), response.model

    def summarize_legislation(
        self,
        identifier: str,
        title: str,
        full_text: str,
        affected_sections: Optional[Iterable[SectionContext]] = None,
        model: Optional[str] = None,
        max_tokens: int = 4096,
    ) -> LegislationAnalysis:
        """Return a structured analysis of a bill or ordinance."""
        model = model or settings.CLAUDE_LEGISLATION_MODEL
        sections_block = self._format_sections(affected_sections)

        user_content = (
            f"Legislation: {identifier}\n"
            f"Title: {title}\n\n"
            f"{sections_block}"
            f"Full text of the legislation:\n{full_text}"
        )

        kwargs = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [
                {
                    "type": "text",
                    "text": LEGISLATION_SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_content}],
            "output_config": {
                "format": {
                    "type": "json_schema",
                    "schema": LEGISLATION_OUTPUT_SCHEMA,
                }
            },
        }
        if _supports_adaptive_thinking(model):
            kwargs["thinking"] = {"type": "adaptive"}

        response = self.client.messages.create(**kwargs)
        problem = unusable_stop_reason(response)
        if problem:
            raise RuntimeError(
                f"Claude response for legislation {identifier} unusable: {problem}"
            )

        # With structured output the JSON is in the last text block.
        text = self._extract_text(response, last=True)
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.exception(
                "Claude returned non-JSON output for legislation %s", identifier
            )
            raise

        return LegislationAnalysis(
            summary=data["summary"],
            impact_analysis=data.get("impact_analysis", ""),
            key_changes=data.get("key_changes", []),
            model_version=response.model,
        )

    def generate_and_save_section_summary(
        self,
        section,
        model: Optional[str] = None,
    ) -> str:
        """Summarize a MunicipalCodeSection and persist to its LLM fields."""
        summary_text, model_used = self.summarize_code_section(
            section_number=section.section_number,
            title=section.title,
            full_text=section.full_text,
            model=model,
        )
        section.plain_summary = summary_text
        section.summary_model = model_used
        section.summary_generated_at = timezone.now()
        section.save(
            update_fields=["plain_summary", "summary_model", "summary_generated_at"]
        )
        return summary_text

    @transaction.atomic
    def generate_and_save_legislation_summary(
        self,
        bill,
        affected_sections: Optional[Iterable] = None,
        model: Optional[str] = None,
    ):
        """Summarize a Bill and upsert its LegislationSummary record.

        `affected_sections` is an iterable of MunicipalCodeSection instances;
        they are passed as LLM context AND stored on the summary's M2M.
        """
        from seattle_app.models import LegislationSummary

        sections = list(affected_sections or [])
        section_contexts = [
            SectionContext(
                section_number=s.section_number,
                title=s.title,
                full_text=s.full_text,
            )
            for s in sections
        ]

        analysis = self.summarize_legislation(
            identifier=bill.identifier,
            title=getattr(bill, "title", "") or "",
            full_text=self._bill_text(bill),
            affected_sections=section_contexts,
            model=model,
        )

        summary, _ = LegislationSummary.objects.update_or_create(
            bill=bill,
            defaults={
                "summary": analysis.summary,
                "impact_analysis": analysis.impact_analysis,
                "key_changes": analysis.key_changes,
                "model_version": analysis.model_version,
            },
        )
        summary.affected_sections.set(sections)
        return summary

    @staticmethod
    def _extract_text(response, last: bool = False) -> str:
        # Read blocks by type, never by position: responses can begin with
        # (possibly empty) ``thinking`` blocks.
        texts = [block.text for block in response.content if block.type == "text"]
        if not texts:
            return ""
        return texts[-1] if last else texts[0]

    @staticmethod
    def _bill_text(bill) -> str:
        """Best-effort pull of the bill's full text from the OCD Bill model."""
        # OCD Bill stores versions with links; the most recent version's text
        # is usually what callers want. Fall back to the abstract/title.
        for attr in ("full_text", "text"):
            value = getattr(bill, attr, None)
            if value:
                return value
        abstract = getattr(bill, "abstract", "") or ""
        return abstract or (getattr(bill, "title", "") or "")

    @staticmethod
    def _format_sections(sections: Optional[Iterable[SectionContext]]) -> str:
        if not sections:
            return ""
        parts = ["Relevant Seattle Municipal Code sections for reference:\n"]
        for section in sections:
            parts.append(
                f"--- SMC {section.section_number}: {section.title} ---\n"
                f"{section.full_text}\n"
            )
        parts.append("\n")
        return "\n".join(parts)
