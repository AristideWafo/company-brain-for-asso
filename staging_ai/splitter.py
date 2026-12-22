"""Schema-guarded AI and rule-based fact splitter (`staging_ai.splitter`)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Any, Protocol, runtime_checkable

import httpx

from schemas.db_contract import DEFAULT_FALLBACK_LEVEL, ENTITY_TYPES
from staging_ai.guardrails import (
    ProposedFacet,
    classify_text_level,
    contains_level2_marker,
    contains_level3_marker,
    enforce_facet_guardrails,
    serialize_markdown,
    split_sentences,
)
from validator.parser import parse_markdown_text
from validator.rgpd import RgpdFinding, scan_document

_FRENCH_MONTHS: dict[str, int] = {
    "janvier": 1,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "decembre": 12,
}

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_FR_SLASH_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
_FR_TEXT_DATE_RE = re.compile(
    r"\b(\d{1,2})(?:er)?\s+"
    r"(janvier|fevrier|mars|avril|mai|juin|juillet|aout|septembre|octobre|novembre|decembre)"
    r"\s+(\d{4})\b"
)

_ENTITY_TYPE_PATTERN = "|".join(re.escape(t) for t in ENTITY_TYPES)
_WIKILINK_RE = re.compile(
    rf"\[\[(({_ENTITY_TYPE_PATTERN})/[a-z0-9][a-z0-9-]*)(?:\|[^\]]*)?\]\]",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:[\s\u00a0\u202f.]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:€|eur\b|euros?\b)",
    re.IGNORECASE,
)
_LOCATION_RE = re.compile(
    r"(?:\b(?:lieu\s*:\s*|aura\s+lieu\s+(?:le\s+[^\s]+\s+)?(?:a|à)\s+|\bà\s+))"
    r"([A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ0-9' -]{1,50}?)"
    r"(?=\s+(?:avec|pour|et|en|chez|sur|le|du|au|organise|partenaire)\b|[,.;:\n\[]|$)"
)
_EVENT_TITLE_RE = re.compile(
    r"\b((?:gala|forum|conference|evenement|atelier|rencontre|seminaire|webinaire|cocktail|soiree)"
    r"(?:\s+(?!aura\b|est\b|sera\b|prevu\b|prevue\b|le\b|du\b|a\b|au\b|pour\b|avec\b|qui\b)[a-z0-9-]+){0,4})\b"
)

_CONTRIBUTION_CUE_RE = re.compile(
    r"\b(?:contribution|verse\w*|versement\w*|dotation\w*|subvention\w*|don\b|apport\w*|"
    r"sponsor\w*|soutien\s+financier|financement\w*|partenaire\w*)\b"
)
_BUDGET_CUE_RE = re.compile(r"\bbudget\w*\b|\bplafond\w*\b")
_DECISION_CUE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?decision\b|\b(?:il a ete decide|nous avons decide|decide\s+de|"
    r"decision\s*:|acte\s*:|actee?\b|valide\s+de|approuve\w*|adopte\w*|tranche\w*)\b"
)
_EVENT_CUE_RE = re.compile(
    r"\b(?:gala|forum|conference|evenement|atelier|rencontre|seminaire|webinaire|"
    r"cocktail|soiree|assemblee\s+generale)\b"
)
_MEETING_CUE_RE = re.compile(
    r"\b(?:reunion|compte[\s-]+rendu|comite|bureau|ordre\s+du\s+jour|presents\s*:|participants\s*:)\b"
)
_LOGISTICS_CUE_RE = re.compile(
    r"\b(?:logistique|traiteur|salle|sonorisation|installation|badge|accueil|retroplanning|tache)\b"
)
_COMMS_CUE_RE = re.compile(
    r"\b(?:communication|affiche|newsletter|reseaux\s+sociaux|linkedin|invitation)\b"
)
_UNSIGNED_PARTNER_RE = re.compile(r"\b(?:non[\s-]+signe\w*|en\s+discussion|potentiel\w*|a\s+signer)\b")
_VERSEMENT_DATE_RE = re.compile(r"\bversement\b[^.\n]{0,30}", re.IGNORECASE)
_CODE_FENCE_JSON_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)

_LLM_SYSTEM_PROMPT = """Tu es un extracteur structuré pour Company Brain for Asso.
Tu découpes un texte brut (compte-rendu, note, message) en entités typées JSON.
Réponds EXCLUSIVEMENT en JSON valide de la forme :
{"entities": [ { ... }, ... ]}

Types autorisés : personne, organisation, evenement, projet, reunion, decision, contribution, note.
Règles strictes :
- Chaque entité contient : id ("<type>/<slug-kebab>"), type, niveau (1, 2 ou 3 ; 3 par défaut en cas de doute), date ("YYYY-MM-DD" si connue), et les champs structurés pertinents + body_md.
- Ne mets JAMAIS de données personnelles RGPD (e-mail, téléphone, IBAN).
- Utilise des liens [[type/slug]] dans body_md et des identifiants "type/slug" dans les champs de relation.
- Les montants financiers, contributions, budgets, contrats et arbitrages vont dans des champs dédiés (montant, devise, budget, arbitrage, organisation_contributrice, date_versement) — jamais masqués dans un texte public.
"""


class PIIBlockedError(ValueError):
    """Raised when RGPD personal data (email, phone, IBAN) is detected during fact splitting."""

    def __init__(self, findings: Sequence[RgpdFinding]) -> None:
        self.findings: tuple[RgpdFinding, ...] = tuple(findings)
        summary = ", ".join(
            f"{f.category} ({f.masked_match}) at {f.location}" for f in self.findings
        )
        super().__init__(f"Personal data (RGPD) blocked before staging: {summary}")


@runtime_checkable
class LLMProvider(Protocol):
    """Protocol implemented by rule-based and LLM-backed fact extraction providers."""

    def split_text(
        self,
        raw_text: str,
        *,
        default_date: str | None = None,
    ) -> list[dict[str, Any]]: ...


def _fold(text: str) -> str:
    normalized = text.replace("\u00a0", " ").replace("\u202f", " ")
    decomposed = unicodedata.normalize("NFKD", normalized)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def _slugify(value: str, *, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _fold(value)).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "entite"


def _extract_dates(text: str) -> list[str]:
    positioned: list[tuple[int, str]] = []
    for match in _ISO_DATE_RE.finditer(text):
        iso = match.group(1)
        try:
            dt.date.fromisoformat(iso)
        except ValueError:
            continue
        positioned.append((match.start(), iso))

    for match in _FR_SLASH_DATE_RE.finditer(text):
        day_s, month_s, year_s = match.groups()
        try:
            parsed = dt.date(int(year_s), int(month_s), int(day_s)).isoformat()
        except ValueError:
            continue
        positioned.append((match.start(), parsed))

    folded = _fold(text)
    for match in _FR_TEXT_DATE_RE.finditer(folded):
        day_s, month_name, year_s = match.groups()
        month = _FRENCH_MONTHS.get(month_name)
        if not month:
            continue
        try:
            parsed = dt.date(int(year_s), month, int(day_s)).isoformat()
        except ValueError:
            continue
        positioned.append((match.start(), parsed))

    positioned.sort(key=lambda item: item[0])
    dates: list[str] = []
    for _, iso in positioned:
        if iso not in dates:
            dates.append(iso)
    return dates


def _extract_wikilinks(text: str) -> dict[str, list[str]]:
    by_type: dict[str, list[str]] = {t: [] for t in ENTITY_TYPES}
    for match in _WIKILINK_RE.finditer(text):
        ref = match.group(1).lower()
        ent_type = ref.split("/", 1)[0]
        if ref not in by_type[ent_type]:
            by_type[ent_type].append(ref)
    return by_type


def _parse_amount(text: str) -> float | int | None:
    match = _AMOUNT_RE.search(text)
    if not match:
        return None
    int_part = re.sub(r"[\s\u00a0\u202f.]", "", match.group(1))
    frac_part = match.group(2)
    if not frac_part:
        return int(int_part)
    value = float(f"{int_part}.{frac_part}")
    return int(value) if value.is_integer() else value


def _extract_location(line: str) -> str | None:
    match = _LOCATION_RE.search(line)
    if not match:
        return None
    candidate = match.group(1).strip(" .,;:")
    return candidate or None


def _extract_event_slug_and_title(lines: Sequence[str], default_date: str) -> tuple[str, str]:
    for line in lines:
        folded = _fold(line)
        match = _EVENT_TITLE_RE.search(folded)
        if match:
            raw_phrase = match.group(1).strip()
            slug = _slugify(raw_phrase)
            title = raw_phrase.capitalize()
            return slug, title
    return _slugify(f"evenement-{default_date}"), f"Événement {default_date}"


def _dedupe(items: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


class RuleBasedSplitterProvider:
    """Deterministic French meeting-note / message parser for offline & CI operation."""

    def split_text(
        self,
        raw_text: str,
        *,
        default_date: str | None = None,
    ) -> list[dict[str, Any]]:
        sentences = split_sentences(raw_text)
        if not sentences:
            return []

        all_dates = _extract_dates(raw_text)
        doc_date = (
            default_date
            if default_date
            else (all_dates[0] if all_dates else dt.date.today().isoformat())
        )
        folded_all = _fold(raw_text)

        contribution_lines: list[str] = []
        decision_lines: list[str] = []
        event_lines: list[str] = []
        meeting_lines: list[str] = []
        event_budget_amounts: list[float | int] = []
        logistics_items: list[str] = []
        comms_items: list[str] = []
        signed_partners: list[str] = []
        unsigned_partners: list[str] = []
        event_organizers: list[str] = []
        l1_event_projets: list[str] = []
        l1_evenements: list[str] = []
        l2_safe_personnes: list[str] = []
        l2_safe_evenements: list[str] = []
        l2_safe_projets: list[str] = []
        l1_l2_organisations: list[str] = []
        has_public_or_l2_event_line = False

        has_event = bool(_EVENT_CUE_RE.search(folded_all))
        has_meeting = bool(_MEETING_CUE_RE.search(folded_all))

        for sent in sentences:
            folded = _fold(sent)
            amount = _parse_amount(sent)
            sent_links = _extract_wikilinks(sent)
            is_l3 = amount is not None or contains_level3_marker(sent)
            is_l2 = (
                contains_level2_marker(sent)
                or bool(_LOGISTICS_CUE_RE.search(folded))
                or bool(_COMMS_CUE_RE.search(folded))
            )

            # Collect wikilinks strictly scoped by the owning line's security level.
            if not is_l3:
                l2_safe_personnes.extend(sent_links["personne"])
                l2_safe_evenements.extend(sent_links["evenement"])
                l2_safe_projets.extend(sent_links["projet"])
                l1_l2_organisations.extend(sent_links["organisation"])
                if not is_l2:
                    l1_evenements.extend(sent_links["evenement"])

            # 1. Financial contributions (always routed exclusively to N3 `contribution/*`).
            if amount is not None and _CONTRIBUTION_CUE_RE.search(folded) and not (
                _BUDGET_CUE_RE.search(folded) and "contribution" not in folded and "verse" not in folded
            ):
                contribution_lines.append(sent)
                continue

            # 2. Decisions (checked before generic budget cue so financial decisions stay typed as N3 `decision/*`).
            if _DECISION_CUE_RE.search(folded):
                decision_lines.append(sent)
                continue

            # 3. Event/meeting budget amounts (never kept in N1/N2 body).
            if amount is not None and _BUDGET_CUE_RE.search(folded):
                event_budget_amounts.append(amount)
                if has_event:
                    event_lines.append(sent)
                else:
                    meeting_lines.append(sent)
                continue

            # 4. Operational logistics / communication lines attached to the event when present.
            if _LOGISTICS_CUE_RE.search(folded) or _COMMS_CUE_RE.search(folded):
                cleaned_item = re.sub(
                    r"^(?:logistique|communication|com)\s*:\s*",
                    "",
                    sent,
                    flags=re.IGNORECASE,
                ).strip()
                if _LOGISTICS_CUE_RE.search(folded):
                    logistics_items.append(cleaned_item or sent)
                if _COMMS_CUE_RE.search(folded):
                    comms_items.append(cleaned_item or sent)
                if not is_l3:
                    event_organizers.extend(sent_links["personne"])
                if has_event:
                    event_lines.append(sent)
                    if not is_l3:
                        has_public_or_l2_event_line = True
                else:
                    meeting_lines.append(sent)
                continue

            # 5. Announced vs unsigned partner lines (never mark L2/L3 partner lines as public).
            if sent_links["organisation"]:
                if _UNSIGNED_PARTNER_RE.search(folded) or is_l3:
                    unsigned_partners.extend(sent_links["organisation"])
                elif not is_l2:
                    signed_partners.extend(sent_links["organisation"])

            # 6. Event announcements vs general meeting lines.
            if _EVENT_CUE_RE.search(folded):
                event_lines.append(sent)
                if not is_l3:
                    has_public_or_l2_event_line = True
                    if not is_l2:
                        l1_event_projets.extend(sent_links["projet"])
            elif amount is not None:
                # Any other sentence mentioning a currency amount defaults to contribution-level sensitivity.
                contribution_lines.append(sent)
            else:
                meeting_lines.append(sent)

        candidates: list[dict[str, Any]] = []
        event_id: str | None = None

        if has_event and event_lines:
            safe_event_lines = [line for line in event_lines if not contains_level3_marker(line)]
            title_source_lines = safe_event_lines if safe_event_lines else event_lines
            ev_slug, ev_title = _extract_event_slug_and_title(title_source_lines, doc_date)
            event_id = f"evenement/{ev_slug}"

            ev_date_source = safe_event_lines if safe_event_lines else event_lines
            ev_dates = _extract_dates(" ".join(ev_date_source))
            ev_date = ev_dates[0] if ev_dates else doc_date

            ev_location: str | None = None
            for ev_sent in event_lines:
                if not contains_level3_marker(ev_sent):
                    found_loc = _extract_location(ev_sent)
                    if found_loc:
                        ev_location = found_loc
                        break

            event_body_lines = [
                line
                for line in event_lines
                if not (_LOGISTICS_CUE_RE.search(_fold(line)) or _COMMS_CUE_RE.search(_fold(line)))
                or contains_level3_marker(line)
            ]

            ev_candidate: dict[str, Any] = {
                "id": event_id,
                "type": "evenement",
                "niveau": 1 if has_public_or_l2_event_line else 3,
                "date": ev_date,
                "titre": ev_title,
                "body_md": "\n".join(event_body_lines),
            }
            if ev_location:
                ev_candidate["lieu"] = ev_location
            deduped_signed = _dedupe(signed_partners)
            if deduped_signed:
                ev_candidate["partenaires"] = deduped_signed
            deduped_unsigned = _dedupe(unsigned_partners)
            if deduped_unsigned:
                ev_candidate["partenaires_non_signes"] = deduped_unsigned
            if l1_event_projets:
                ev_candidate["projets"] = _dedupe(l1_event_projets)
            if logistics_items:
                ev_candidate["logistique"] = _dedupe(logistics_items)
            if comms_items:
                ev_candidate["communication"] = _dedupe(comms_items)
            if event_organizers:
                ev_candidate["organisateurs"] = _dedupe(event_organizers)
            if event_budget_amounts:
                ev_candidate["budget"] = event_budget_amounts[0]
                ev_candidate["devise"] = "EUR"
            candidates.append(ev_candidate)

        l1_event_refs = _dedupe(
            ([event_id] if event_id and has_public_or_l2_event_line else []) + l1_evenements
        )
        l2_event_refs = _dedupe(
            ([event_id] if event_id and has_public_or_l2_event_line else []) + l2_safe_evenements
        )

        safe_decision_ids: list[str] = []
        decision_candidates: list[dict[str, Any]] = []
        reunion_id = f"reunion/{doc_date}-reunion" if has_meeting else None

        for idx, dec_sent in enumerate(decision_lines, start=1):
            cleaned_dec = re.sub(
                r"^(?:[-*•]\s*)?d[eé]cision\s*:\s*",
                "",
                dec_sent,
                flags=re.IGNORECASE,
            ).strip()
            dec_text = cleaned_dec or dec_sent
            dec_links = _extract_wikilinks(dec_text)
            dec_dates = _extract_dates(dec_text)
            dec_date = dec_dates[0] if dec_dates else doc_date
            dec_slug = _slugify(dec_text, max_len=36)
            if idx > 1 and any(c["id"] == f"decision/{dec_date}-{dec_slug}" for c in decision_candidates):
                dec_slug = f"{dec_slug}-{idx}"
            dec_id = f"decision/{dec_date}-{dec_slug}"

            if contains_level3_marker(dec_text):
                dec_level = 3
            elif contains_level2_marker(dec_text):
                dec_level = 2
            else:
                dec_level = DEFAULT_FALLBACK_LEVEL
            if dec_level <= 2:
                safe_decision_ids.append(dec_id)

            dec_candidate: dict[str, Any] = {
                "id": dec_id,
                "type": "decision",
                "niveau": dec_level,
                "date": dec_date,
                "titre": f"Décision : {dec_text[:60].rstrip('.')}",
                "body_md": dec_text,
            }
            dec_amount = _parse_amount(dec_text)
            if dec_amount is not None and _BUDGET_CUE_RE.search(_fold(dec_text)):
                dec_candidate["budget"] = dec_amount
                dec_candidate["devise"] = "EUR"
            if dec_level == 2 and contains_level2_marker(dec_text):
                dec_candidate["pole"] = "operationnel"
            if dec_level == 1:
                dec_events = _dedupe(l1_event_refs + dec_links["evenement"])
                dec_projets = _dedupe(l1_event_projets + dec_links["projet"])
            else:
                dec_events = _dedupe(l2_event_refs + dec_links["evenement"])
                dec_projets = _dedupe(l2_safe_projets + dec_links["projet"])
            if dec_events:
                dec_candidate["evenements"] = dec_events
            if dec_projets:
                dec_candidate["projets"] = dec_projets
            if reunion_id and dec_level >= 2:
                dec_candidate["sources"] = [reunion_id]
            decision_candidates.append(dec_candidate)

        if has_meeting and reunion_id is not None:
            reunion_candidate: dict[str, Any] = {
                "id": reunion_id,
                "type": "reunion",
                "niveau": 2,
                "date": doc_date,
                "titre": f"Réunion du {doc_date}",
                "body_md": "\n".join(meeting_lines),
            }
            if l2_safe_personnes:
                reunion_candidate["participants"] = _dedupe(l2_safe_personnes)
            if safe_decision_ids:
                reunion_candidate["decisions"] = safe_decision_ids
            if l2_event_refs:
                reunion_candidate["evenements"] = l2_event_refs
            if l2_safe_projets:
                reunion_candidate["projets"] = _dedupe(l2_safe_projets)
            if not has_event and event_budget_amounts:
                reunion_candidate["budget"] = event_budget_amounts[0]
                reunion_candidate["devise"] = "EUR"
            candidates.append(reunion_candidate)

        candidates.extend(decision_candidates)

        for idx, contrib_sent in enumerate(contribution_lines, start=1):
            contrib_links = _extract_wikilinks(contrib_sent)
            org_ref = (
                contrib_links["organisation"][0]
                if contrib_links["organisation"]
                else (l1_l2_organisations[0] if l1_l2_organisations else None)
            )
            org_slug = org_ref.split("/", 1)[1] if org_ref else f"partenaire-{idx}"
            ev_suffix = event_id.split("/", 1)[1] if event_id else doc_date
            contrib_id = f"contribution/{_slugify(f'{org_slug}-{ev_suffix}')}"
            if any(c["id"] == contrib_id for c in candidates):
                contrib_id = f"{contrib_id}-{idx}"

            amount = _parse_amount(contrib_sent)
            contrib_dates = _extract_dates(contrib_sent)
            contrib_date = contrib_dates[0] if contrib_dates else doc_date

            contrib_candidate: dict[str, Any] = {
                "id": contrib_id,
                "type": "contribution",
                "niveau": 3,
                "date": contrib_date,
                "titre": f"Contribution {org_slug}",
                "devise": "EUR",
                "body_md": contrib_sent,
            }
            if amount is not None:
                contrib_candidate["montant"] = amount
            if org_ref:
                contrib_candidate["organisation_contributrice"] = org_ref
            contrib_events = _dedupe(l2_event_refs + contrib_links["evenement"])
            if contrib_events:
                contrib_candidate["evenements"] = contrib_events
            contrib_projets = _dedupe(l2_safe_projets + contrib_links["projet"])
            if contrib_projets:
                contrib_candidate["projets"] = contrib_projets
            versement_match = _VERSEMENT_DATE_RE.search(contrib_sent)
            if versement_match:
                v_dates = _extract_dates(versement_match.group(0))
                if v_dates:
                    contrib_candidate["date_versement"] = v_dates[0]
            if reunion_id:
                contrib_candidate["sources"] = [reunion_id]
            candidates.append(contrib_candidate)

        if not candidates:
            note_slug = _slugify(f"note-{doc_date}-{sentences[0][:28]}")
            note_level = classify_text_level(raw_text, default_level=DEFAULT_FALLBACK_LEVEL)
            candidates.append(
                {
                    "id": f"note/{note_slug}",
                    "type": "note",
                    "niveau": note_level,
                    "date": doc_date,
                    "titre": f"Note du {doc_date}",
                    "body_md": "\n".join(sentences),
                }
            )
        elif not has_meeting and meeting_lines:
            # Keep leftover unattached sentences in a separate note candidate.
            leftover_text = "\n".join(meeting_lines)
            note_level = classify_text_level(leftover_text, default_level=DEFAULT_FALLBACK_LEVEL)
            note_slug = _slugify(f"note-{doc_date}-{meeting_lines[0][:24]}")
            candidates.append(
                {
                    "id": f"note/{note_slug}",
                    "type": "note",
                    "niveau": note_level,
                    "date": doc_date,
                    "titre": f"Note du {doc_date}",
                    "body_md": leftover_text,
                }
            )

        return candidates


class OpenAICompatibleLLMProvider:
    """OpenAI-compatible chat-completions JSON splitter (`POST {base_url}/chat/completions`)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        resolved_key = (
            api_key if api_key is not None else os.getenv("BRAIN_LLM_API_KEY", "")
        ).strip()
        if not resolved_key:
            raise ValueError("OpenAICompatibleLLMProvider requires a non-empty API key.")
        resolved_base = (
            base_url
            if base_url is not None
            else os.getenv("BRAIN_LLM_BASE_URL", "https://api.openai.com/v1")
        ).strip() or "https://api.openai.com/v1"
        resolved_model = (
            model
            if model is not None
            else os.getenv("BRAIN_LLM_MODEL", "gpt-4o-mini")
        ).strip() or "gpt-4o-mini"

        self._api_key = resolved_key
        self._base_url = resolved_base.rstrip("/")
        self._model = resolved_model
        self._transport = transport
        self._timeout = timeout

    def split_text(
        self,
        raw_text: str,
        *,
        default_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Send raw text to the LLM JSON endpoint and return candidate entity dicts."""
        user_prompt = raw_text
        if default_date:
            user_prompt = f"Date de référence : {default_date}\n\n{raw_text}"

        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _LLM_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            response = client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            body = response.json()

        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ValueError("LLM API returned no choices.")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ValueError("LLM API returned empty message content.")

        cleaned = content.strip()
        fenced = _CODE_FENCE_JSON_RE.match(cleaned)
        if fenced:
            cleaned = fenced.group(1).strip()

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM API returned invalid JSON: {exc}") from exc

        if isinstance(parsed, dict):
            raw_entities = parsed.get("entities", parsed.get("candidates"))
        elif isinstance(parsed, list):
            raw_entities = parsed
        else:
            raw_entities = None

        if not isinstance(raw_entities, list) or not all(
            isinstance(item, dict) for item in raw_entities
        ):
            raise ValueError(
                "LLM API JSON payload must be a list of objects or contain an 'entities' list."
            )
        return raw_entities


def get_llm_provider_from_env() -> LLMProvider:
    """Return configured LLM provider from env, falling back to `RuleBasedSplitterProvider`."""
    provider_mode = os.getenv("BRAIN_LLM_PROVIDER", "").strip().lower()
    api_key = os.getenv("BRAIN_LLM_API_KEY", "").strip()
    if provider_mode in ("local", "rules", "rule-based") or not api_key:
        return RuleBasedSplitterProvider()
    return OpenAICompatibleLLMProvider(api_key=api_key)


class FactSplitter:
    """End-to-end fact splitter enforcing RGPD blocking and deterministic schema guardrails."""

    def __init__(
        self,
        llm_provider: LLMProvider | None = None,
        *,
        allowed_email_domains: Iterable[str] = (),
    ) -> None:
        self._provider: LLMProvider = (
            llm_provider if llm_provider is not None else RuleBasedSplitterProvider()
        )
        self._allowed_email_domains: tuple[str, ...] = tuple(allowed_email_domains)

    def _check_rgpd_raw_md(self, raw_md: str) -> None:
        doc = parse_markdown_text(raw_md)
        findings = scan_document(doc, allowed_email_domains=self._allowed_email_domains)
        if findings:
            raise PIIBlockedError(findings)

    def split(
        self,
        raw_text: str,
        *,
        default_date: str | None = None,
    ) -> list[ProposedFacet]:
        """Split raw prose into RGPD-clean, schema-guarded, level-isolated `ProposedFacet`s."""
        if not raw_text or not raw_text.strip():
            return []

        # Block PII before calling any provider (prevents outbound leaks to external LLMs).
        probe_md = serialize_markdown(
            {"id": "note/input", "type": "note", "niveau": 3, "resume": "Validation entree"},
            raw_text,
        )
        self._check_rgpd_raw_md(probe_md)

        candidates = self._provider.split_text(raw_text, default_date=default_date)

        emitted: list[ProposedFacet] = []
        seen_keys: set[tuple[str, int]] = set()
        for candidate in candidates:
            facets = enforce_facet_guardrails(candidate)
            for facet in facets:
                # Re-scan every generated facet in case a provider hallucinated PII.
                self._check_rgpd_raw_md(facet.raw_md)
                key = (facet.entity_id, facet.niveau)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                emitted.append(facet)

        return emitted


__all__ = [
    "FactSplitter",
    "LLMProvider",
    "OpenAICompatibleLLMProvider",
    "PIIBlockedError",
    "ProposedFacet",
    "RuleBasedSplitterProvider",
    "get_llm_provider_from_env",
]
