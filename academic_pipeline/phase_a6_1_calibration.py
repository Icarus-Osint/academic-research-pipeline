"""Phase A6.1 orchestrator: calibrated Core 40, thematic audit, protected reading progress, and Zotero safety."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from academic_pipeline.atomic_io import (
    AtomicWriteResult,
    export_timestamped_json,
    export_timestamped_text,
)
from academic_pipeline.excel_workbooks import (
    build_protected_reading_progress_workbook,
    build_revised_core_40_workbook,
    export_workbook_atomic,
)
from academic_pipeline.notebooklm_prep import (
    build_notebooklm_manifest,
    build_notebooklm_source_groups_markdown,
)
from academic_pipeline.paths import SafePathManager
from academic_pipeline.reading_calibration import (
    DEFAULT_SCORING_WEIGHTS,
    GUIDANCE_CATEGORY_TARGETS,
    build_foundational_works_audit_and_queue,
    build_zotero_import_safety_report,
    load_phase_a6_core_ids,
    select_calibrated_core_reading_list,
)
from academic_pipeline.reading_management import (
    NOTEBOOKLM_NOTEBOOKS,
    build_protected_reading_progress_tables,
    load_reading_progress_files,
)


@dataclass(frozen=True)
class PhaseA61CalibrationResult:
    summary: dict[str, Any]
    revised_core_rows: tuple[dict[str, Any], ...]
    archived_history_rows: tuple[dict[str, Any], ...]
    tracker_conflicts: tuple[dict[str, Any], ...]
    exports: dict[str, AtomicWriteResult]


def build_scoring_guide_markdown() -> str:
    """Explain transparent, publication-type-sensitive preliminary academic relevance scoring."""
    lines = [
        "# Akademik Okuma Önceliği Puanlama Rehberi (Faz A6.1 — Reading Priority Scoring Guide)",
        "",
        "> **Temel İlke:** Aşağıdaki ağırlıklar **istatistiksel olarak doğrulanmış kesin ölçütler değil, esnek bir rehber çerçevedir**. Amaç; kuramsal ve metodolojik klasikleri salt Baltık saha verisi veya yakın basım yılı taşımadıkları için haksız biçimde cezalandırmamaktır.",
        "",
        "## 1. Altı Kriterli Ağırlık Çerçevesi (Toplam 100 Puan)",
        f"- **Doğrudan Araştırma Sorusu İlgisi (`direct_rq_relevance`):** {DEFAULT_SCORING_WEIGHTS['direct_rq_relevance']} puan",
        f"- **Kuramsal Katkı (`theoretical_contribution`):** {DEFAULT_SCORING_WEIGHTS['theoretical_contribution']} puan",
        f"- **Ampirik Kanıt Katkısı (`empirical_evidence_contribution`):** {DEFAULT_SCORING_WEIGHTS['empirical_evidence_contribution']} puan",
        f"- **Coğrafi Uygunluk (`geographic_relevance`):** {DEFAULT_SCORING_WEIGHTS['geographic_relevance']} puan",
        f"- **Metodolojik Katkı (`methodological_contribution`):** {DEFAULT_SCORING_WEIGHTS['methodological_contribution']} puan",
        f"- **Zamansal Güncellik (`temporal_relevance`):** {DEFAULT_SCORING_WEIGHTS['temporal_relevance']} puan",
        "",
        "## 2. Yayın Türüne Duyarlı Normalizasyon (Adil Kıyaslama)",
        "- **Kurucu Kuramsal Eserler (`Foundational Theory`):** `empirical_evidence_contribution` (20), `geographic_relevance` (15) ve `temporal_relevance` (5) alanları `not_applicable` sayılır (`applicable_max = 60`). Alınan puan `(earned / 60) * 100` olarak ölçeklenir. Böylece klasik kuramsal eserler saha verisi taşımadığı için haksız sıfır puanla elenmez.",
        "- **Birincil Metodoloji Eserleri (`Research Methodology`):** Yalnızca `direct_rq_relevance` (30) + `methodological_contribution` (10) uygulanır (`applicable_max = 40`, `(earned / 40) * 100` normalize edilir). Metodoloji klasikleri de saha verisi eksikliğinden cezalandırılmaz.",
        "- **Baltık / Vaka / Karşılaştırmalı Yayınlar:** Tüm 100 puanlık ölçek üzerinden değerlendirilir.",
        "",
        "## 3. Bilinmeyen Kanıt ile Düşük İlginin Kesin Ayrımı",
        "- `Evidence_Depth == metadata_only` ve özeti (`Abstract_or_Description`) bulunmayan yayınlar **`Provisional_Unknown_Evidence`** olarak işaretlenir (`Unknown_Evidence_Flag = True`); okunmamış metinden yapay ampirik veya metodolojik puan uydurulmaz.",
        "- Buna karşın özeti/içeriği incelenmiş ve tez sorusunun dışında kalan (`Relevance_Rating = D/IRRELEVANT` veya çevresel tarihsel konular) eserler **`Genuinely_Low_or_Peripheral_Relevance`** olarak ayrılır.",
        "",
        "## 4. Ayrı Tutulan Dört Bağımsız Boyut",
        "1. **Akademik Kalite Katmanı (`Academic_Quality_Tier`):** Hakemli dergi/monografi, derleme kitap bölümü, tez ve bilimsel politika raporu ayrımı.",
        "2. **Kanıt Derinliği (`Evidence_Depth`):** `metadata_only` / `abstract_inspected` / `partial_text_inspected` / `full_text_inspected`.",
        "3. **Tam Metin Erişimi (`Full_Text_Access_Status`):** Hukuki açık erişim vs abonelik/ödeme duvarı.",
        "4. **Atıf Hazırlığı (`System_Citation_Readiness`):** Sistem genelinde hâlâ **0** onaylı atıf vardır; puan yüksekliği asla otomatik atıf onayı vermez.",
    ]
    return "\n".join(lines) + "\n"


def build_selection_audit_markdown(
    *,
    previous_core_rows: Sequence[Mapping[str, str]],
    revised_core_rows: Sequence[Mapping[str, Any]],
    scored_all: Sequence[Mapping[str, Any]],
    calibration_summary: Mapping[str, Any],
    foundational_rows: Sequence[Mapping[str, str]],
) -> str:
    """Create full Phase A6 -> Phase A6.1 Source Selection & Thematic Classification Audit."""
    prev_ids = [r.get("Canonical_ID", "") for r in previous_core_rows if r.get("Canonical_ID")]
    rev_ids = [r["Canonical_ID"] for r in revised_core_rows]
    kept = [cid for cid in rev_ids if cid in set(prev_ids)]
    added = [r for r in revised_core_rows if r["Canonical_ID"] not in set(prev_ids)]
    prev_by_id = {r.get("Canonical_ID", ""): r for r in previous_core_rows}
    scored_by_id = {r["Canonical_ID"]: r for r in scored_all}
    removed_ids = [cid for cid in prev_ids if cid not in set(rev_ids)]

    prev_nb_counts: dict[str, int] = {}
    for r in previous_core_rows:
        nb = r.get("Recommended_NotebookLM_Notebook", "") or "unknown"
        prev_nb_counts[nb] = prev_nb_counts.get(nb, 0) + 1

    rev_nb_counts = calibration_summary.get("notebook_counts", {})
    cat_counts = calibration_summary.get("category_counts", {})
    shortfalls = calibration_summary.get("category_shortfalls", {})

    lines = [
        "# Akademik Kaynak Seçimi ve Tematik Sınıflandırma Denetim Raporu (Faz A6 -> Faz A6.1 Audit)",
        "",
        "## 1. Faz A6 Sınıflandırmasında Tespit Edilen Sistemik Hatalar (Kök Nedenler)",
        "1. **Dar 'Birincil Not Defteri' Karar Ağacı (`30 / 40` Yığılması):** Faz A6 `recommend_primary_notebook` kuralı her iki ülke etiketini (`estonia` ve `latvia`) taşıyan her çalışmayı en başta `01 — Comparative Baltic Studies` içine atadığı için **30 yayın** tek deftere yığıldı; buna karşın **`02 — Theoretical Framework` (0)**, **`04 — Estonia` (0)** ve **`05 — Latvia` (0)** tamamen boş kaldı.",
        "2. **`'act'` Alt-Dize Hatası (`12 — Official Documents` Yanlış Yönlendirmesi):** Önceki kuraldaki alt-dize eşleşmesi *Counterfactuals*, *Impact*, *Practices* ve *Reaction* gibi kelimelere takılarak hakemli akademik yayınları yanlışlıkla `12 — Official Documents and Legislation` içine koydu.",
        "3. **Kuramsal Eserlerin Yanlış Yönlendirmesi:** Tema kuralları kuramsal ve kurumsal kavramları (`frame`, `comparative`, `historical institutionalism`) yanlış okuyarak kuram klasiklerini **Research Methodology (`03`)** altına yerleştirdi.",
        "4. **Kurucu Klasiklerin Dışarıda Kalması:** Eski puanlama vaka coğrafi etiketi ve yüksek eşleşme sayısı aradığı için temel kuramsal ve metodolojik klasikler Çekirdek 40 dışına düştü.",
        "",
        "## 2. Önce / Sonra NotebookLM Dağılım Karşılaştırması",
        "| NotebookLM Defteri | Faz A6 Sayısı | Faz A6.1 Revize Sayısı | Değişim Gerekçesi |",
        "|---|---:|---:|---|",
    ]
    for nb in NOTEBOOKLM_NOTEBOOKS:
        p_c = prev_nb_counts.get(nb, 0)
        r_c = rev_nb_counts.get(nb, 0)
        lines.append(f"| `{nb}` | {p_c} | {r_c} | Kalibre edilmiş birincil eksen yönlendirmesi |")

    lines.extend(
        [
            "",
            "## 3. Dengeli Çekirdek Liste Kategori Özeti (Esnek Hedef vs Gerçekleşen)",
            "| Tema Kategorisi | Esnek Hedef | Seçilen | Eksik / Fark | Not |",
            "|---|---:|---:|---:|---|",
        ]
    )
    for cat, target_n in GUIDANCE_CATEGORY_TARGETS.items():
        got = cat_counts.get(cat, 0)
        sf = shortfalls.get(cat, 0)
        note = (
            "ACAD_178/179 ikincil yorum olduğu için orijinallerin yerine konmadı; ilgisiz şişirme yapılmadı."
            if cat == "Research Methodology" and sf > 0
            else "Tez tasarımına uygun dengeli seçim."
        )
        lines.append(f"| {cat} | {target_n} | {got} | {sf} | {note} |")

    lines.extend(
        [
            "",
            f"- **Korunan Yayınlar (Faz A6 ∩ Faz A6.1):** **{len(kept)}**",
            f"- **Yeni Eklenen Yayınlar (Faz A6.1):** **{len(added)}**",
            f"- **Çekirdek 40'tan Çıkarılan Yayınlar (Not Tarihçesi Korundu):** **{len(removed_ids)}**",
            f"- **Alternatif / Eleştirel / Azınlık Perspektifi Sayısı:** **{calibration_summary.get('competing_or_minority_count', 0)}**",
            "",
            "## 4. Çıkarılan Yayınlar ve Gerekçeleri",
        ]
    )
    for cid in removed_ids:
        sc = scored_by_id.get(cid, {})
        pr = prev_by_id.get(cid, {})
        title = sc.get("Original_Title") or pr.get("Original_Title", "")
        reason = sc.get("Classification_Rationale") or "Tez dengesi / kategori kotası / birincil odak kalibrasyonu nedeniyle Çekirdek 40'tan çıkarıldı (ana kütüphanede ve arşivi varsa Okuma Geçmişinde saklanır)."
        lines.append(f"- **`{cid}`** ({sc.get('Author_and_Year') or pr.get('Author_and_Year', '')}): *{title}* — Kalibre Puan: `{sc.get('Normalized_Relevance_Score', '?')}/100` | Kategori: `{sc.get('Primary_Category', '?')}` | Gerekçe: {reason}")

    lines.extend(["", "## 5. Yeni Eklenen Yayınlar ve Gerekçeleri"])
    for r in added:
        lines.append(
            f"- **#{r['Reading_Order']} `{r['Canonical_ID']}`** ({r['Author_and_Year']}): *{r['Original_Title']}* | Kategori: `{r['Primary_Category']}` | Perspektif: `{r['Analytical_Perspective']}` | Puan: `{r['Normalized_Relevance_Score']}/100` | Gerekçe: {r['Selection_Reason']}"
        )

    lines.extend(["", "## 6. Zorunlu İncelenen 11 Kurucu Eser Özeti"])
    for fr in foundational_rows:
        lines.append(
            f"- **{fr['Work_Label']}** (`{fr['Canonical_ID']}` | `{fr['Library_Status']}` | Revize Liste: `{fr['In_Revised_Core_40']}` | Kategori: `{fr['Primary_Category']}` -> `{fr['NotebookLM_Target']}`): {fr['Audit_Decision']}"
        )

    return "\n".join(lines) + "\n"


def build_acquisition_queue_markdown(
    foundational_rows: Sequence[Mapping[str, str]],
    acquisition_queue: Sequence[Mapping[str, str]],
) -> str:
    """Format Foundational Works Review and Verification/Acquisition Queue without invented metadata."""
    lines = [
        "# Kurucu Eserler İnceleme ve Temin / Doğrulama Kuyruğu (Foundational Works Acquisition Queue — Faz A6.1)",
        "",
        "> **Sıfır Uydurma Kuralı:** Kütüphanede eksik olan hiçbir kitap veya yasa için doğrulanmamış ISBN, DOI veya basım ayrıntısı üretilmemiştir.",
        "",
        "## 1. İstenen 11 Kurucu Eserin Durumu",
        "| Eser | Kütüphane Durumu | Kanonik Kimlik | Doğru Kategori | NotebookLM | Kanıt Derinliği | Revize Liste |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in foundational_rows:
        lines.append(
            f"| {r['Work_Label']} | {r['Library_Status']} | `{r['Canonical_ID']}` | {r['Primary_Category']} | `{r['NotebookLM_Target']}` | `{r['Evidence_Depth']}` | {r['In_Revised_Core_40']} |"
        )

    lines.extend(
        [
            "",
            "## 2. Temin Edilecek Eksikler, `ACAD_178/179` Notu ve Resmi Mevzuat Ayrımı",
            "| Kuyruk No | Öncelik | Hedef Kategori | Eser / Mevzuat Tanımı | Kimlik / Doğrulama Durumu | Gerekli Eylem |",
            "|---|---|---|---|---|---|",
        ]
    )
    for q in acquisition_queue:
        lines.append(
            f"| `{q['Queue_ID']}` | {q['Priority']} | {q['Target_Category']} | {q['Item_Title_or_Description']} | `{q['Identifier_Status']}` | {q['Action_Required']} |"
        )
    return "\n".join(lines) + "\n"


def build_revised_four_week_reading_plan_markdown(
    revised_core_rows: Sequence[Mapping[str, Any]],
    zotero_safety_meta: Mapping[str, Any],
) -> str:
    """Build a balanced, realistic 4-week reading schedule grouped cleanly around the calibrated Core 40."""
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for r in revised_core_rows:
        by_cat.setdefault(r["Primary_Category"], []).append(dict(r))

    def _fmt(row: Mapping[str, Any]) -> str:
        return (
            f"`{row['Canonical_ID']}` — {row['Author_and_Year']}: *{row['Original_Title']}* "
            f"({row['Publication_Type']} | `{row['Evidence_Depth']}` | `{row['Normalized_Relevance_Score']}/100` | {row['Estimated_Reading_Effort']})"
        )

    lines = [
        "# Revize 4 Haftalık Akademik Okuma ve Doğrulama Planı (Faz A6.1)",
        "",
        "> **Temel İlke:** Günde 1–2 yönetilebilir görev, haftada 5 gün. Kitap ve tezler için **Seçilmiş Bölüm Okuması** uygulanır. Hiçbir yayın tam metni okunup sayfa/iddia onayı verilmeden Word tez taslağına kesin atıf olarak geçirilmez.",
        f"> **Zotero Güvenlik Durumu:** Eski 202 kayıtlı yeni kaynak paketi şu an **`{zotero_safety_meta.get('import_status')}`** konumundadır; 4. hafta sonunda taze RIS dışa aktarımıyla uzlaştırılmadan içe aktarılmamalıdır.",
        "",
    ]

    # Pick deterministic representative slices per week from actual selected list
    w1_comp = by_cat.get("Estonia–Latvia Comparative Studies", [])
    w2_theo = by_cat.get("Foundational Theory", []) + by_cat.get("Research Methodology", [])
    w3_cases = by_cat.get("Estonia Case Studies", [])[:4] + by_cat.get("Latvia Case Studies", [])[:4]
    w4_min_crisis = (
        by_cat.get("Minority, Identity and Political Participation", [])
        + by_cat.get("Russia and External Crisis Dynamics", [])
        + by_cat.get("Lithuania and Regional Comparison", [])
    )

    sections = [
        ("1. Hafta — Çekirdek Karşılaştırmalı Politika Çerçevesi", w1_comp[:6], "Karşılaştırmalı vaka tablosunu başlatma"),
        ("2. Hafta — Kurucu Kuramlar ve Süreç İzleme Metodolojisi", w2_theo[:8], "Doğrulama kuyruğundaki eksik birincil kuramsal/metodolojik PDF'lerin temini"),
        ("3. Hafta — Tekil Ülke Vakaları: Vaka A (`04`) ve Vaka B (`05`) Derinleştirmesi", w3_cases[:8], "Ulusal eğitim, dil, medya ve vatandaşlık yasalarının zaman çizelgelerini doğrulama"),
        ("4. Hafta — Azınlık Perspektifi (`08/09`), Dış Kriz (`11`), Bölgesel Kontrol (`10`) ve Zotero Uzlaştırması", w4_min_crisis[:8], "Zotero'dan taze RIS alıp yeni kaynak farkını güvenli biçimde yeniden üretme"),
    ]

    used_ids: set[str] = set()
    for w_title, chunk, synth_task in sections:
        lines.append(f"## {w_title}")
        day_pairs = [chunk[i : i + 2] for i in range(0, len(chunk), 2)][:4]
        for d_idx in range(1, 5):
            lines.append(f"### {d_idx}. Gün")
            pair = day_pairs[d_idx - 1] if d_idx - 1 < len(day_pairs) else []
            if not pair:
                lines.append("- Esnek okuma telafisi ve `metadata_only` özet taraması")
            for row in pair:
                used_ids.add(row["Canonical_ID"])
                lines.append(f"- {_fmt(row)}")
        lines.append("### 5. Gün (Haftalık Sentez ve Doğrulama)")
        lines.append(f"- {synth_task}; notları yalnızca `Revised_Reading_Progress_*.xlsx` içine kaydetme")
        lines.append("")

    overflow = [r for r in revised_core_rows if r["Canonical_ID"] not in used_ids]
    if overflow:
        lines.append("## Ek Esnek Havuz (Kalan Revize Çekirdek Kaynaklar)")
        for row in overflow:
            lines.append(f"- **#{row['Reading_Order']}:** {_fmt(row)}")
        lines.append("")

    return "\n".join(lines)


def run_phase_a6_1_calibration(
    *,
    consolidated_json_path: Path,
    path_manager: SafePathManager,
    exports_dir: Path,
    previous_core_40_xlsx_path: Path | None = None,
    existing_reading_progress_paths: Sequence[Path] = (),
    existing_new_zotero_ris_path: Path | None = None,
    original_zotero_ris_path: Path | None = None,
    target_core_count: int = 40,
) -> PhaseA61CalibrationResult:
    """Execute Phase A6.1 without overwriting any prior files or touching live Zotero/API services."""
    con_in = path_manager.resolve_readonly_input(consolidated_json_path, base_root=consolidated_json_path.parent)
    consolidated_records: list[dict[str, Any]] = list(json.loads(con_in.read_text(encoding="utf-8")).get("records", []))
    consolidated_by_id = {str(r["Canonical_ID"]): r for r in consolidated_records}

    prev_core_rows: list[dict[str, str]] = []
    if previous_core_40_xlsx_path is not None and previous_core_40_xlsx_path.exists():
        c40_in = path_manager.resolve_readonly_input(previous_core_40_xlsx_path, base_root=previous_core_40_xlsx_path.parent)
        prev_core_rows = load_phase_a6_core_ids(c40_in)

    rp_inputs = [
        path_manager.resolve_readonly_input(p, base_root=p.parent)
        for p in existing_reading_progress_paths
        if p.exists()
    ]
    loaded_progress = load_reading_progress_files(rp_inputs)

    revised_core_rows, scored_all, calibration_summary = select_calibrated_core_reading_list(
        consolidated_records,
        target_count=target_core_count,
    )

    active_progress_rows, archived_history_rows, tracker_conflicts = build_protected_reading_progress_tables(
        revised_core_rows=revised_core_rows,
        consolidated_records=consolidated_records,
        loaded_progress=loaded_progress,
    )
    active_by_id = {str(r["Canonical_ID"]): r for r in active_progress_rows}

    foundational_rows, acquisition_queue = build_foundational_works_audit_and_queue(
        consolidated_records,
        revised_core_rows,
    )

    zotero_new_in = (
        path_manager.resolve_readonly_input(existing_new_zotero_ris_path, base_root=existing_new_zotero_ris_path.parent)
        if existing_new_zotero_ris_path and existing_new_zotero_ris_path.exists()
        else None
    )
    zotero_orig_in = (
        path_manager.resolve_readonly_input(original_zotero_ris_path, base_root=original_zotero_ris_path.parent)
        if original_zotero_ris_path and original_zotero_ris_path.exists()
        else None
    )
    zotero_safety_md, zotero_safety_meta = build_zotero_import_safety_report(
        consolidated_records=consolidated_records,
        existing_new_zotero_ris_path=zotero_new_in,
        original_ris_path=zotero_orig_in,
    )

    nlm_manifest = build_notebooklm_manifest(
        core_40_rows=revised_core_rows,
        consolidated_by_id=consolidated_by_id,
        reading_progress_by_id=active_by_id,
    )
    nlm_groups_md = build_notebooklm_source_groups_markdown(nlm_manifest)
    audit_md = build_selection_audit_markdown(
        previous_core_rows=prev_core_rows,
        revised_core_rows=revised_core_rows,
        scored_all=scored_all,
        calibration_summary=calibration_summary,
        foundational_rows=foundational_rows,
    )
    scoring_md = build_scoring_guide_markdown()
    acq_md = build_acquisition_queue_markdown(foundational_rows, acquisition_queue)
    plan_md = build_revised_four_week_reading_plan_markdown(revised_core_rows, zotero_safety_meta)

    exports: dict[str, AtomicWriteResult] = {}
    exports["revised_core_40_xlsx"] = export_workbook_atomic(
        path_manager,
        build_revised_core_40_workbook(
            revised_core_rows=revised_core_rows,
            calibration_summary=calibration_summary,
            foundational_rows=foundational_rows,
        ),
        prefix="Revised_Core_40_Reading_List",
        exports_dir=exports_dir,
    )
    exports["revised_reading_progress_xlsx"] = export_workbook_atomic(
        path_manager,
        build_protected_reading_progress_workbook(
            active_rows=active_progress_rows,
            archived_history_rows=archived_history_rows,
            conflict_review_rows=tracker_conflicts,
        ),
        prefix="Revised_Reading_Progress",
        exports_dir=exports_dir,
    )
    exports["selection_audit_md"] = export_timestamped_text(
        path_manager,
        prefix="Academic_Source_Selection_Audit",
        extension=".md",
        text=audit_md,
        output_root=exports_dir,
    )
    exports["scoring_guide_md"] = export_timestamped_text(
        path_manager,
        prefix="Reading_Priority_Scoring_Guide",
        extension=".md",
        text=scoring_md,
        output_root=exports_dir,
    )
    exports["acquisition_queue_md"] = export_timestamped_text(
        path_manager,
        prefix="Foundational_Works_Acquisition_Queue",
        extension=".md",
        text=acq_md,
        output_root=exports_dir,
    )
    exports["revised_notebooklm_manifest_json"] = export_timestamped_json(
        path_manager,
        prefix="Revised_NotebookLM_Source_Manifest",
        data=nlm_manifest,
        output_root=exports_dir,
    )
    exports["revised_notebooklm_groups_md"] = export_timestamped_text(
        path_manager,
        prefix="Revised_NotebookLM_Source_Groups",
        extension=".md",
        text=nlm_groups_md,
        output_root=exports_dir,
    )
    exports["revised_four_week_plan_md"] = export_timestamped_text(
        path_manager,
        prefix="Revised_Four_Week_Reading_Plan",
        extension=".md",
        text=plan_md,
        output_root=exports_dir,
    )
    exports["zotero_import_safety_md"] = export_timestamped_text(
        path_manager,
        prefix="Zotero_Import_Safety_Report",
        extension=".md",
        text=zotero_safety_md,
        output_root=exports_dir,
    )

    summary = {
        "calibration_summary": calibration_summary,
        "foundational_works_count": len(foundational_rows),
        "acquisition_queue_count": len(acquisition_queue),
        "archived_history_count": len(archived_history_rows),
        "tracker_conflict_count": len(tracker_conflicts),
        "zotero_safety_status": zotero_safety_meta["import_status"],
        "notebooklm_stats": {
            "core_sources_count": nlm_manifest["core_sources_count"],
            "lawful_oa_full_text_documented_count": nlm_manifest["lawful_oa_full_text_documented_count"],
            "files_needing_manual_acquisition_or_check": nlm_manifest["files_needing_manual_acquisition_or_check"],
        },
        "exported_file_count": len(exports),
        "exported_files": {k: v.path.name for k, v in exports.items()},
    }
    return PhaseA61CalibrationResult(
        summary=summary,
        revised_core_rows=tuple(revised_core_rows),
        archived_history_rows=tuple(archived_history_rows),
        tracker_conflicts=tuple(tracker_conflicts),
        exports=exports,
    )
