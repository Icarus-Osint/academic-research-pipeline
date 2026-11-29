"""Conservative academic deduplication engine with anti-transitive clique verification."""

from __future__ import annotations

import difflib
import re
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from academic_pipeline.identifiers import normalize_doi, normalize_handle, normalize_isbn, normalize_multilingual_title, normalize_urn
from academic_pipeline.schema_v2 import FieldSentinel, VersionType

_SENTINELS = {s.value for s in FieldSentinel}
_EDITION_RE = re.compile(r"\b(\d+(?:st|nd|rd|th)\s+ed(?:ition)?|yearbook\s+(19\d{2}|20\d{2}))\b", re.IGNORECASE)
_TRANSLATION_RE = re.compile(r"\b(translat\w*|tõlge|tulkoj\w*|verta\w*)\b", re.IGNORECASE)


class DuplicateDecision(str, Enum):
    CONFIRMED_DUPLICATE = "confirmed_duplicate"
    PROBABLE_DUPLICATE = "probable_duplicate"
    POSSIBLE_DUPLICATE_MANUAL_REVIEW = "possible_duplicate_manual_review"
    RELATED_DISTINCT_PUBLICATION = "related_distinct_publication"
    CONFLICTING_IDENTITY = "conflicting_identity"
    UNIQUE = "unique"


@dataclass(frozen=True)
class PairComparison:
    record_id_a: str
    record_id_b: str
    scope: str
    decision: DuplicateDecision
    match_level: str
    title_similarity: float
    rationale: str
    conflict_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DuplicateGroup:
    group_id: str
    decision: DuplicateDecision
    member_ids: tuple[str, ...]
    scope: str
    match_level: str
    rationale: str
    conflict_notes: tuple[str, ...] = ()
    blocked_reason: str | None = None


@dataclass(frozen=True)
class DeduplicationResult:
    total_input_records: int
    historical_count: int
    zotero_count: int
    scope_pair_counts: dict[str, dict[str, int]]
    confirmed_groups: tuple[DuplicateGroup, ...]
    probable_groups: tuple[DuplicateGroup, ...]
    possible_review_groups: tuple[DuplicateGroup, ...]
    related_distinct_groups: tuple[DuplicateGroup, ...]
    conflicting_groups: tuple[DuplicateGroup, ...]
    blocked_transitive_groups: tuple[DuplicateGroup, ...]
    unique_record_ids: tuple[str, ...]
    all_flagged_pairs: tuple[PairComparison, ...]


def _norm_title(title: str | None) -> str:
    _, nfc = normalize_multilingual_title(title or "")
    return nfc.lower().strip(" .\"'“”‘’")


def _extract_doi(rec: Mapping[str, Any]) -> str | None:
    raw = str(rec.get("DOI") or "").strip()
    if not raw or raw in _SENTINELS:
        return None
    res = normalize_doi(raw)
    return res.normalized if res.syntax_valid else None


def _extract_pid(rec: Mapping[str, Any]) -> tuple[str | None, str | None]:
    hdl = str(rec.get("Handle") or "").strip()
    urn = str(rec.get("URN") or "").strip()
    h_norm = None
    u_norm = None
    if hdl and hdl not in _SENTINELS:
        hr = normalize_handle(hdl)
        if hr.syntax_valid:
            h_norm = hr.normalized
    if urn and urn not in _SENTINELS:
        ur = normalize_urn(urn)
        if ur.syntax_valid:
            u_norm = ur.normalized
    return h_norm, u_norm


def _extract_isbn(rec: Mapping[str, Any]) -> str | None:
    raw = str(rec.get("ISBN") or "").strip()
    if not raw or raw in _SENTINELS:
        return None
    ir = normalize_isbn(raw)
    return ir.normalized if ir.syntax_valid else None


def _author_tokens(rec: Mapping[str, Any]) -> set[str]:
    raw = str(rec.get("Authors") or "").strip()
    if not raw or raw in _SENTINELS:
        return set()
    cleaned = re.sub(r"\([^)]*\)", "", raw).lower()
    return {tok for tok in re.findall(r"[a-zà-žа-яё]{3,}", cleaned) if tok not in {"and", "eds"}}


def _authors_compatible(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return (compatible, incomplete_on_one_side)."""
    ta = _author_tokens(rec_a)
    tb = _author_tokens(rec_b)
    if not ta or not tb:
        return True, True
    overlap = len(ta & tb)
    if overlap >= 1 and (overlap / min(len(ta), len(tb))) >= 0.4:
        return True, False
    return False, False


def _pair_scope(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> str:
    sa = str(rec_a.get("Source_Origin", ""))
    sb = str(rec_b.get("Source_Origin", ""))
    za = sa == "zotero_ris_export"
    zb = sb == "zotero_ris_export"
    if not za and not zb:
        return "historical_internal"
    if za and zb:
        return "zotero_internal"
    return "cross_library"


def _edition_or_series_conflict(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> str | None:
    ta = _norm_title(str(rec_a.get("Title") or ""))
    tb = _norm_title(str(rec_b.get("Title") or ""))
    ed_a = [m.group(0).lower() for m in _EDITION_RE.finditer(ta)]
    ed_b = [m.group(0).lower() for m in _EDITION_RE.finditer(tb)]
    if ed_a and ed_b and ed_a != ed_b:
        return f"distinct_edition_or_yearbook: {ed_a} vs {ed_b}"
    if bool(ed_a) != bool(ed_b):
        return "edition_marker_on_single_side"
    tr_a = bool(_TRANSLATION_RE.search(ta))
    tr_b = bool(_TRANSLATION_RE.search(tb))
    if tr_a != tr_b:
        return "translation_vs_original"
    return None


def _version_or_type_conflict(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> tuple[str | None, bool]:
    """Return (conflict_description, is_stub_electronic_vs_article)."""
    va = str(rec_a.get("Version_Type") or "")
    vb = str(rec_b.get("Version_Type") or "")
    pa = str(rec_a.get("Publication_Type") or "")
    pb = str(rec_b.get("Publication_Type") or "")

    # One book review vs non-review is a strict identity boundary
    if (va == VersionType.BOOK_REVIEW.value) != (vb == VersionType.BOOK_REVIEW.value):
        return "book_review_vs_original_work", False
    # Preprint/working paper vs published version is distinct unless manually linked
    if (va == VersionType.PREPRINT_OR_WORKING_PAPER.value) != (vb == VersionType.PREPRINT_OR_WORKING_PAPER.value):
        return "preprint_vs_published_version", False
    if {pa, pb} == {"Book", "Book Chapter"}:
        return "book_vs_book_chapter", False
    # Zotero RIS Electronic Resource DOI stub (missing authors/year) vs Journal Article
    stub_pairs = {pa, pb} == {"Electronic Resource", "Journal Article"} and (
        not _author_tokens(rec_a) or not _author_tokens(rec_b)
    )
    if stub_pairs:
        return None, True
    if pa and pb and pa != pb:
        return f"publication_type_mismatch: {pa} vs {pb}", False
    return None, False


def compare_records(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> PairComparison:
    """Apply conservative 6-level matching hierarchy to compare two v2 records."""
    id_a = str(rec_a["Record_ID"])
    id_b = str(rec_b["Record_ID"])
    scope = _pair_scope(rec_a, rec_b)

    ta = _norm_title(str(rec_a.get("Title") or ""))
    tb = _norm_title(str(rec_b.get("Title") or ""))
    title_sim = difflib.SequenceMatcher(None, ta, tb).ratio() if (ta and tb) else 0.0

    doi_a = _extract_doi(rec_a)
    doi_b = _extract_doi(rec_b)
    hdl_a, urn_a = _extract_pid(rec_a)
    hdl_b, urn_b = _extract_pid(rec_b)
    isbn_a = _extract_isbn(rec_a)
    isbn_b = _extract_isbn(rec_b)

    auth_ok, auth_incomplete = _authors_compatible(rec_a, rec_b)
    ed_conflict = _edition_or_series_conflict(rec_a, rec_b)
    type_conflict, is_elec_stub = _version_or_type_conflict(rec_a, rec_b)

    ya = str(rec_a.get("Canonical_Year") or "")
    yb = str(rec_b.get("Canonical_Year") or "")
    both_years = ya not in _SENTINELS and yb not in _SENTINELS and bool(ya) and bool(yb)
    year_diff = both_years and ya != yb

    notes: list[str] = []
    if year_diff:
        notes.append(f"year_variance: {ya} vs {yb}")
    if auth_incomplete:
        notes.append("author_metadata_incomplete_on_one_side")
    if is_elec_stub:
        notes.append("electronic_stub_vs_full_journal_record")
    if ed_conflict:
        notes.append(ed_conflict)
    if type_conflict:
        notes.append(type_conflict)

    # 1. Exact Normalized DOI (always checked for major title/author/type/edition conflicts)
    if doi_a and doi_b and doi_a == doi_b:
        if title_sim < 0.70 or not auth_ok or ed_conflict is not None or type_conflict is not None:
            notes.append(f"title_sim={title_sim:.3f}")
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.CONFLICTING_IDENTITY,
                match_level="level_1_exact_doi_conflict",
                title_similarity=round(title_sim, 4),
                rationale="Shared DOI but conflicting title, author, edition, or publication/version type; refused auto-merge.",
                conflict_notes=tuple(notes),
            )
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.CONFIRMED_DUPLICATE,
            match_level="level_1_exact_doi",
            title_similarity=round(title_sim, 4),
            rationale=f"Exact normalized DOI match ({doi_a}) with compatible title, authors, and publication type.",
            conflict_notes=tuple(notes),
        )

    # 2. Verified Persistent Identifiers (Handle or URN)
    pid_match = (hdl_a and hdl_b and hdl_a == hdl_b) or (urn_a and urn_b and urn_a == urn_b)
    if pid_match:
        if title_sim < 0.75 or not auth_ok or ed_conflict is not None or type_conflict is not None:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.CONFLICTING_IDENTITY,
                match_level="level_2_pid_conflict",
                title_similarity=round(title_sim, 4),
                rationale="Shared repository Handle/URN with major metadata conflict; refused auto-merge.",
                conflict_notes=tuple(notes),
            )
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.CONFIRMED_DUPLICATE,
            match_level="level_2_persistent_id",
            title_similarity=round(title_sim, 4),
            rationale="Exact normalized Handle/URN match with compatible title and authors.",
            conflict_notes=tuple(notes),
        )

    # 3. ISBN and edition check
    if isbn_a and isbn_b and isbn_a == isbn_b:
        if ed_conflict or type_conflict or title_sim < 0.75:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.RELATED_DISTINCT_PUBLICATION,
                match_level="level_3_isbn_distinct_edition_or_chapter",
                title_similarity=round(title_sim, 4),
                rationale="Shared ISBN across distinct edition, book chapter, or diverging metadata; kept separate.",
                conflict_notes=tuple(notes),
            )
        if not auth_ok:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.CONFLICTING_IDENTITY,
                match_level="level_3_isbn_author_conflict",
                title_similarity=round(title_sim, 4),
                rationale="Shared ISBN with conflicting author strings.",
                conflict_notes=tuple(notes),
            )
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.CONFIRMED_DUPLICATE,
            match_level="level_3_isbn_compatible_edition",
            title_similarity=round(title_sim, 4),
            rationale=f"Exact normalized ISBN match ({isbn_a}) with compatible title, authors, and edition.",
            conflict_notes=tuple(notes),
        )

    # Guardrail: Distinct annual yearbooks/editions/preprints/translations/reviews on title similarity
    book_review_pair = type_conflict == "book_review_vs_original_work" and (
        title_sim >= 0.70 and bool(ta and tb and (ta in tb or tb in ta))
    )
    if book_review_pair or (
        title_sim >= 0.85
        and (
            ed_conflict is not None
            or type_conflict in {
                "book_review_vs_original_work",
                "preprint_vs_published_version",
                "book_vs_book_chapter",
            }
        )
    ):
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.RELATED_DISTINCT_PUBLICATION,
            match_level="distinction_guardrail",
            title_similarity=round(title_sim, 4),
            rationale="Related series/edition/translation/preprint/review detected; kept separate from canonical merging.",
            conflict_notes=tuple(notes),
        )

    # 4 & 5. Exact normalized title + author/year/venue vs incomplete stub review
    if ta and tb and ta == tb:
        # Incompatible differing DOIs on same title require conflict review
        if doi_a and doi_b and doi_a != doi_b:
            notes.append(f"distinct_dois: {doi_a} vs {doi_b}")
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.RELATED_DISTINCT_PUBLICATION,
                match_level="level_4_distinct_doi_versions",
                title_similarity=1.0,
                rationale="Identical title with two distinct DOIs; kept separate as distinct versions or outputs.",
                conflict_notes=tuple(notes),
            )
        if not auth_ok or year_diff:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW,
                match_level="level_4_exact_title_metadata_conflict",
                title_similarity=1.0,
                rationale="Identical title with conflicting author/year metadata; queued for manual review.",
                conflict_notes=tuple(notes),
            )
        if type_conflict is not None:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW,
                match_level="level_4_exact_title_type_diff",
                title_similarity=1.0,
                rationale="Identical title (e.g. Zotero stub vs report) with different publication types; requires manual verification.",
                conflict_notes=tuple(notes),
            )
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.PROBABLE_DUPLICATE,
            match_level="level_4_title_author_type_match",
            title_similarity=1.0,
            rationale="Exact normalized title with compatible author/type without shared persistent DOI; held as probable duplicate pending human confirmation.",
            conflict_notes=tuple(notes),
        )

    # 6. Fuzzy title similarity as review candidate only
    if title_sim >= 0.85:
        if doi_a and doi_b and doi_a != doi_b:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.RELATED_DISTINCT_PUBLICATION,
                match_level="level_6_fuzzy_distinct_dois",
                title_similarity=round(title_sim, 4),
                rationale="High fuzzy title similarity with distinct DOIs; treated as distinct related works.",
                conflict_notes=tuple(notes),
            )
        if auth_ok and not year_diff and type_conflict is None:
            return PairComparison(
                record_id_a=id_a,
                record_id_b=id_b,
                scope=scope,
                decision=DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW,
                match_level="level_6_fuzzy_title_review",
                title_similarity=round(title_sim, 4),
                rationale="High fuzzy title similarity (>=0.85); review candidate only (never auto-merged).",
                conflict_notes=tuple(notes),
            )
        return PairComparison(
            record_id_a=id_a,
            record_id_b=id_b,
            scope=scope,
            decision=DuplicateDecision.RELATED_DISTINCT_PUBLICATION,
            match_level="level_6_fuzzy_distinct_works",
            title_similarity=round(title_sim, 4),
            rationale="High fuzzy title similarity across distinct publication years/types; kept separate.",
            conflict_notes=tuple(notes),
        )

    return PairComparison(
        record_id_a=id_a,
        record_id_b=id_b,
        scope=scope,
        decision=DuplicateDecision.UNIQUE,
        match_level="no_match",
        title_similarity=round(title_sim, 4),
        rationale="Distinct bibliographic records.",
    )


def run_deduplication(records: Sequence[Mapping[str, Any]]) -> DeduplicationResult:
    """Run pairwise conservative deduplication across historical, Zotero, and cross-library scopes."""
    sorted_recs = sorted(records, key=lambda r: str(r["Record_ID"]))
    hist_count = sum(1 for r in sorted_recs if str(r.get("Source_Origin")) != "zotero_ris_export")
    zot_count = len(sorted_recs) - hist_count

    scope_pair_counts: dict[str, dict[str, int]] = {
        "historical_internal": defaultdict(int),
        "zotero_internal": defaultdict(int),
        "cross_library": defaultdict(int),
    }

    flagged_pairs: list[PairComparison] = []
    confirmed_adj: dict[str, set[str]] = defaultdict(set)
    confirmed_pairs_map: dict[tuple[str, str], PairComparison] = {}
    blocking_pairs_map: dict[tuple[str, str], PairComparison] = {}

    for i in range(len(sorted_recs)):
        for j in range(i + 1, len(sorted_recs)):
            comp = compare_records(sorted_recs[i], sorted_recs[j])
            if comp.decision == DuplicateDecision.UNIQUE:
                continue
            scope_pair_counts[comp.scope][comp.decision.value] += 1
            flagged_pairs.append(comp)
            key = (min(comp.record_id_a, comp.record_id_b), max(comp.record_id_a, comp.record_id_b))
            if comp.decision == DuplicateDecision.CONFIRMED_DUPLICATE:
                confirmed_adj[comp.record_id_a].add(comp.record_id_b)
                confirmed_adj[comp.record_id_b].add(comp.record_id_a)
                confirmed_pairs_map[key] = comp
            elif comp.decision in {DuplicateDecision.CONFLICTING_IDENTITY, DuplicateDecision.RELATED_DISTINCT_PUBLICATION}:
                blocking_pairs_map[key] = comp

    # Build strict cliques for confirmed duplicates (anti-transitive cluster protection)
    visited: set[str] = set()
    confirmed_groups: list[DuplicateGroup] = []
    blocked_transitive_groups: list[DuplicateGroup] = []
    merged_member_ids: set[str] = set()

    for rec in sorted_recs:
        rid = str(rec["Record_ID"])
        if rid in visited or rid not in confirmed_adj:
            continue
        # BFS component over CONFIRMED_DUPLICATE edges
        queue = [rid]
        comp_nodes: set[str] = set()
        while queue:
            cur = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            comp_nodes.add(cur)
            for nb in sorted(confirmed_adj[cur]):
                if nb not in visited:
                    queue.append(nb)

        ordered_nodes = tuple(sorted(comp_nodes))
        # Verify complete clique & zero internal conflicting/distinct edges
        is_complete_clique = True
        conflict_notes: list[str] = []
        levels: set[str] = set()
        for idx_a in range(len(ordered_nodes)):
            for idx_b in range(idx_a + 1, len(ordered_nodes)):
                pair_k = (ordered_nodes[idx_a], ordered_nodes[idx_b])
                if pair_k not in confirmed_pairs_map or pair_k in blocking_pairs_map:
                    is_complete_clique = False
                else:
                    pc = confirmed_pairs_map[pair_k]
                    levels.add(pc.match_level)
                    conflict_notes.extend(pc.conflict_notes)

        scopes_present = {
            confirmed_pairs_map[(ordered_nodes[a], ordered_nodes[b])].scope
            for a in range(len(ordered_nodes))
            for b in range(a + 1, len(ordered_nodes))
            if (ordered_nodes[a], ordered_nodes[b]) in confirmed_pairs_map
        }
        scope_label = ",".join(sorted(scopes_present)) or "mixed"

        if is_complete_clique:
            gid = f"GRP_CONF_{len(confirmed_groups) + 1:03d}"
            confirmed_groups.append(
                DuplicateGroup(
                    group_id=gid,
                    decision=DuplicateDecision.CONFIRMED_DUPLICATE,
                    member_ids=ordered_nodes,
                    scope=scope_label,
                    match_level=";".join(sorted(levels)),
                    rationale="Complete clique of confirmed persistent-identifier duplicates with zero identity conflicts.",
                    conflict_notes=tuple(sorted(set(conflict_notes))),
                )
            )
            merged_member_ids.update(ordered_nodes)
        else:
            gid = f"GRP_BLOCKED_{len(blocked_transitive_groups) + 1:03d}"
            blocked_transitive_groups.append(
                DuplicateGroup(
                    group_id=gid,
                    decision=DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW,
                    member_ids=ordered_nodes,
                    scope=scope_label,
                    match_level="transitive_cluster_check",
                    rationale="Refused unsafe transitive merge because pairwise clique contains unconfirmed or conflicting edges.",
                    conflict_notes=tuple(sorted(set(conflict_notes))),
                    blocked_reason="unsafe_transitive_cluster_blocked",
                )
            )

    def _pair_to_group(prefix: str, target_dec: DuplicateDecision) -> tuple[DuplicateGroup, ...]:
        matching = [p for p in flagged_pairs if p.decision == target_dec]
        out: list[DuplicateGroup] = []
        for idx, p in enumerate(matching, start=1):
            out.append(
                DuplicateGroup(
                    group_id=f"{prefix}_{idx:03d}",
                    decision=p.decision,
                    member_ids=(p.record_id_a, p.record_id_b),
                    scope=p.scope,
                    match_level=p.match_level,
                    rationale=p.rationale,
                    conflict_notes=p.conflict_notes,
                )
            )
        return tuple(out)

    probable_groups = _pair_to_group("GRP_PROB", DuplicateDecision.PROBABLE_DUPLICATE)
    possible_groups = _pair_to_group("GRP_POSS", DuplicateDecision.POSSIBLE_DUPLICATE_MANUAL_REVIEW)
    related_groups = _pair_to_group("GRP_REL", DuplicateDecision.RELATED_DISTINCT_PUBLICATION)
    conflicting_groups = _pair_to_group("GRP_CONFL", DuplicateDecision.CONFLICTING_IDENTITY)

    flagged_member_ids = {rid for p in flagged_pairs for rid in (p.record_id_a, p.record_id_b)}
    unique_ids = tuple(str(r["Record_ID"]) for r in sorted_recs if str(r["Record_ID"]) not in flagged_member_ids)

    clean_scope_counts = {k: dict(v) for k, v in scope_pair_counts.items()}
    return DeduplicationResult(
        total_input_records=len(sorted_recs),
        historical_count=hist_count,
        zotero_count=zot_count,
        scope_pair_counts=clean_scope_counts,
        confirmed_groups=tuple(confirmed_groups),
        probable_groups=probable_groups,
        possible_review_groups=possible_groups,
        related_distinct_groups=related_groups,
        conflicting_groups=conflicting_groups,
        blocked_transitive_groups=tuple(blocked_transitive_groups),
        unique_record_ids=unique_ids,
        all_flagged_pairs=tuple(flagged_pairs),
    )
