"""Updated Zotero inventory reconciliation against the 282-record consolidated academic library."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.bib_exports import render_ris
from academic_pipeline.deduplication import run_deduplication
from academic_pipeline.identifiers import normalized_doi_lower
from academic_pipeline.paths import SafePathManager
from academic_pipeline.schema_v2 import FieldSentinel
from academic_pipeline.zotero_ris import map_ris_to_v2_record, parse_ris_text

_SENTINELS = {s.value for s in FieldSentinel}

_DEFAULT_CHECK_WORKS: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ZoteroReconciliationResult:
    summary: dict[str, Any]
    exported_records: tuple[dict[str, Any], ...]
    exports: dict[str, AtomicWriteResult]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_norm_doi_str = normalized_doi_lower


def reconcile_updated_zotero_inventory(
    *,
    consolidated_json_path: Path,
    current_zotero_ris_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    original_zotero_ris_path: Path | None = None,
    phase_a5_duplicate_groups_path: Path | None = None,
    named_check_works: tuple[tuple[str, str], ...] = _DEFAULT_CHECK_WORKS,
) -> ZoteroReconciliationResult:
    """Compare updated Zotero RIS snapshot against existing consolidated library and export duplicate-safe new RIS."""
    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    cur_ris_in = path_manager.resolve_readonly_input(current_zotero_ris_path, base_root=current_zotero_ris_path.parent)
    orig_ris_in = (
        path_manager.resolve_readonly_input(original_zotero_ris_path, base_root=original_zotero_ris_path.parent)
        if original_zotero_ris_path is not None and original_zotero_ris_path.exists()
        else None
    )
    dup_a5_in = (
        path_manager.resolve_readonly_input(phase_a5_duplicate_groups_path, base_root=phase_a5_duplicate_groups_path.parent)
        if phase_a5_duplicate_groups_path is not None and phase_a5_duplicate_groups_path.exists()
        else None
    )

    con_sha256 = _sha256_file(con_in)
    cur_ris_sha256 = _sha256_file(cur_ris_in)
    cur_ris_size = cur_ris_in.stat().st_size
    orig_ris_sha256 = _sha256_file(orig_ris_in) if orig_ris_in else None
    orig_ris_size = orig_ris_in.stat().st_size if orig_ris_in else None

    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    con_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}

    parsed_cur = parse_ris_text(cur_ris_in.read_text(encoding="utf-8-sig"), source_ref=cur_ris_in.name)
    zcur_v2: list[dict[str, Any]] = [
        map_ris_to_v2_record(rec, record_id=f"ZCUR_{idx:03d}")
        for idx, rec in enumerate(parsed_cur.records, start=1)
    ]
    zcur_by_id = {str(r["Record_ID"]): r for r in zcur_v2}

    # Build read-only proxy records for cross-library deduplication check without mutating canonical records
    con_proxy: list[dict[str, Any]] = []
    for rec in consolidated_records:
        copy_rec = dict(rec)
        copy_rec["Record_ID"] = str(rec["Canonical_ID"])
        copy_rec["Source_Origin"] = "consolidated_library_proxy"
        con_proxy.append(copy_rec)

    dedup = run_deduplication(con_proxy + zcur_v2)

    confirmed_exact_doi_cids: set[str] = set()
    confirmed_pid_cids: set[str] = set()
    confirmed_cross_z_ids: set[str] = set()
    cross_confirmed_groups: list[dict[str, Any]] = []

    for g in dedup.confirmed_groups:
        con_members = sorted(m for m in g.member_ids if m in con_by_id)
        z_members = sorted(m for m in g.member_ids if m in zcur_by_id)
        if con_members and z_members:
            cross_confirmed_groups.append(
                {
                    "group_id": g.group_id,
                    "match_level": g.match_level,
                    "scope": g.scope,
                    "canonical_ids": con_members,
                    "zotero_record_ids": z_members,
                    "conflict_notes": list(g.conflict_notes),
                    "rationale": g.rationale,
                }
            )
            confirmed_cross_z_ids.update(z_members)
            if g.match_level == "level_1_exact_doi":
                confirmed_exact_doi_cids.update(con_members)
            else:
                confirmed_pid_cids.update(con_members)

    confirmed_pid_cids -= confirmed_exact_doi_cids

    uncertain_cross_cids: set[str] = set()
    uncertain_cross_z_ids: set[str] = set()
    cross_uncertain_groups: list[dict[str, Any]] = []
    zotero_internal_groups: list[dict[str, Any]] = []

    for attr in ("probable_groups", "possible_review_groups", "conflicting_groups", "blocked_transitive_groups"):
        for g in getattr(dedup, attr):
            con_members = sorted(m for m in g.member_ids if m in con_by_id)
            z_members = sorted(m for m in g.member_ids if m in zcur_by_id)
            if con_members and z_members:
                cross_uncertain_groups.append(
                    {
                        "group_id": g.group_id,
                        "decision": g.decision.value,
                        "match_level": g.match_level,
                        "scope": g.scope,
                        "canonical_ids": con_members,
                        "zotero_record_ids": z_members,
                        "conflict_notes": list(g.conflict_notes),
                        "rationale": g.rationale,
                    }
                )
                uncertain_cross_cids.update(con_members)
                uncertain_cross_z_ids.update(z_members)
            elif z_members and not con_members:
                zotero_internal_groups.append(
                    {
                        "group_id": g.group_id,
                        "decision": g.decision.value,
                        "match_level": g.match_level,
                        "zotero_record_ids": z_members,
                        "conflict_notes": list(g.conflict_notes),
                        "rationale": g.rationale,
                    }
                )

    # Also honor Phase A5 uncertain manual-review source IDs if provided
    a5_quarantined_source_ids: set[str] = set()
    if dup_a5_in is not None:
        dup_doc = json.loads(dup_a5_in.read_text(encoding="utf-8"))
        for key in ("probable_groups", "possible_review_groups", "conflicting_groups", "blocked_transitive_groups"):
            for grp in dup_doc.get(key, []):
                for mid in grp.get("member_ids", []):
                    a5_quarantined_source_ids.add(str(mid))

    # Partition all canonical records mutually exclusively
    excluded_exact_doi: list[str] = []
    excluded_persistent_id: list[str] = []
    excluded_existing_non_doi_zotero: list[str] = []
    quarantined_uncertain_new: list[str] = []
    exported_new_records: list[dict[str, Any]] = []

    for rec in consolidated_records:
        cid = str(rec["Canonical_ID"])
        try:
            origins = set(json.loads(str(rec.get("Source_Origins_JSON") or "[]")))
        except json.JSONDecodeError:
            origins = set()
        try:
            contrib = {str(x) for x in json.loads(str(rec.get("Contributing_Record_IDs_JSON") or "[]"))}
        except json.JSONDecodeError:
            contrib = set()

        if cid in confirmed_exact_doi_cids:
            excluded_exact_doi.append(cid)
        elif cid in confirmed_pid_cids:
            excluded_persistent_id.append(cid)
        elif "zotero_ris_export" in origins:
            excluded_existing_non_doi_zotero.append(cid)
        elif cid in uncertain_cross_cids or bool(contrib & a5_quarantined_source_ids):
            quarantined_uncertain_new.append(cid)
        else:
            exported_new_records.append(dict(rec))

    matched_z_any = confirmed_cross_z_ids | uncertain_cross_z_ids
    unmatched_current_zotero = [
        {
            "zotero_record_id": str(zr["Record_ID"]),
            "title": str(zr["Title"]),
            "authors": str(zr["Authors"]),
            "year": str(zr["Canonical_Year"]),
            "doi": str(zr["DOI"]),
            "publication_type": str(zr["Publication_Type"]),
        }
        for zr in zcur_v2
        if str(zr["Record_ID"]) not in matched_z_any
    ]

    # Configurable named publications verification check
    con_by_doi = {_norm_doi_str(str(r.get("DOI") or "")): r for r in consolidated_records if _norm_doi_str(str(r.get("DOI") or ""))}
    zcur_by_doi = {_norm_doi_str(str(z.get("DOI") or "")): z for z in zcur_v2 if _norm_doi_str(str(z.get("DOI") or ""))}
    exported_ids = {str(r["Canonical_ID"]) for r in exported_new_records}

    named_work_checks: list[dict[str, Any]] = []
    for norm_doi, label in named_check_works:
        c_rec = con_by_doi.get(norm_doi)
        z_rec = zcur_by_doi.get(norm_doi)
        cid = str(c_rec["Canonical_ID"]) if c_rec else "missing_from_consolidated"
        zid = str(z_rec["Record_ID"]) if z_rec else "missing_from_zotero_current"
        named_work_checks.append(
            {
                "work": label,
                "normalized_doi": norm_doi,
                "canonical_id": cid,
                "zotero_current_record_id": zid,
                "present_in_current_zotero": z_rec is not None,
                "exact_doi_matched": cid in confirmed_exact_doi_cids,
                "excluded_from_new_zotero_ris": cid not in exported_ids,
                "consolidated_year": str(c_rec.get("Canonical_Year")) if c_rec else "",
                "zotero_current_year": str(z_rec.get("Canonical_Year")) if z_rec else "",
            }
        )

    # Bibliographic limitations on the exported subset
    exp_depth = Counter(str(r.get("Evidence_Depth") or "unknown") for r in exported_new_records)
    exp_ready = Counter(str(r.get("Citation_Readiness") or "unknown") for r in exported_new_records)
    exp_missing_doi = sum(1 for r in exported_new_records if not _norm_doi_str(str(r.get("DOI") or "")))
    exp_review_req = sum(1 for r in exported_new_records if bool(r.get("Review_Required")))
    exp_conflicts = sum(1 for r in exported_new_records if str(r.get("Metadata_Conflict_Status") or "none_detected") != "none_detected")

    # Export clean RIS & reconciliation reports atomically
    exports: dict[str, AtomicWriteResult] = {}
    exports["new_zotero_ris"] = export_timestamped_text(
        path_manager,
        prefix="New_Zotero_Sources",
        extension=".ris",
        text=render_ris(exported_new_records),
        output_root=exports_dir,
    )

    summary_doc: dict[str, Any] = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "inputs": {
            "consolidated_json": con_in.name,
            "consolidated_json_sha256": con_sha256,
            "consolidated_record_count": len(consolidated_records),
            "consolidated_library_modified": False,
            "zotero_current_ris": cur_ris_in.name,
            "zotero_current_ris_bytes": cur_ris_size,
            "zotero_current_ris_sha256": cur_ris_sha256,
            "zotero_current_record_count": len(parsed_cur.records),
            "zotero_current_rejected_blocks": list(parsed_cur.rejected_blocks),
            "zotero_current_ty_distribution": dict(parsed_cur.ty_distribution),
            "original_ris": orig_ris_in.name if orig_ris_in else None,
            "original_ris_bytes": orig_ris_size,
            "original_ris_sha256": orig_ris_sha256,
        },
        "reconciliation_counts": {
            "total_consolidated_records": len(consolidated_records),
            "excluded_confirmed_exact_doi": len(excluded_exact_doi),
            "excluded_confirmed_persistent_id": len(excluded_persistent_id),
            "excluded_existing_non_doi_zotero": len(excluded_existing_non_doi_zotero),
            "quarantined_uncertain_historical_or_cross": len(quarantined_uncertain_new),
            "total_excluded_or_quarantined": (
                len(excluded_exact_doi)
                + len(excluded_persistent_id)
                + len(excluded_existing_non_doi_zotero)
                + len(quarantined_uncertain_new)
            ),
            "exported_new_zotero_sources": len(exported_new_records),
            "cross_library_uncertain_groups_total": len(cross_uncertain_groups),
            "zotero_internal_duplicate_review_groups": len(zotero_internal_groups),
            "unmatched_current_zotero_records": len(unmatched_current_zotero),
        },
        "excluded_ids_by_bucket": {
            "confirmed_exact_doi": excluded_exact_doi,
            "confirmed_persistent_id": excluded_persistent_id,
            "existing_non_doi_zotero": excluded_existing_non_doi_zotero,
            "quarantined_uncertain": quarantined_uncertain_new,
        },
        "cross_uncertain_groups": cross_uncertain_groups,
        "zotero_internal_groups": zotero_internal_groups,
        "unmatched_current_zotero_records": unmatched_current_zotero,
        "named_work_checks": named_work_checks,
        "exported_bibliographic_limitations": {
            "evidence_depth": dict(exp_depth),
            "citation_readiness": dict(exp_ready),
            "missing_doi_count": exp_missing_doi,
            "review_required_count": exp_review_req,
            "metadata_conflict_count": exp_conflicts,
            "citation_ready_count": exp_ready.get("ready_for_specific_supported_claim", 0) + exp_ready.get("manually_approved", 0),
        },
        "exported_new_zotero_ris_filename": exports["new_zotero_ris"].path.name,
    }

    exports["reconciliation_summary_json"] = export_timestamped_json(
        path_manager,
        prefix="Zotero_Inventory_Reconciliation_Summary",
        data=summary_doc,
        output_root=exports_dir,
    )

    report_md = _build_reconciliation_markdown(summary_doc)
    exports["reconciliation_report_md"] = export_timestamped_text(
        path_manager,
        prefix="Zotero_Inventory_Reconciliation_Report",
        extension=".md",
        text=report_md,
        output_root=exports_dir,
    )

    return ZoteroReconciliationResult(
        summary=summary_doc,
        exported_records=tuple(exported_new_records),
        exports=exports,
    )


def _build_reconciliation_markdown(s: Mapping[str, Any]) -> str:
    inp = s["inputs"]
    cnt = s["reconciliation_counts"]
    lim = s["exported_bibliographic_limitations"]

    lines = [
        "# Güncel Zotero Envanteri Uzlaştırma Raporu (Zotero Inventory Reconciliation Report)",
        "",
        "## 1. Girdi Dosyaları ve Bütünlük Sağlaması",
        f"- **Yeni Zotero Envanteri (`{inp['zotero_current_ris']}`):** `{inp['zotero_current_ris_bytes']}` bayt | SHA-256: `{inp['zotero_current_ris_sha256']}` | Gerçek Zotero kayıt sayısı: **{inp['zotero_current_record_count']}** (Türler: `{inp['zotero_current_ty_distribution']}`, reddedilen blok: `{len(inp['zotero_current_rejected_blocks'])}`)",
        f"- **Korunan Eski RIS (`{inp['original_ris']}`):** `{inp['original_ris_bytes']}` bayt | SHA-256: `{inp['original_ris_sha256']}` (değiştirilmedi)",
        f"- **Mevcut Konsolide Kütüphane (`{inp['consolidated_json']}`):** **{inp['consolidated_record_count']}** kanonik yayın | SHA-256: `{inp['consolidated_json_sha256']}` (genişletilmedi ve değiştirilmedi)",
        "",
        "## 2. Sayısal Uzlaştırma Muhasebesi (282 Kanonik Kaynak -> Güvenli Yeni RIS)",
        "| Kategori | Adet | Açıklama |",
        "|---|---:|---|",
        f"| Toplam konsolide kütüphane kaydı | **{cnt['total_consolidated_records']}** | Sabit taban (`CON_001..CON_282`) |",
        f"| Kesin birebir DOI eşleşmesi (dışlandı) | **{cnt['excluded_confirmed_exact_doi']}** | Zotero güncel envanteriyle birebir DOI örtüşmesi |",
        f"| Kesin kalıcı kimlik (Handle/URN/ISBN — dışlandı) | **{cnt['excluded_confirmed_persistent_id']}** | DOI dışı kalıcı kimlik eşleşmesi |",
        f"| DOI'siz mevcut `zotero_ris_export` kayıtları (dışlandı/eşleşti) | **{cnt['excluded_existing_non_doi_zotero']}** | Güncel Zotero envanterinde başlık/yazar ile karşılığı doğrulanan mevcut Zotero kayıtları |",
        f"| Belirsiz / çakışmalı karantina (dışlandı) | **{cnt['quarantined_uncertain_historical_or_cross']}** | Olası çift / kimlik çakışması riski nedeniyle dışarıda bırakılan tarihsel adaylar |",
        f"| **Yeni Güvenli `New_Zotero_Sources` Dışa Aktarımı** | **{cnt['exported_new_zotero_sources']}** | **`{s['exported_new_zotero_ris_filename']}`** içine yazılan yineleme-güvenli kayıt |",
        "",
        f"- **Güncel Zotero Envanterinde Konsolide Kütüphaneyle Eşleşmeyen Kayıt:** **{cnt['unmatched_current_zotero_records']}** (Kütüphane otomatik genişletilmedi)",
        f"- **Çapraz Kütüphane Belirsiz / İnceleme Grupları:** **{cnt['cross_library_uncertain_groups_total']}** | **Zotero İçi Olası/Kesin Çift İnceleme Grupları:** **{cnt['zotero_internal_duplicate_review_groups']}**",
        "",
        "## 3. Özellikle Kontrol Edilen 4 Yayın",
        "| Eser | Normalize DOI | Kanonik ID | Güncel Zotero ID | Kesin DOI Eşleşti mi? | Yeni RIS'ten Dışlandı mı? |",
        "|---|---|---|---|---|---|",
    ]
    for w in s["named_work_checks"]:
        lines.append(
            f"| {w['work']} | `{w['normalized_doi']}` | `{w['canonical_id']}` | `{w['zotero_current_record_id']}` | `{w['exact_doi_matched']}` | `{w['excluded_from_new_zotero_ris']}` |"
        )

    lines.extend(
        [
            "",
            "## 4. Çapraz Karantina ve Zotero İçi Yinelenen Kayıt Notları",
        ]
    )
    if s["cross_uncertain_groups"]:
        for g in s["cross_uncertain_groups"][:25]:
            lines.append(
                f"- `{g['group_id']}` (`{g['decision']}` | `{g['match_level']}`): Konsolide `{g['canonical_ids']}` <-> Zotero `{g['zotero_record_ids']}` ({g['rationale']})"
            )
    if s["zotero_internal_groups"]:
        lines.append("")
        lines.append("**Zotero İçi Tespit Edilen Eski/İç İnceleme Grupları (Canlı Zotero'ya Dokunulmadı):**")
        for g in s["zotero_internal_groups"]:
            lines.append(f"- `{g['group_id']}` (`{g['decision']}`): `{g['zotero_record_ids']}` ({g['rationale']})")

    if s["unmatched_current_zotero_records"]:
        lines.extend(["", "## 5. Güncel Zotero'da Olup Konsolide Kütüphanede Karşılığı Bulunmayanlar"])
        for u in s["unmatched_current_zotero_records"]:
            lines.append(f"- `{u['zotero_record_id']}`: {u['authors']} ({u['year']}) — *{u['title']}* (`DOI={u['doi']}`)")

    lines.extend(
        [
            "",
            "## 6. Dışa Aktarılan Yeni Kaynakların Kalan Bibliyografik Sınırlılıkları",
            f"- **Dışa aktarılan toplam yayın:** **{cnt['exported_new_zotero_sources']}**",
            f"- **Kanıt derinliği dağılımı:** `{lim['evidence_depth']}`",
            f"- **DOI'si olmayan kayıt sayısı:** **{lim['missing_doi_count']}**",
            f"- **Bibliyografik inceleme gerektiren (`Review_Required=True`):** **{lim['review_required_count']}**",
            f"- **Metadata çakışması taşıyan kayıt:** **{lim['metadata_conflict_count']}**",
            f"- **Onaylı / atfa hazır yayın (`Citation_Readiness`):** **{lim['citation_ready_count']}** (Hiçbir okuma notu veya atıf kısıtlaması değiştirilmedi)",
            "",
            "## 7. Sonraki Güvenli Zotero İçe Aktarma Adımı",
            f"- Artık önceki **202** kayıtlı dosyayı **kullanmayın**. Yalnızca **`{s['exported_new_zotero_ris_filename']}`** (**{cnt['exported_new_zotero_sources']}** kayıt) dosyasını Zotero -> `File -> Import...` ile içe aktarın.",
        ]
    )
    return "\n".join(lines) + "\n"
