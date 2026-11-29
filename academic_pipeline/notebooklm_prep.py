"""NotebookLM source grouping, PDF verification manifest, Turkish academic prompts, and START_HERE guide."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from academic_pipeline.reading_management import NOTEBOOKLM_NOTEBOOKS
from academic_pipeline.schema_v2 import sanitize_csv_cell


def build_notebooklm_manifest(
    *,
    core_40_rows: Sequence[Mapping[str, Any]],
    consolidated_by_id: Mapping[str, Mapping[str, Any]],
    reading_progress_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Create a strict NotebookLM manifest separating PDF accessibility from unverified attachment tags."""
    sources: list[dict[str, Any]] = []
    by_notebook: dict[str, list[str]] = defaultdict(list)

    for core in core_40_rows:
        cid = str(core["Canonical_ID"])
        rec = consolidated_by_id[cid]
        prog = reading_progress_by_id.get(cid, {})
        att_ref = str(rec.get("Local_Attachment_Ref") or "")
        access_status = str(rec.get("Access_Status") or "")

        if att_ref.startswith("local_attachment_ref:"):
            local_pdf_status = "Unverified — Zotero attachment reference exists in RIS, not checked on disk"
        elif att_ref.startswith("external_link:"):
            local_pdf_status = "External link recorded in Zotero RIS (not verified downloaded)"
        else:
            local_pdf_status = "Not documented"

        lawful_full_text = access_status == "Open Access - Full Text"
        needs_obtain = not lawful_full_text

        primary_nb = str(core["Recommended_NotebookLM_Notebook"])
        secondary_nbs = [
            s.strip() for s in str(core.get("Secondary_NotebookLM_Notebooks") or "").split(";") if s.strip()
        ]
        by_notebook[primary_nb].append(cid)

        sources.append(
            {
                "Reading_Order": core["Reading_Order"],
                "Canonical_ID": cid,
                "Author_and_Year": core["Author_and_Year"],
                "Title": core["Original_Title"],
                "Recommended_Primary_Notebook": primary_nb,
                "Optional_Secondary_Notebooks": secondary_nbs,
                "DOI_or_Source_URL": core["DOI_or_URL"],
                "Local_PDF_Availability": local_pdf_status,
                "Lawful_Full_Text_Access_Documented": lawful_full_text,
                "File_Needs_to_be_Obtained": needs_obtain,
                "Evidence_Depth": str(rec["Evidence_Depth"]),
                "Reading_Status": str(prog.get("Reading_Status", "Not started")),
                "System_Citation_Readiness": str(rec["Citation_Readiness"]),
            }
        )

    notebook_summary = [
        {"notebook": nb, "assigned_core_count": len(by_notebook.get(nb, [])), "canonical_ids": by_notebook.get(nb, [])}
        for nb in NOTEBOOKLM_NOTEBOOKS
    ]
    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "automated_upload_performed": False,
        "core_sources_count": len(sources),
        "lawful_oa_full_text_documented_count": sum(1 for s in sources if s["Lawful_Full_Text_Access_Documented"]),
        "files_needing_manual_acquisition_or_check": sum(1 for s in sources if s["File_Needs_to_be_Obtained"]),
        "notebooks": notebook_summary,
        "sources": sources,
    }


def build_notebooklm_source_groups_markdown(manifest: Mapping[str, Any]) -> str:
    lines = [
        "# NotebookLM Tematik Kaynak Grupları (Manuel Yükleme Rehberi)",
        "",
        "> **Önemli Not:** Mevcut sistem hiçbir dosyayı otomatik olarak NotebookLM'e yüklemez ve yeni not defteri oluşturmaz. Halihazırda açtığınız `00 — Thesis Research Hub` ve `01 — Comparative Baltic Studies` not defterleri korunmuştur; diğerleri yalnızca önerilen yapıdır.",
        "",
        f"- **Manifestteki Çekirdek Kaynak Sayısı:** **{manifest['core_sources_count']}**",
        f"- **Hukuki Açık Erişim (OA) Tam Metni Belgelenmiş:** **{manifest['lawful_oa_full_text_documented_count']}**",
        f"- **Manuel Temin / Erişim Kontrolü Gereken:** **{manifest['files_needing_manual_acquisition_or_check']}**",
        "",
    ]

    by_id = {s["Canonical_ID"]: s for s in manifest["sources"]}
    for nb_block in manifest["notebooks"]:
        nb_name = nb_block["notebook"]
        cids = nb_block["canonical_ids"]
        lines.append(f"## {nb_name} ({len(cids)} birincil çekirdek kaynak)")
        if not cids:
            lines.append("- *(Bu not defteri ikincil çapraz referanslar veya ileride eklenecek resmi mevzuat ve kaynak dokümanlar için ayrılmıştır.)*")
        for cid in cids:
            s = by_id[cid]
            lines.append(
                f"- **#{s['Reading_Order']} `{cid}`** — {s['Author_and_Year']}: *{s['Title']}* | "
                f"Erişim: `Lawful_OA={s['Lawful_Full_Text_Access_Documented']}` | Derinlik: `{s['Evidence_Depth']}` | "
                f"Durum: `{s['Reading_Status']}` | Bağlantı: {s['DOI_or_Source_URL']}"
            )
        lines.append("")
    return "\n".join(lines)


def build_notebooklm_prompts_markdown() -> str:
    """Generate 13 beginner-friendly, academically rigorous Turkish prompts for NotebookLM."""
    preamble = """# NotebookLM Yeniden Kullanılabilir Akademik İstemler (Türkçe + İngilizce Terimler)

> **Epistemik Güvenlik Kuralları (Tüm İstemler İçin Ortak):**
> 1. Yanıtların tamamını **akademik ve anlaşılır Türkçe** yaz, önemli uluslararası ilişkiler terimlerinin İngilizcesini parantez içinde koru (örn. *Güvenlikleştirme / Securitization*, *Aşırı Güvenlikleştirme / Hypersecuritization*, *Tarihsel Kurumsalcılık / Historical Institutionalism*, *Yol Bağımlılığı / Path Dependence*, *Süreç İzleme / Process Tracing*).
> 2. Yüklediğim kaynaklarda doğrudan geçmeyen hiçbir sayfa numarasını, alıntıyı veya bulguyu **asla uydurma**. Bilinmeyen veya kaynakta geçmeyen noktalar için açıkça `[Kaynakta Doğrulanamadı]` yaz.
> 3. Her ifadeyi şu dört etiketten biriyle kesin olarak ayır:
>    - **`[Kaynak Beyanı]`**: Kaynak metindeki doğrudan olgu, tarih veya yasa bilgisi.
>    - **`[Yazar Argümanı]`**: Yazarın savunduğu nedensel veya kuramsal iddia.
>    - **`[Model Yorumu]`**: Senin (NotebookLM'in) özet veya bağlantı çıkarma yorumun.
>    - **`[Araştırmacının Geçici Notu]`**: Benim tez sorumla kurduğum geçici hipotez dışı araştırma notu.
> 4. NotebookLM çıktıları **bağımsız akademik kanıt değildir**; Microsoft Word tez taslağına aktarılmadan önce ilgili PDF sayfası tarafımdan doğrulanacaktır.

---
"""

    prompts = [
        (
            "1. Ayrıntılı Sesli Özet (Detailed Audio Overview)",
            "Bu not defterindeki kaynakları temel alarak Türkçe, akademik derinliği yüksek bir sesli özet (Audio Overview) hazırla. Konuşmacılar: (1) dış krizlerin vaka ülkelerindeki iç politika ve politika dönüşümü kararlarını nasıl etkilediğini, (2) *Güvenlikleştirme (Securitization)* ile *Tarihsel Kurumsalcılık (Historical Institutionalism)* kavramlarının bu kaynaklarda nasıl kullanıldığını, (3) kaynakların kapsadığı somut olgularla yazarların yorumlarını birbirinden ayırarak tartışsın. Kaynakta olmayan sayfa/veri uydurmayın.",
        ),
        (
            "2. Eleştirel Akademik Podcast Tartışması (Critical Academic Podcast Discussion)",
            "İki siyaset bilimci arasında geçen eleştirel bir akademik tartışma kurgula: Birinci akademisyen 2014 ve 2022 dış şoklarının Baltık devletlerinde hızlı politika değişimini açıkladığını (*Critical Juncture*), ikinci akademisyen ise mevcut azınlık/dil politikalarının dış şoktan bağımsız uzun dönemli iç siyaset ve yol bağımlılığıyla (*Path Dependence*) açıklanabileceğini savunsun. Her iki taraf da yalnızca yüklenen kaynaklardaki somut kanıtlara dayansın; doğrudan desteklenmeyen iddiaları açıkça belirtin.",
        ),
        (
            "3. Akademik Okuma Yardımı (Academic Reading Assistance)",
            "Şu anda okuduğum kaynağı bölüm bölüm çözümlememe yardım et. Çıktıyı şu başlıklarla Türkçe ver: (a) Araştırma sorusu, (b) Temel argüman, (c) Kuramsal çerçeve, (d) Yöntem (*Qualitative Comparative / Process Tracing*), (e) Temel bulgular (`[Kaynak Beyanı]` ve `[Yazar Argümanı]` ayrı), (f) Sınırlılıklar ve alternatif açıklamalar (`[Model Yorumu]`). Sayfa numarası yalnızca metinde görülüyorsa yaz; yoksa `[Sayfa numarası kaynakta doğrulanmalı]` de.",
        ),
        (
            "4. Kuram Açıklaması (Theory Explanation)",
            "Bu kaynak grubunda geçen *Securitization (Güvenlikleştirme)*, *Hypersecuritization (Aşırı Güvenlikleştirme)*, *Mnemonic Security (Anımsal Güvenlik)* ve *Historical Institutionalism (Tarihsel Kurumsalcılık)* kavramlarını lisansüstü düzeyde ama anlaşılır Türkçe ile açıkla. Her kavram için: tanım, kurucu yazarlar, bu metinlerde nasıl operasyonelleştirildiği (`[Kaynak Beyanı]`) ve kavramlar arası gerilimler (`[Model Yorumu]`) başlıklarını kullan.",
        ),
        (
            "5. Karşılaştırmalı Literatür Sentezi (Comparative Literature Synthesis)",
            "Bu not defterindeki çalışmaları karşılaştırılan vaka ülkeleri arasındaki ortaklıklar ve ayrışmalar üzerinden sentezle. Hangi politika alanlarında (dil, eğitim, medya, yerel oy hakkı, anıtlar, vatandaşlık) vaka ülkeleri benzer adımlar atmış, nerede farklı hız/kapsam sergilemiştir? Her satırda hangi yayının hangi kanıtı sunduğunu belirt; kaynakta eksik olan karşılaştırmaları `[Mevcut kaynaklarda boşluk]` olarak işaretle.",
        ),
        (
            "6. Metodolojik Değerlendirme (Methodological Evaluation)",
            "Seçilen çalışmalardaki araştırma tasarımlarını *Comparative Case Study*, *Process Tracing* ve *Discourse / Frame Analysis* açısından değerlendir. Yazarlar dış kriz ile iç politika değişikliği arasındaki nedensel mekanizmayı (*causal mechanism*) gerçekten kanıtlayabilmiş mi yoksa zamansal ardıllıkla yetinmiş mi? Güçlü yönleri ve alternatif açıklama risklerini `[Yazar Argümanı]` vs `[Model Yorumu]` ayrımıyla sun.",
        ),
        (
            "7. Argüman Haritalama (Argument Mapping)",
            "Bu kaynakların her biri için argüman zincirini şu şablonda çıkar: `[Dış Bağlam / Tetikleyici]` -> `[Aktör / Elit Çerçevelemesi]` -> `[Kurumsal Kısıt veya Fırsat]` -> `[Politika Çıktısı]`. Yalnızca metinde açıkça yer alan bağlantıları yaz; çıkarım yaptığın adımları `[Model Yorumu — Doğrulama Gerekli]` etiketiyle ayır.",
        ),
        (
            "8. Zihin Haritaları (Mind Maps)",
            "Karşılaştırmalı tez çalışması için yüklenen kaynaklara dayanan hiyerarşik bir zihin haritası metin ağacı üret. Ana dallar: Kuram, Yöntem, Vaka Ülke A Politikaları, Vaka Ülke B Politikaları, Bölgesel Kontrol Karşılaştırması ve Azınlık / Toplumsal Tepkiler. Her alt düğümde ilgili yazar-yıl bilgisini parantez içinde göster; uydurma düğüm ekleme.",
        ),
        (
            "9. Bilgi Kartları (Flashcards)",
            "Sadece yüklenen kaynaklara dayanarak 15 adet çalışma bilgi kartı (*Soru / Cevap / Kaynak + Doğrulanacak Sayfa*) hazırla. Kartlar özellikle kuramsal kavramları, kritik yasama tarihlerini ve karşılaştırmalı vaka farklarını pekiştirsin. Her cevabın sonunda `[Kaynak Beyanı]` mı yoksa `[Yazar Argümanı]` mı olduğunu işaretle.",
        ),
        (
            "10. Akademik Sınav / Deneme Testi (Academic Quizzes)",
            "Yüklenen kaynakların anlaşılıp anlaşılmadığını ölçen 10 çoktan seçmeli ve 5 kısa yanıtlı Türkçe akademik sınav sorusu üret. Ardından cevap anahtarını ver ve her cevabın kaynağı olan yazar/yıl ile hangi cümle/bölüme dayandığını göster. Kaynakta doğrudan geçmeyen hiçbir tarihsel ayrıntıyı doğru şık olarak sorma.",
        ),
        (
            "11. Sözlü Savunma / Jüri Pratiği (Oral Examination Practice)",
            "Bir yüksek lisans tez savunma jürisi üyesi gibi davran. Araştırmanın nitel ve argüman odaklı doğasını koruyarak bana zorlu 8 jüri sorusu yönelt (örn. vaka seçim yanlılığı, bölgesel kontrol vakasının rolü, kritik dönemler vs yol bağımlılığı, alternatif iç politika açıklamaları). Sorulardan sonra yüklenen kaynaklara göre her soru için dengeli savunma stratejileri (`[Araştırmacının Geçici Notu]`) öner.",
        ),
        (
            "12. Zotero Okuma Notları Şablonu Doldurma (Zotero Reading Notes)",
            "Şimdi okuyacağım bu tek yayın için doğrudan Zotero'ya yapıştırabileceğim yapılandırılmış bir okuma notu üret: Tam Künye, Araştırma Sorusu, Temel Argüman, Kuram, Yöntem, Bulgular, Alternatif Açıklamalar, Doğrudan Alıntılar (yalnızca metinde kesin yer alıyorsa; yoksa `[Alıntı ve sayfa manuel eklenecek]`) ve Benim Tezim İçin Kullanım Alanı. Her maddede `[Kaynak Beyanı]`, `[Yazar Argümanı]` ve `[Model Yorumu]` ayrımını koru.",
        ),
        (
            "13. İddia Düzeyinde Kanıt Doğrulama (Claim-Level Evidence Verification)",
            "Aşağıdaki tez argümanımı / geçici iddiamı yüklediğim kaynaklara karşı sıkı biçimde denetle: [BURAYA KENDİ İDDİANI YAZ]. Şunları tek tek raporla: (1) Bu iddiayı doğrudan destekleyen kesin kaynak ifadeleri (`[Kaynak Beyanı]`), (2) İddiamı çürüten veya sınırlandıran alternatif bulgular, (3) Kaynaklarda hâlâ eksik olan kanıtlar (`[Doğrulanmamış Boşluk]`), (4) Bu iddianın şu anda Word taslağında kesin bulgu olarak kullanılıp kullanılamayacağı.",
        ),
    ]

    out = [preamble]
    for title, body in prompts:
        out.append(f"## {title}\n\n```text\n{body}\n```\n")
    return "\n".join(out)


def build_zotero_reading_note_template_markdown() -> str:
    return """# Zotero Yapılandırılmış Okuma Notu Şablonu (Copy-Paste)

Her yeni okuduğunuz yayın için Zotero içinde yeni bir "Note / Not" açıp aşağıdaki başlıkları kullanabilirsiniz:

- **Canonical_ID & Künye:** `CON_xxx` — Yazar (Yıl), *Başlık*
- **Okuma Tarihi & İncelenen Sayfalar:** YYYY-MM-DD | s. xx–yy
- **Kanıt Derinliği Kontrolü:** `partial_text_inspected` / `full_text_inspected`
- **Araştırma Sorusu (Kaynak):**
- **Temel Argüman (`[Yazar Argümanı]`):**
- **Kuram & Yöntem:**
- **Doğrudan Olgu / Mevzuat / Tarih Bulguları (`[Kaynak Beyanı]` + Sayfa No):**
- **Alternatif Açıklamalar & Sınırlılıklar (`[Araştırmacının Geçici Notu]`):**
- **Doğrudan Alıntılar (Sayfa No İle — Uydurma Yok):**
- **İlgili Tez Bölümü & Atıf Onay Durumu:** Pending manual verification / Approved for specific claim
"""


def build_claim_evidence_register_csv(core_40_rows: Sequence[Mapping[str, Any]]) -> str:
    """Create a formula-safe CSV register for claim-level verification without unsupported claims."""
    cols = (
        "Claim_ID",
        "Supporting_Publication",
        "Canonical_ID",
        "Relevant_Page_or_Section",
        "Evidence_Reference",
        "Personally_Verified",
        "Alternative_Interpretation",
        "Review_Status",
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(cols), lineterminator="\n")
    writer.writeheader()
    for idx, r in enumerate(core_40_rows, start=1):
        writer.writerow(
            {
                "Claim_ID": f"CLM_{idx:03d}",
                "Supporting_Publication": sanitize_csv_cell(f"{r['Author_and_Year']} — {r['Original_Title']}"),
                "Canonical_ID": sanitize_csv_cell(r["Canonical_ID"]),
                "Relevant_Page_or_Section": "",
                "Evidence_Reference": sanitize_csv_cell(r["DOI_or_URL"]),
                "Personally_Verified": "No",
                "Alternative_Interpretation": "",
                "Review_Status": sanitize_csv_cell(
                    f"Pending_Verification (current depth={r['Evidence_Depth']})"
                ),
            }
        )
    return buf.getvalue()


def build_start_here_markdown(
    *,
    exported_names: Mapping[str, str],
    core_40_rows: Sequence[Mapping[str, Any]],
    new_zotero_count: int,
    quarantined_ids: Sequence[str],
) -> str:
    """Beginner-friendly Turkish entry guide stating exact workflow order and master tracker."""
    first_five = "\n".join(
        f"   {r['Reading_Order']}. **`{r['Canonical_ID']}`** — {r['Author_and_Year']}: *{r['Original_Title']}* (`{r['Evidence_Depth']}` | NotebookLM: `{r['Recommended_NotebookLM_Notebook']}`)"
        for r in core_40_rows[:5]
    )
    return f"""# BURADAN BAŞLAYIN — Akademik Araştırma Çalışma Rehberi

Bu rehber, karşılaştırmalı nitel akademik araştırma projeniz için üretilen Excel, Zotero ve NotebookLM dosyalarını karışıklık yaşamadan kullanmanız için hazırlanmıştır.

## 1. Tek Yetkili Ana Takip Dosyası (Önemli!)

Birden fazla kopyada notların bölünmemesi için **el ile okuma notu ve ilerleme girişi yapacağınız TEK YETKİLİ DOSYA** şudur:
- **`{exported_names.get('reading_progress_xlsx', 'Reading_Progress_*.xlsx')}`**

> `Consolidated_Literature_*.xlsx` içindeki `Reading Progress` sekmesi yalnızca salt okunur özet görüntüdür. Gelecekte sistemi yeniden çalıştırsanız bile **`Reading_Progress_*.xlsx` dosyanıza yazdığınız notlar otomatik okunup korunacaktır.**

## 2. İlk Açacağınız 3 Dosya

1. **Genel Kütüphane ve Panoyu Görmek İçin:** `{exported_names.get('consolidated_xlsx', 'Consolidated_Literature_*.xlsx')}` (`Dashboard` ve `Core 40 Reading List` sekmeleri).
2. **Günlük Çalışma ve Not Tutmak İçin:** `{exported_names.get('reading_progress_xlsx', 'Reading_Progress_*.xlsx')}`.
3. **4 Haftalık Programı Takip Etmek İçin:** `{exported_names.get('four_week_plan_md', 'Four_Week_Reading_Plan_*.md')}`.

## 3. Zotero'ya Neyi İçe Aktarmalısınız? (Çok Önemli Uyarı!)

- **İÇE AKTARIN:** **`{exported_names.get('new_zotero_ris', 'New_Zotero_Sources_*.ris')}`** (**{new_zotero_count}** yeni kaynak). Bu dosya zaten Zotero'da bulunan yayınları ve belirsiz olası çiftleri (`{', '.join(quarantined_ids) if quarantined_ids else 'yok'}`) kasıtlı olarak **hariç tutar**, böylece Zotero kütüphanenizde yinelenen kayıt oluşmaz.
- **TÜMÜNÜ İTHAL ETMEYİN:** `{exported_names.get('consolidated_ris', 'Consolidated_Literature_*.ris')}` ve `.bib` dosyaları taşınabilir tam arşiv yedeğidir; mevcut Zotero kütüphanenizin içine doğrudan aktarmanız önerilmez.

## 4. Şu Anda ve Sırada Çalışacağınız İlk 5 Yayın

{first_five}

## 5. NotebookLM Kullanımı

- Halihazırda açtığınız **`00 — Thesis Research Hub`** ve **`01 — Comparative Baltic Studies`** not defterleriniz korunmuştur.
- Önerilen ek tematik gruplar `{exported_names.get('notebooklm_groups_md', 'NotebookLM_Source_Groups_*.md')}` içinde, hazır **13 Türkçe akademik istem** ise `{exported_names.get('notebooklm_prompts_md', 'NotebookLM_Reading_Prompts_*.md')}` dosyasında yer alır.
- Yalnızca hukuki olarak eriştiğiniz PDF'leri yükleyin; NotebookLM özetlerini doğrudan Word tez taslağına aktarmadan önce kendi PDF sayfanızla teyit edin.
"""
