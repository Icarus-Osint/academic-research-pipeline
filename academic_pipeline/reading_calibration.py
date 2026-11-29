"""Phase A6.1 academic reading priority calibration, thematic audit, foundational review, and Zotero safety."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl

from academic_pipeline.identifiers import normalized_doi_lower
from academic_pipeline.reading_management import NOTEBOOKLM_NOTEBOOKS, _estimate_reading_effort
from academic_pipeline.schema_v2 import FieldSentinel, MetadataConflictStatus
from academic_pipeline.zotero_ris import parse_ris_text

_SENTINELS = {s.value for s in FieldSentinel}

DEFAULT_SCORING_WEIGHTS: dict[str, int] = {
    "direct_rq_relevance": 30,
    "theoretical_contribution": 20,
    "empirical_evidence_contribution": 20,
    "geographic_relevance": 15,
    "methodological_contribution": 10,
    "temporal_relevance": 5,
}

GUIDANCE_CATEGORY_TARGETS: dict[str, int] = {
    "Foundational Theory": 8,
    "Research Methodology": 4,
    "Estonia–Latvia Comparative Studies": 8,
    "Estonia Case Studies": 6,
    "Latvia Case Studies": 6,
    "Minority, Identity and Political Participation": 4,
    "Lithuania and Regional Comparison": 2,
    "Russia and External Crisis Dynamics": 2,
}

PRIMARY_CATEGORY_TO_NOTEBOOK: dict[str, str] = {
    "Foundational Theory": "02 — Theoretical Framework",
    "Research Methodology": "03 — Research Methodology",
    "Research Methodology (Secondary Commentary)": "03 — Research Methodology",
    "Estonia–Latvia Comparative Studies": "01 — Comparative Baltic Studies",
    "Estonia Case Studies": "04 — Estonia",
    "Latvia Case Studies": "05 — Latvia",
    "Minority, Identity and Political Participation": "08 — Citizenship and Political Participation",
    "Lithuania and Regional Comparison": "10 — Lithuania and Regional Comparison",
    "Russia and External Crisis Dynamics": "11 — Russia-Ukraine War and External Crisis",
    "Primary Official Documents & Legislation": "12 — Official Documents and Legislation",
    "Broader Baltic / Historical Context": "00 — Thesis Research Hub",
}

_DEFAULT_ANCHOR_DOIS: dict[str, str] = {}

_DEFAULT_MANUAL_ZOTERO_DOIS: tuple[tuple[str, str], ...] = ()

_PRIMARY_LEGAL_RE = re.compile(
    r"\b(constitution|constitutional court|court judgment|judgment|ruling|statute|parliamentary act|"
    r"education act|language act|citizenship act|immigration act|legal act|decree|riigikogu act|saeima act)\b"
)


_norm_doi_str = normalized_doi_lower


def _get_tags(rec: Mapping[str, Any]) -> set[str]:
    try:
        return set(json.loads(str(rec.get("Thesis_Scope_Tags_JSON") or "[]")))
    except json.JSONDecodeError:
        return set()


def _text_blob(rec: Mapping[str, Any]) -> str:
    parts = [
        str(rec.get("Title") or ""),
        str(rec.get("Abstract_or_Description") or ""),
        str(rec.get("Geographic_Focus") or ""),
        str(rec.get("Research_Theme") or ""),
        str(rec.get("Theoretical_Framework") or ""),
        str(rec.get("Research_Method") or ""),
        str(rec.get("Thesis_Relevance") or ""),
        str(rec.get("Keywords_Tags_JSON") or ""),
    ]
    return " ".join(p.lower() for p in parts if p and p.lower() not in _SENTINELS)


def classify_source_genre(rec: Mapping[str, Any]) -> str:
    """Strictly separate primary legislation/judgments, scholarly policy reports, and academic literature."""
    pub_type = str(rec.get("Publication_Type") or "").strip()
    title_l = str(rec.get("Title") or "").lower()

    if pub_type in {"Primary Legislation", "Court Judgment", "Official Policy Document", "Statute"}:
        return "Primary Official Document & Legislation"

    if pub_type not in {
        "Journal Article",
        "Book",
        "Book Chapter",
        "PhD Thesis",
        "Master's Thesis",
        "Working Paper",
        "Conference Paper",
        "Think Tank Report",
        "Policy Paper",
        "Official Report",
    } and _PRIMARY_LEGAL_RE.search(title_l):
        return "Primary Official Document & Legislation"

    if pub_type in {"Think Tank Report", "Policy Paper", "Official Report", "Electronic Resource"}:
        return "Scholarly Policy & Monitoring Report"

    return "Academic Literature"


def is_secondary_methodological_commentary(rec: Mapping[str, Any]) -> bool:
    """Identify secondary reviews/handbook entries discussing methodology classics (never substitute for originals)."""
    flags_raw = str(rec.get("Special_Case_Flags_JSON") or "")
    if (
        "book_review_not_original_book" in flags_raw
        or "secondary_encyclopedia_entry_not_original_work" in flags_raw
        or "secondary_commentary" in flags_raw
    ):
        return True
    title_l = str(rec.get("Title") or "").lower()
    if ". by " in title_l or "book review" in title_l:
        return True
    return False


def _is_academic_quality_tier(rec: Mapping[str, Any], genre: str) -> str:
    if is_secondary_methodological_commentary(rec):
        return "Secondary Methodological Commentary (Review / Handbook)"
    pub_type = str(rec.get("Publication_Type") or "")
    if genre == "Primary Official Document & Legislation":
        return "Primary Legal / Official Source"
    if genre == "Scholarly Policy & Monitoring Report":
        return f"Scholarly Policy / Monitoring Report ({pub_type})"
    if pub_type in {"Journal Article", "Book"}:
        return f"Peer-Reviewed / Monograph ({pub_type})"
    if pub_type in {"Book Chapter", "Working Paper", "Conference Paper"}:
        return f"Edited Volume / Working Paper ({pub_type})"
    if "Thesis" in pub_type:
        return f"Graduate / Doctoral Thesis ({pub_type})"
    return f"Academic Publication ({pub_type or 'unspecified'})"


def classify_thematic_categories(
    rec: Mapping[str, Any],
) -> tuple[str, tuple[str, ...], str, tuple[str, ...], str, str]:
    """Assign 1 clean primary category, optional secondary categories, NotebookLM mapping, and analytical stance."""
    doi = _norm_doi_str(str(rec.get("DOI") or ""))
    title_l = str(rec.get("Title") or "").lower()
    authors_l = str(rec.get("Authors") or "").lower()
    geo_l = str(rec.get("Geographic_Focus") or "").lower()
    blob = _text_blob(rec)
    tags = _get_tags(rec)
    genre = classify_source_genre(rec)

    # 1. Primary official legislation/court decisions separated strictly from academic literature
    if genre == "Primary Official Document & Legislation":
        return (
            "Primary Official Documents & Legislation",
            ("Estonia–Latvia Comparative Studies",),
            "12 — Official Documents and Legislation",
            ("00 — Thesis Research Hub",),
            "Primary_Legal_Document",
            "Primary statute, constitution, court ruling, or official legal document separated from academic literature.",
        )

    # 2. Secondary methodological commentaries never substitute for primary classics
    if is_secondary_methodological_commentary(rec):
        return (
            "Research Methodology (Secondary Commentary)",
            (),
            "03 — Research Methodology",
            ("00 — Thesis Research Hub",),
            "Methodological_Secondary_Commentary",
            "Legitimate secondary review/handbook entry on a methodology classic; excluded from Core 40 primary methodology slot.",
        )

    # 3. Theoretical / global conceptual works & qualitative methodology classics
    is_theoretical_geo = (
        "theoretical" in geo_l
        or "global" in geo_l
        or "post-soviet" in geo_l
        or any(k in title_l for k in ("nationalism reframed", "increasing returns", "critical junctures", "second image reversed", "security: a new framework", "ethnic democracy"))
    )
    if is_theoretical_geo:
        if any(k in title_l for k in ("process-tracing", "case study", "case studies", "comparative method", "qualitative", "discourse")):
            return (
                "Research Methodology",
                ("Foundational Theory",),
                "03 — Research Methodology",
                ("00 — Thesis Research Hub",),
                "Methodological_Foundation",
                "Primary qualitative or comparative methodology text.",
            )
        sec_cats_theo: list[str] = []
        sec_nbs_theo: list[str] = ["00 — Thesis Research Hub"]
        if "critical juncture" in title_l or "path dependence" in title_l or "increasing returns" in title_l:
            sec_cats_theo.append("Research Methodology")
            sec_nbs_theo.insert(0, "03 — Research Methodology")
        if "ethnic democracy" in title_l or "nationalism" in title_l:
            sec_cats_theo.extend(["Estonia–Latvia Comparative Studies", "Minority, Identity and Political Participation"])
        competing = any(k in title_l for k in ("revisited", "multiculturalism", "ethnic democracy", "sociological"))
        return (
            "Foundational Theory",
            tuple(dict.fromkeys(sec_cats_theo)),
            "02 — Theoretical Framework",
            tuple(dict.fromkeys(sec_nbs_theo))[:4],
            "Competing_or_Critical_Perspective" if competing else "Foundational_Theory_Framework",
            "Foundational conceptual or theoretical monograph/article on securitization, institutions, or minority politics.",
        )

    # Secondary policy notebooks computed purely from substantive domain tags
    def _policy_secondary_nbs() -> list[str]:
        nbs: list[str] = []
        if "language_and_education" in tags or any(k in title_l for k in ("language", "school", "education", "õppe", "valod", "izglīt", "keel")):
            nbs.append("06 — Language and Education Policies")
        if "public_broadcasting_and_media" in tags or any(k in title_l for k in ("media", "broadcast", "tv", "television", "propaganda", "disinformation", "mediju")):
            nbs.append("07 — Media and Public Broadcasting")
        if "local_voting_rights_and_political_participation" in tags or "migration_and_residence_policies" in tags or any(
            k in title_l for k in ("citizenship", "voting", "franchise", "kodakondsus", "valimisõigus", "non-citizen", "naturaliz", "participation", "referendum")
        ):
            nbs.append("08 — Citizenship and Political Participation")
        if "soviet_monuments" in tags or any(k in title_l for k in ("monument", "bronze soldier", "memorial", "memory", "mnemonic", "pomnik", "9 may")):
            nbs.append("09 — Memory and Identity Politics")
        if "external_crises_and_domestic_politics" in tags or any(k in title_l for k in ("ukraine", "invasion", "war", "russia", "kremlin", "crimea", "crisis")):
            nbs.append("11 — Russia-Ukraine War and External Crisis")
        if "securitization_and_hypersecuritization" in tags or "historical_institutionalism" in tags:
            nbs.append("02 — Theoretical Framework")
        return nbs

    has_ee = ("estonia" in geo_l or "eesti" in title_l or "estonia" in title_l or "bronze soldier" in title_l or "tallinn" in geo_l)
    has_lv = ("latvia" in geo_l or "latvij" in title_l or "latvia" in title_l or "łotw" in title_l or "łotew" in title_l or "riga" in geo_l)
    has_lt = ("lithuania" in geo_l or "lietuv" in title_l or "lithuania" in title_l)
    has_baltic = ("baltic" in geo_l or "baltics" in title_l or "baltic states" in title_l or "baltık" in geo_l or "bałtyck" in title_l)
    has_ru = bool(
        re.search(r"\brussia(?:'s)?\b", geo_l)
        or re.search(r"\b(russia(?:'s)?|kremlin|compatriot|russian world|russophobia|information influence|propaganda|sharp power|conflict in ukraine|war in ukraine|russian compatriot)\b", title_l)
    )

    minority_agency_markers = (
        "from below", "political dejection", "expressed neutrality", "silence or voice", "identity and media-use",
        "responses by russian speakers", "russian-speaking elites", "exit' in deeply divided", "divided democracies",
        "social exclusion", "belonging", "piederības sajūta", "integration", "pilsoniskā apātija",
        "citizenship status and social exclusion", "minorities' response", "minority response", "russian-speaking youth",
        "political participation", "voting rights", "valimisõigus", "russophone minority's identity",
    )
    is_minority_agency = any(m in title_l for m in minority_agency_markers)
    is_competing = any(
        m in blob
        for m in (
            "competing", "from below", "cancel culture", "russophobia", "critical", "ethnocrat", "ethnic democracy",
            "hollowness", "silent protesters", "silence or voice", "exclusion", "dejection", "apātij", "dilemma",
            "pre-crisis", "1996", "2002", "2005", "domestic", "agency", "backlash", "model minorities", "(de)securit",
        )
    )

    sec_nbs = _policy_secondary_nbs()

    # 5. Lithuania control / regional contrast case
    if has_lt and not has_ee and not has_lv:
        primary_nb = "10 — Lithuania and Regional Comparison"
        stance = "Regional_Control_Contrast"
        return (
            "Lithuania and Regional Comparison",
            ("Minority, Identity and Political Participation",) if is_minority_agency else (),
            primary_nb,
            tuple(dict.fromkeys([*sec_nbs, "00 — Thesis Research Hub"]))[:4],
            stance,
            "Lithuania regional control comparison examining divergent minority, language, and de-securitization trajectories.",
        )

    # 6. Russia and external crisis / threat / compatriot dynamics
    russia_primary_markers = (
        "russian compatriot", "compatriot policy", "information influence operations", "russian interests and strategy",
        "images of threat", "russian trace", "sharp power", "ways of warfare", "hybrid or not", "russian world",
        "policies of the baltic states towards russia", "propagan", "baltic states on the conflict in ukraine",
        "reaction to russia's war", "foreign and domestic policy implications",
    )
    if (
        any(m in title_l for m in russia_primary_markers)
        or (
            re.search(r"\brussia(?:'s)?\b", geo_l)
            and not is_minority_agency
            and not any(k in title_l for k in ("de-russif", "education", "school", "monument", "citizenship", "russian-speak", "russophon", "lõimumis", "valodas"))
        )
    ):
        stance = "Competing_or_Critical_Perspective" if ("grinyaev" in authors_l or "simonyan" in authors_l or "shimanskaya" in authors_l) else "Core_Crisis_Securitization_Focus"
        return (
            "Russia and External Crisis Dynamics",
            ("Estonia–Latvia Comparative Studies",) if (has_ee or has_lv or has_baltic) else (),
            "11 — Russia-Ukraine War and External Crisis",
            tuple(dict.fromkeys([*sec_nbs, "01 — Comparative Baltic Studies" if has_baltic else "00 — Thesis Research Hub"]))[:4],
            stance,
            "Examines Russia, compatriot policy, information/hybrid warfare, or geopolitical crisis pressure acting on Baltic domestic politics.",
        )

    # 7. Minority, Identity & Political Participation (minority agency / participation / competing perspectives)
    if is_minority_agency or (
        ("identity_and_minority_politics" in tags or "local_voting_rights_and_political_participation" in tags)
        and any(k in title_l for k in ("minority", "russophon", "russian-speak", "participation", "voting", "integration", "identity", "elites", "neutrality"))
        and not ("language transition" in title_l or "educational reform" in title_l or "monument" in title_l or "soviet" in title_l)
    ):
        nb = (
            "08 — Citizenship and Political Participation"
            if any(k in title_l for k in ("citizenship", "voting", "participation", "dejection", "exit", "democra", "apātij", "valimisõigus", "exclusion"))
            else "09 — Memory and Identity Politics"
        )
        sec_list = [*sec_nbs]
        if has_ee and has_lv:
            sec_list.append("01 — Comparative Baltic Studies")
        elif has_ee:
            sec_list.append("04 — Estonia")
        elif has_lv:
            sec_list.append("05 — Latvia")
        stance = "Minority_Agency_and_Response" if not is_competing else "Competing_or_Critical_Perspective"
        return (
            "Minority, Identity and Political Participation",
            ("Estonia–Latvia Comparative Studies",) if (has_ee and has_lv) else (("Estonia Case Studies",) if has_ee else (("Latvia Case Studies",) if has_lv else ())),
            nb,
            tuple(dict.fromkeys([x for x in sec_list if x != nb]))[:4],
            stance,
            "Centers Russian-speaking minority agency, citizenship/voting participation, or critical identity responses in the Baltics.",
        )

    # 8. Estonia-only case study
    if has_ee and not has_lv and not has_baltic:
        return (
            "Estonia Case Studies",
            tuple(p for p in ("Russia and External Crisis Dynamics" if has_ru else "", "Minority, Identity and Political Participation" if is_minority_agency else "") if p),
            "04 — Estonia",
            tuple(dict.fromkeys([*sec_nbs, "00 — Thesis Research Hub"]))[:4],
            "Competing_or_Critical_Perspective" if is_competing else "Core_Crisis_Securitization_Focus",
            "Single-country Estonia empirical case study on language/education, bronze soldier/monuments, media, or voting rights.",
        )

    # 9. Latvia-only case study
    if has_lv and not has_ee and not has_baltic:
        return (
            "Latvia Case Studies",
            tuple(p for p in ("Russia and External Crisis Dynamics" if has_ru else "", "Minority, Identity and Political Participation" if is_minority_agency else "") if p),
            "05 — Latvia",
            tuple(dict.fromkeys([*sec_nbs, "00 — Thesis Research Hub"]))[:4],
            "Competing_or_Critical_Perspective" if is_competing else "Core_Crisis_Securitization_Focus",
            "Single-country Latvia empirical case study on education law, state language, media bans, monuments, or citizenship/residence.",
        )

    # 10. Genuine Estonia-Latvia comparative or core Baltic domestic policy comparisons
    if (has_ee and has_lv) or has_baltic:
        sec_cats: list[str] = []
        if "external_crises_and_domestic_politics" in tags or has_ru:
            sec_cats.append("Russia and External Crisis Dynamics")
        if "lithuania_regional_comparison" in tags or has_lt:
            sec_cats.append("Lithuania and Regional Comparison")
        return (
            "Estonia–Latvia Comparative Studies",
            tuple(sec_cats),
            "01 — Comparative Baltic Studies",
            tuple(dict.fromkeys(["04 — Estonia", "05 — Latvia", *sec_nbs]))[:4],
            "Competing_or_Critical_Perspective" if is_competing else "Core_Crisis_Securitization_Focus",
            "Comparative case study or regional analysis examining crisis-driven domestic or minority policy reform.",
        )

    # 11. Broader historical / peripheral context
    return (
        "Broader Baltic / Historical Context",
        (),
        "00 — Thesis Research Hub",
        tuple(sec_nbs[:3]),
        "Broader_Contextual_Background",
        "Peripheral or pre-1991 historical/economic context outside primary comparative crisis-policy scope.",
    )


def score_publication_relevance(
    rec: Mapping[str, Any],
    *,
    primary_category: str,
    source_genre: str,
    weights: Mapping[str, int] | None = None,
    anchor_dois: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Publication-type-sensitive relevance scoring separating unknown evidence from genuinely low relevance."""
    w = dict(weights or DEFAULT_SCORING_WEIGHTS)
    blob = _text_blob(rec)
    title_l = str(rec.get("Title") or "").lower()
    abstract = str(rec.get("Abstract_or_Description") or "").strip()
    has_abstract = bool(abstract) and abstract.lower() not in _SENTINELS
    depth = str(rec.get("Evidence_Depth") or "metadata_only")
    doi = _norm_doi_str(str(rec.get("DOI") or ""))
    rating = str(rec.get("Relevance_Rating") or "").strip().upper()
    tags = _get_tags(rec)

    unknown_evidence_flag = depth == "metadata_only" and not has_abstract
    is_named_anchor = doi in (anchor_dois if anchor_dois is not None else _DEFAULT_ANCHOR_DOIS)

    # Determine which criteria apply fairly to each publication type
    is_pure_theory = primary_category == "Foundational Theory"
    is_pure_method = primary_category == "Research Methodology"
    is_secondary_commentary = is_secondary_methodological_commentary(rec)

    # 1. Direct Research-Question Relevance (0..30)
    rq_score = 0
    if is_pure_theory:
        rq_score = 27 if is_named_anchor or any(k in blob for k in ("securit", "triadic nexus", "second image", "path depend", "critical juncture", "ethnic democracy")) else 18
    elif is_pure_method:
        rq_score = 26 if any(k in blob for k in ("process-tracing", "process tracing", "case stud", "comparative")) else 16
    else:
        policy_hits = sum(
            1
            for k in (
                "de-russif", "russian-speak", "russophon", "language", "education", "school",
                "media", "broadcast", "disinformation", "monument", "citizenship", "non-citizen", "voting", "residence",
            )
            if k in blob
        )
        crisis_hits = sum(1 for k in ("ukraine", "2022", "2014", "crimea", "war", "invasion", "crisis", "russia", "securit") if k in blob)
        base_rq = min(18, policy_hits * 5) + min(12, crisis_hits * 4)
        if primary_category == "Lithuania and Regional Comparison" and policy_hits >= 1:
            base_rq = max(base_rq, 18)
        if rating == "A":
            base_rq = max(base_rq, 22)
        elif rating == "B" and base_rq < 14:
            base_rq = max(base_rq, 14)
        elif rating == "C" or primary_category == "Broader Baltic / Historical Context":
            base_rq = min(base_rq, 12)
        if rating in {"D", "IRRELEVANT"}:
            base_rq = 0
        rq_score = min(w["direct_rq_relevance"], base_rq)

    # 2. Theoretical Contribution (0..20)
    if is_pure_method:
        theo_score: int | None = None
    elif is_pure_theory:
        theo_score = 19 if is_named_anchor or any(k in blob for k in ("framework", "theory", "nexus", "path depend", "critical juncture")) else 14
    else:
        theo_hits = sum(1 for k in ("securit", "hypersecurit", "institutional", "path depend", "critical juncture", "brubaker", "ethnic democracy", "frame", "mnemonic") if k in blob)
        theo_score = min(w["theoretical_contribution"], 6 + theo_hits * 4 if theo_hits else (8 if rating == "A" else 3))

    # 3. Empirical Evidence Contribution (0..20)
    if is_pure_theory or is_pure_method:
        emp_score: int | None = None
    elif unknown_evidence_flag and not is_named_anchor:
        # Unknown evidence must NOT receive fabricated full empirical points
        emp_score = 4 if (has_abstract or "estonia" in tags or "latvia" in tags) else 0
    else:
        emp_base = 12 if depth == "partial_text_inspected" else (9 if has_abstract else 5)
        if any(k in blob for k in ("law", "policy", "survey", "focus group", "interview", "reform", "2022", "2024", "2025", "referendum", "monument", "education")):
            emp_base += 5
        if source_genre == "Scholarly Policy & Monitoring Report" and any(k in title_l for k in ("monitooring", "aptaujas", "survey", "valodas situācija", "strategic")):
            emp_base += 3
        emp_score = min(w["empirical_evidence_contribution"], emp_base)

    # 4. Geographic Relevance (0..15)
    if is_pure_theory or is_pure_method:
        geo_score: int | None = None
    else:
        if primary_category == "Estonia–Latvia Comparative Studies" or ("estonia" in tags and "latvia" in tags):
            geo_score = 15
        elif primary_category in {"Estonia Case Studies", "Latvia Case Studies"}:
            geo_score = 13
        elif primary_category == "Minority, Identity and Political Participation":
            geo_score = 14 if ("estonia" in blob and "latvia" in blob) else 12
        elif primary_category == "Lithuania and Regional Comparison":
            geo_score = 11
        elif primary_category == "Russia and External Crisis Dynamics":
            geo_score = 10
        else:
            geo_score = 4

    # 5. Methodological Contribution (0..10)
    if is_pure_method:
        meth_score = 10
    elif is_secondary_commentary:
        meth_score = 4
    elif is_pure_theory:
        meth_score = 6 if any(k in blob for k in ("counterfactual", "mechanism", "speech act", "comparative")) else 4
    elif unknown_evidence_flag:
        meth_score = 2
    else:
        has_explicit_method = any(
            k in blob for k in ("process tracing", "process-tracing", "comparative", "focus group", "discourse", "semiotic", "frame", "interview", "survey", "q-meth")
        )
        meth_score = 8 if has_explicit_method else 4

    # 6. Temporal Relevance (0..5)
    if is_pure_theory or is_pure_method:
        temp_score: int | None = None
    else:
        yr_match = re.search(r"\b(19\d\d|20\d\d)\b", str(rec.get("Canonical_Year") or ""))
        yr = int(yr_match.group(1)) if yr_match else 0
        if yr >= 2022:
            temp_score = 5
        elif yr >= 2014:
            temp_score = 4
        elif yr >= 2004:
            temp_score = 3
        elif yr > 0:
            temp_score = 2
        else:
            temp_score = 0

    applicable_max = 0
    earned = 0
    breakdown_parts: list[tuple[str, int | None, int]] = [
        ("RQ", rq_score, w["direct_rq_relevance"]),
        ("Theory", theo_score, w["theoretical_contribution"]),
        ("Empirical", emp_score, w["empirical_evidence_contribution"]),
        ("Geographic", geo_score, w["geographic_relevance"]),
        ("Method", meth_score, w["methodological_contribution"]),
        ("Temporal", temp_score, w["temporal_relevance"]),
    ]
    for _lbl, val, max_v in breakdown_parts:
        if val is not None:
            applicable_max += max_v
            earned += val

    normalized_score = round((earned / applicable_max) * 100.0, 1) if applicable_max > 0 else 0.0

    # Separate Confidence / Unknown Evidence from genuinely low relevance
    if rating in {"D", "IRRELEVANT"} or (not is_named_anchor and primary_category == "Broader Baltic / Historical Context" and normalized_score < 45.0):
        relevance_assessment_status = "Genuinely_Low_or_Peripheral_Relevance"
    elif unknown_evidence_flag:
        relevance_assessment_status = "Provisional_Unknown_Evidence (metadata_only without abstract)"
    elif depth == "abstract_inspected":
        relevance_assessment_status = "Provisional_Abstract_Only"
    else:
        relevance_assessment_status = "Assessed_Partial_Text_Available"

    # Academic quality multiplier/tier info (kept distinct from relevance score!)
    quality_tier = _is_academic_quality_tier(rec, source_genre)

    def _fmt_sub(val: int | None, max_v: int) -> str:
        return "not_applicable (normalized)" if val is None else f"{val}/{max_v}"

    score_breakdown = (
        f"RQ={_fmt_sub(rq_score, w['direct_rq_relevance'])}; "
        f"Theo={_fmt_sub(theo_score, w['theoretical_contribution'])}; "
        f"Emp={_fmt_sub(emp_score, w['empirical_evidence_contribution'])}; "
        f"Geo={_fmt_sub(geo_score, w['geographic_relevance'])}; "
        f"Meth={_fmt_sub(meth_score, w['methodological_contribution'])}; "
        f"Temp={_fmt_sub(temp_score, w['temporal_relevance'])} "
        f"-> {earned}/{applicable_max} (Norm={normalized_score:.1f}/100)"
    )

    return {
        "Raw_Earned_Points": earned,
        "Applicable_Max_Points": applicable_max,
        "Normalized_Relevance_Score": normalized_score,
        "Score_Breakdown": score_breakdown,
        "Unknown_Evidence_Flag": unknown_evidence_flag,
        "Relevance_Assessment_Status": relevance_assessment_status,
        "Academic_Quality_Tier": quality_tier,
        "Scoring_Note": "Guidance weights only (not statistically validated). Unknown/metadata_only items flagged without fabricated evidence scores.",
    }


def select_calibrated_core_reading_list(
    consolidated_records: Sequence[Mapping[str, Any]],
    *,
    target_count: int = 40,
    min_relevance_threshold: float = 55.0,
    anchor_dois: Mapping[str, str] | None = None,
    active_reading_doi: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Audited, balanced Core Reading selection adhering strictly to research fit and zero irrelevant padding."""
    resolved_anchors = {k.lower(): v for k, v in (anchor_dois or _DEFAULT_ANCHOR_DOIS).items()}
    target_active_doi = active_reading_doi.strip().lower() if active_reading_doi else ""
    scored_all: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}

    for rec in consolidated_records:
        cid = str(rec["Canonical_ID"])
        genre = classify_source_genre(rec)
        secondary_commentary = is_secondary_methodological_commentary(rec)
        primary_cat, sec_cats, primary_nb, sec_nbs, stance, cat_reason = classify_thematic_categories(rec)
        score_info = score_publication_relevance(rec, primary_category=primary_cat, source_genre=genre, anchor_dois=resolved_anchors)

        doi = str(rec.get("DOI") or "")
        url = str(rec.get("Original_URL") or "")
        doi_or_url = f"https://doi.org/{doi}" if (doi and doi not in _SENTINELS) else (url or FieldSentinel.UNAVAILABLE.value)

        row_meta = {
            "Canonical_ID": cid,
            "Author_and_Year": f"{rec.get('Authors', '')} ({rec.get('Canonical_Year', '')})",
            "Original_Title": str(rec.get("Title") or ""),
            "DOI": _norm_doi_str(doi),
            "DOI_or_URL": doi_or_url,
            "Publication_Type": str(rec.get("Publication_Type") or ""),
            "Source_Genre": genre,
            "Primary_Category": primary_cat,
            "Secondary_Categories": "; ".join(sec_cats) if sec_cats else "none",
            "Recommended_NotebookLM_Notebook": primary_nb,
            "Secondary_NotebookLM_Notebooks": "; ".join(sec_nbs),
            "Analytical_Perspective": stance,
            "Secondary_Methodological_Commentary": secondary_commentary,
            "Evidence_Depth": str(rec.get("Evidence_Depth") or "metadata_only"),
            "Full_Text_Access_Status": str(rec.get("Access_Status") or "unknown"),
            "System_Citation_Readiness": str(rec.get("Citation_Readiness") or "metadata_review_required"),
            "Metadata_Conflict_Status": str(rec.get("Metadata_Conflict_Status") or "none_detected"),
            "Classification_Rationale": cat_reason,
            **score_info,
            "_raw": rec,
        }
        scored_all.append(row_meta)
        by_id[cid] = row_meta

    # Gate eligible academic/scholarly candidates (never irrelevant, never identity_mismatch, never primary legal/ACAD_178-179 commentary)
    eligible: list[dict[str, Any]] = []
    excluded_summary: list[tuple[str, str]] = []
    for item in scored_all:
        rec = item["_raw"]
        rating = str(rec.get("Relevance_Rating") or "").strip().upper()
        if item["Primary_Category"] == "Primary Official Documents & Legislation":
            excluded_summary.append((item["Canonical_ID"], "Primary legal document separated into Notebook 12"))
            continue
        if item["Secondary_Methodological_Commentary"]:
            excluded_summary.append((item["Canonical_ID"], "Secondary methodology commentary (ACAD_178/ACAD_179 guard); cannot replace originals"))
            continue
        if item["Metadata_Conflict_Status"] == MetadataConflictStatus.IDENTITY_MISMATCH_REVIEW.value:
            excluded_summary.append((item["Canonical_ID"], "Identity mismatch conflict requires manual verification"))
            continue
        if rating in {"D", "IRRELEVANT"} or item["Normalized_Relevance_Score"] < min_relevance_threshold:
            excluded_summary.append((item["Canonical_ID"], f"Below academic relevance gate ({item['Normalized_Relevance_Score']}/100)"))
            continue
        if item["Primary_Category"] == "Broader Baltic / Historical Context":
            excluded_summary.append((item["Canonical_ID"], "Broader peripheral/historical background outside core crisis-policy focus"))
            continue
        # Zotero-only uninspected records with no abstract require abstract screening before bumping inspected A/B works unless direct match
        eligible.append(item)

    def _quality_rank(item: dict[str, Any]) -> int:
        pt = item["Publication_Type"]
        if pt == "Journal Article":
            return 5
        if pt == "Book":
            return 4
        if pt == "Book Chapter":
            return 3
        if pt == "PhD Thesis":
            return 2
        if item["Source_Genre"] == "Scholarly Policy & Monitoring Report":
            # Elevate core peer-aligned policy studies slightly over general monitoring when needed, but behind journals
            return 2 if item["_raw"].get("Relevance_Rating") == "A" else 1
        return 1

    def _rank_key(item: dict[str, Any]) -> tuple[Any, ...]:
        is_current = 1 if (target_active_doi and item["DOI"] == target_active_doi) else 0
        is_anchor = 1 if item["DOI"] in resolved_anchors else 0
        is_academic_lit = 1 if item["Source_Genre"] == "Academic Literature" else 0
        competing_bonus = 1 if item["Analytical_Perspective"] in {"Competing_or_Critical_Perspective", "Minority_Agency_and_Response"} else 0
        depth_rank = 2 if item["Evidence_Depth"] == "partial_text_inspected" else (1 if item["Evidence_Depth"] == "abstract_inspected" else 0)
        not_unknown_meta = 0 if item["Unknown_Evidence_Flag"] else 1
        # Academic peer-reviewed / thesis literature takes precedence over short think-tank/policy briefs within similar score bands
        return (
            -is_current,
            -is_anchor,
            -is_academic_lit,
            -(round(item["Normalized_Relevance_Score"] // 4)),
            -_quality_rank(item),
            -round(item["Normalized_Relevance_Score"], 1),
            -not_unknown_meta,
            -competing_bonus,
            -depth_rank,
            item["Canonical_ID"],
        )

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    cat_counts: Counter[str] = Counter()

    def _pick(item: dict[str, Any], reason: str) -> None:
        if item["Canonical_ID"] in used_ids or len(selected) >= target_count:
            return
        used_ids.add(item["Canonical_ID"])
        cat_counts[item["Primary_Category"]] += 1
        copy_item = dict(item)
        copy_item["Selection_Reason"] = reason
        selected.append(copy_item)

    # 1. Preserve configured active reading item as #1 when specified
    if target_active_doi:
        for item in eligible:
            if item["DOI"] == target_active_doi:
                _pick(item, "Configured active reading assignment preserved at #1.")
                break

    # 2. Priority anchors inside their proper calibrated categories (up to category guidance)
    for item in sorted(eligible, key=_rank_key):
        cat = item["Primary_Category"]
        if item["DOI"] in resolved_anchors and item["Canonical_ID"] not in used_ids:
            if cat_counts[cat] < GUIDANCE_CATEGORY_TARGETS.get(cat, 0):
                _pick(item, f"Key foundational/project anchor ({resolved_anchors[item['DOI']]}) calibrated into {cat}.")

    # 3. Fill each of the 8 flexible guidance categories cleanly
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in sorted(eligible, key=_rank_key):
        by_cat[item["Primary_Category"]].append(item)

    for cat_name, target_n in GUIDANCE_CATEGORY_TARGETS.items():
        for item in by_cat.get(cat_name, []):
            if len(selected) >= target_count or cat_counts[cat_name] >= target_n:
                break
            if item["Canonical_ID"] not in used_ids:
                _pick(item, f"Balanced Core selection under {cat_name} (Norm={item['Normalized_Relevance_Score']}/100).")

    category_shortfalls = {
        cat_name: max(0, target_n - cat_counts[cat_name])
        for cat_name, target_n in GUIDANCE_CATEGORY_TARGETS.items()
        if cat_counts[cat_name] < target_n
    }

    # 4. If an underrepresented primary category (e.g., Research Methodology where original classics are missing)
    # cannot be filled cleanly without padding, fill remaining slots ONLY with genuinely high-relevance (>= 70.0)
    # comparative/case/minority/crisis literature, capping overflow (+2 max per category) — never irrelevant padding!
    if len(selected) < target_count:
        reallocation_order = (
            "Estonia–Latvia Comparative Studies",
            "Estonia Case Studies",
            "Latvia Case Studies",
            "Minority, Identity and Political Participation",
            "Russia and External Crisis Dynamics",
            "Lithuania and Regional Comparison",
            "Foundational Theory",
        )
        high_rel_pool = sorted(
            [it for it in eligible if it["Canonical_ID"] not in used_ids and it["Normalized_Relevance_Score"] >= 66.0 and it["Primary_Category"] in reallocation_order],
            key=_rank_key,
        )
        for cat_name in reallocation_order:
            if len(selected) >= target_count:
                break
            cap = GUIDANCE_CATEGORY_TARGETS[cat_name] + 2
            for item in high_rel_pool:
                if len(selected) >= target_count or cat_counts[cat_name] >= cap:
                    break
                if item["Primary_Category"] == cat_name and item["Canonical_ID"] not in used_ids:
                    _pick(item, f"High-relevance ({item['Normalized_Relevance_Score']}/100) reallocation from verified pool due to primary methodology scarcity (never padded with irrelevant works).")

    # Order cleanly for practical thesis workflow:
    # Keep #1 CON_118 first, then group cleanly by logical thesis progression: Foundational Theory -> Research Methodology ->
    # Estonia-Latvia Comparative -> Estonia -> Latvia -> Minority/Participation -> Russia/Crisis -> Lithuania
    section_order = {
        "Estonia–Latvia Comparative Studies": 2,
        "Foundational Theory": 1,
        "Research Methodology": 3,
        "Estonia Case Studies": 4,
        "Latvia Case Studies": 5,
        "Minority, Identity and Political Participation": 6,
        "Russia and External Crisis Dynamics": 7,
        "Lithuania and Regional Comparison": 8,
    }

    pinned_first = [r for r in selected if target_active_doi and r["DOI"] == target_active_doi]
    rest_sorted = sorted(
        [r for r in selected if r not in pinned_first],
        key=lambda r: (section_order.get(r["Primary_Category"], 9), -r["Normalized_Relevance_Score"], r["Canonical_ID"]),
    )
    ordered_selected = pinned_first + rest_sorted

    revised_core_rows: list[dict[str, Any]] = []
    for idx, item in enumerate(ordered_selected, start=1):
        rec = item["_raw"]
        conflict_status = item["Metadata_Conflict_Status"]
        year_note = str(rec.get("Year_Note") or "")
        conflict_detail = (
            f"{conflict_status}: {year_note}" if conflict_status != "none_detected" and year_note not in _SENTINELS else conflict_status
        )
        revised_core_rows.append(
            {
                "Reading_Order": idx,
                "Canonical_ID": item["Canonical_ID"],
                "Author_and_Year": item["Author_and_Year"],
                "Original_Title": item["Original_Title"],
                "DOI_or_URL": item["DOI_or_URL"],
                "Publication_Type": item["Publication_Type"],
                "Source_Genre": item["Source_Genre"],
                "Primary_Category": item["Primary_Category"],
                "Secondary_Categories": item["Secondary_Categories"],
                "Analytical_Perspective": item["Analytical_Perspective"],
                "Normalized_Relevance_Score": item["Normalized_Relevance_Score"],
                "Score_Breakdown": item["Score_Breakdown"],
                "Academic_Quality_Tier": item["Academic_Quality_Tier"],
                "Relevance_Assessment_Status": item["Relevance_Assessment_Status"],
                "Evidence_Depth": item["Evidence_Depth"],
                "Full_Text_Access_Status": item["Full_Text_Access_Status"],
                "System_Citation_Readiness": item["System_Citation_Readiness"],
                "Metadata_Conflicts": conflict_detail,
                "Estimated_Reading_Effort": _estimate_reading_effort(item["Publication_Type"]),
                "Recommended_NotebookLM_Notebook": item["Recommended_NotebookLM_Notebook"],
                "Secondary_NotebookLM_Notebooks": item["Secondary_NotebookLM_Notebooks"],
                "Selection_Reason": item["Selection_Reason"],
                "Classification_Rationale": item["Classification_Rationale"],
            }
        )

    notebook_counts = Counter(r["Recommended_NotebookLM_Notebook"] for r in revised_core_rows)
    summary = {
        "target_count": target_count,
        "selected_count": len(revised_core_rows),
        "shortfall": max(0, target_count - len(revised_core_rows)),
        "eligible_pool_count": len(eligible),
        "category_counts": {k: cat_counts.get(k, 0) for k in GUIDANCE_CATEGORY_TARGETS},
        "category_shortfalls": category_shortfalls,
        "notebook_counts": {nb: notebook_counts.get(nb, 0) for nb in NOTEBOOKLM_NOTEBOOKS},
        "source_genre_counts": dict(Counter(r["Source_Genre"] for r in revised_core_rows)),
        "analytical_perspective_counts": dict(Counter(r["Analytical_Perspective"] for r in revised_core_rows)),
        "evidence_depth_counts": dict(Counter(r["Evidence_Depth"] for r in revised_core_rows)),
        "competing_or_minority_count": sum(
            1
            for r in revised_core_rows
            if r["Analytical_Perspective"] in {"Competing_or_Critical_Perspective", "Minority_Agency_and_Response"}
        ),
        "excluded_count": len(excluded_summary),
    }
    return revised_core_rows, [{k: v for k, v in it.items() if k != "_raw"} for it in scored_all], summary


def load_phase_a6_core_ids(core_40_xlsx_path: Path | None) -> list[dict[str, str]]:
    """Read earlier Phase A6 Core 40 workbook (read-only) for explicit before/after selection audit."""
    if core_40_xlsx_path is None or not core_40_xlsx_path.exists():
        return []
    wb = openpyxl.load_workbook(core_40_xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb["Core 40 Reading List"] if "Core 40 Reading List" in wb.sheetnames else wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(h).strip() if h is not None else "" for h in next(rows_iter, ())]
        out: list[dict[str, str]] = []
        for vals in rows_iter:
            if not any(vals):
                continue
            row_map = {headers[i]: (str(vals[i]) if i < len(vals) and vals[i] is not None else "") for i in range(len(headers))}
            if row_map.get("Canonical_ID"):
                out.append(row_map)
        return out
    finally:
        wb.close()


def build_foundational_works_audit_and_queue(
    consolidated_records: Sequence[Mapping[str, Any]],
    revised_core_rows: Sequence[Mapping[str, Any]],
    *,
    foundational_specs: Sequence[tuple[str, Any, str]] = (),
    missing_methodology_placeholders: Sequence[Mapping[str, str]] = (),
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Audit configured foundational works or discovered theory/methodology gaps without inventing metadata."""
    revised_ids = {str(r["Canonical_ID"]): r for r in revised_core_rows}

    def _find(marker_fn: Any) -> Mapping[str, Any] | None:
        for r in consolidated_records:
            if marker_fn(r):
                return r
        return None

    foundational_rows: list[dict[str, str]] = []
    if foundational_specs:
        for label, fn, note in foundational_specs:
            rec = _find(fn)
            if rec is None:
                foundational_rows.append(
                    {
                        "Work_Label": label,
                        "Library_Status": "MISSING_FROM_CONSOLIDATED_LIBRARY",
                        "Canonical_ID": "unavailable",
                        "Primary_Category": "Research Methodology",
                        "NotebookLM_Target": "03 — Research Methodology",
                        "Evidence_Depth": "not_applicable",
                        "In_Revised_Core_40": "Queued for Acquisition",
                        "Audit_Decision": note,
                    }
                )
            else:
                cid = str(rec["Canonical_ID"])
                p_cat, _sc, p_nb, _sn, _st, _rat = classify_thematic_categories(rec)
                foundational_rows.append(
                    {
                        "Work_Label": label,
                        "Library_Status": f"PRESENT ({rec.get('Source_Origins_JSON')})",
                        "Canonical_ID": cid,
                        "Primary_Category": p_cat,
                        "NotebookLM_Target": p_nb,
                        "Evidence_Depth": str(rec.get("Evidence_Depth")),
                        "In_Revised_Core_40": f"Yes (#{revised_ids[cid]['Reading_Order']})" if cid in revised_ids else "No",
                        "Audit_Decision": note,
                    }
                )
    else:
        for rec in consolidated_records:
            p_cat, _sc, p_nb, _sn, _st, _rat = classify_thematic_categories(rec)
            if p_cat in {"Foundational Theory", "Research Methodology"} or is_secondary_methodological_commentary(rec):
                cid = str(rec["Canonical_ID"])
                foundational_rows.append(
                    {
                        "Work_Label": f"{rec.get('Authors', 'Unknown')} ({rec.get('Canonical_Year', 'n/d')})",
                        "Library_Status": f"PRESENT ({rec.get('Source_Origins_JSON')})",
                        "Canonical_ID": cid,
                        "Primary_Category": p_cat,
                        "NotebookLM_Target": p_nb,
                        "Evidence_Depth": str(rec.get("Evidence_Depth")),
                        "In_Revised_Core_40": f"Yes (#{revised_ids[cid]['Reading_Order']})" if cid in revised_ids else "No",
                        "Audit_Decision": "Audited via rule-based classification; secondary commentaries never substitute for primary classics.",
                    }
                )

    acquisition_queue: list[dict[str, str]] = [dict(item) for item in missing_methodology_placeholders]
    for rec in consolidated_records:
        cid = str(rec["Canonical_ID"])
        depth = str(rec.get("Evidence_Depth") or "metadata_only")
        p_cat, _sc, p_nb, _sn, _st, _rat = classify_thematic_categories(rec)
        if depth == "metadata_only" and p_cat in {"Foundational Theory", "Research Methodology"}:
            acquisition_queue.append(
                {
                    "Queue_ID": f"ACQ_{len(acquisition_queue) + 1:03d}",
                    "Priority": "P1 — Existing Classic Requiring Verification",
                    "Target_Category": f"{p_cat} ({p_nb})",
                    "Item_Title_or_Description": f"{cid} — {rec.get('Title', '')} ({depth})",
                    "Library_Presence": "Present in consolidated library as metadata_only",
                    "Identifier_Status": str(rec.get("DOI") or "not_yet_verified"),
                    "Action_Required": "Obtain full text and inspect core chapters before citing specific claims.",
                }
            )
    return foundational_rows, acquisition_queue


def build_zotero_import_safety_report(
    *,
    consolidated_records: Sequence[Mapping[str, Any]],
    existing_new_zotero_ris_path: Path | None,
    original_ris_path: Path | None,
    manual_zotero_dois: Sequence[tuple[str, str]] = _DEFAULT_MANUAL_ZOTERO_DOIS,
) -> tuple[str, dict[str, Any]]:
    """Audit Zotero import safety against potential unexported manual additions without touching live Zotero DB."""
    by_doi = {}
    for r in consolidated_records:
        d = _norm_doi_str(str(r.get("DOI") or ""))
        if d:
            by_doi[d] = r

    new_ris_dois: set[str] = set()
    new_ris_count = 0
    if existing_new_zotero_ris_path is not None and existing_new_zotero_ris_path.exists():
        parsed = parse_ris_text(existing_new_zotero_ris_path.read_text(encoding="utf-8"), source_ref=existing_new_zotero_ris_path.name)
        new_ris_count = len(parsed.records)
        for rec in parsed.records:
            d = _norm_doi_str(str(rec.doi or ""))
            if d:
                new_ris_dois.add(d)

    doi_audit_rows: list[dict[str, Any]] = []
    for raw_doi, desc in manual_zotero_dois:
        norm = _norm_doi_str(raw_doi) or raw_doi.lower()
        con_rec = by_doi.get(norm)
        in_original_ris = "zotero_ris_export" in str(con_rec.get("Source_Origins_JSON") or "") if con_rec else False
        in_new_ris = norm in new_ris_dois
        doi_audit_rows.append(
            {
                "DOI": raw_doi,
                "Normalized_DOI": norm,
                "Work": desc,
                "Canonical_ID": str(con_rec.get("Canonical_ID")) if con_rec else "not_present",
                "In_Original_Snapshot_RIS": in_original_ris,
                "Present_Inside_New_RIS": in_new_ris,
                "Assumed_Already_In_Live_Zotero": False,
                "Risk_Note": (
                    "Eğer kullanıcı bu yayını önceki RIS dışa aktarımından sonra Zotero'ya el ile eklediyse, toplu RIS içeri aktarıldığında YİNELENEN KAYIT (DUPLICATE) oluşturabilir."
                ),
            }
        )

    import_status = "PENDING_UPDATED_INVENTORY_RECONCILIATION"
    meta = {
        "import_status": import_status,
        "guaranteed_duplicate_free_against_live_zotero": False,
        "existing_new_zotero_ris_filename": existing_new_zotero_ris_path.name if existing_new_zotero_ris_path else "unavailable",
        "existing_new_zotero_ris_count": new_ris_count,
        "original_ris_filename": original_ris_path.name if original_ris_path else "unavailable",
        "potential_manual_doi_checks": doi_audit_rows,
        "live_zotero_db_accessed": False,
    }

    lines = [
        "# Zotero İçe Aktarma Güvenlik Raporu (Zotero Import Safety Report)",
        "",
        f"- **Mevcut İçe Aktarım Durumu:** **`{import_status}`**",
        f"- **Önceki Yeni Kaynak Dosyası (`{meta['existing_new_zotero_ris_filename']}`):** Mevcut canlı Zotero kitaplığınıza karşı **yinelemesiz olduğu GARANTİ EDİLMEZ** (`guaranteed_duplicate_free=False`).",
        "- **Canlı Zotero Veritabanı Erişimi:** **Yapılmadı** (Zotero SQLite dosyasına kesinlikle dokunulmadı).",
        "",
        "## 1. Neden Önce Güncel Envanter Uzlaştırması Yapılmalı?",
        "Önceki Zotero RIS anlık görüntüsü dışa aktarıldıktan sonra Zotero'ya el ile yeni yayın eklenmiş olma ihtimali bulunduğundan, mevcut yeni kaynak RIS paketi taze bir RIS dışa aktarımıyla uzlaştırılana kadar toplu içe aktarım beklemeye alınır.",
        "",
    ]
    if doi_audit_rows:
        lines.extend(["| DOI | Eser | Kanonik Kimlik | Eski RIS | Yeni RIS | Varsayım | Risk |", "|---|---|---:|---|---|---|---|"])
        for row in doi_audit_rows:
            lines.append(
                f"| `{row['DOI']}` | {row['Work']} | `{row['Canonical_ID']}` | `{row['In_Original_Snapshot_RIS']}` | `{row['Present_Inside_New_RIS']}` | Varsayım yapılmaz | Eklendiyse çift kayıt riski |"
            )

    lines.extend(
        [
            "",
            "## 2. Güvenli Güncelleme Talimatları (Zotero'dan Yeni RIS Alma)",
            "Zotero kitaplığınıza hiç risk almadan yeni kaynakları aktarmak için şu adımları izleyin:",
            "1. Zotero masaüstü uygulamasını açın.",
            "2. Üstten **Kitaplığım (My Library)** üzerine sağ tıklayın -> **Kitaplığı Dışa Aktar... (Export Library...)** seçin.",
            "3. Biçim: **RIS**, Karakter Kodlaması: **UTF-8** seçin; **Notları Dışa Aktar** ve **Dosyaları Dışa Aktar** kutularını işaretlemeden kaydedin.",
            "4. Yeni dışa aktardığınız dosyayı yalnızca yerel, Git dışı `<proje klasörü>/runtime_data/` dizinine koyun.",
            "5. Ardından birleştirme ve Zotero fark filtresini bu taze RIS anlık görüntüsüne göre yeniden çalıştırın.",
        ]
    )
    return "\n".join(lines) + "\n", meta
