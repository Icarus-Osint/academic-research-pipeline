# Türkçe Operasyon ve Kullanım Rehberi

> **Temel Epistemik İlke:** Bu araç seti **akademik iddiaları kendi başına doğrulamaz** ve **tez metni üretmez**. Amacı; kaynak keşfini, bibliyografik doğrulamayı, çift kayıt güvenliğini, okuma önceliğini, kanıt derinliği takibini ve Zotero senkronizasyon hazırlığını denetlenebilir biçimde düzenlemektir. Her atıf mutlaka araştırmacı tarafından tam metin üzerinden doğrulanmalıdır.

## 1. Proje Amacı
Nitel, karşılaştırmalı ve argüman odaklı akademik literatür taramaları için tekrarlanabilir, çevrimdışı-öncelikli (*offline-first*) ve veri hijyeni yüksek bir bibliyografik yönetim altyapısı sunar. Özel araştırma veri setlerini, Zotero kütüphanelerini, okuma notlarını ve kimlik bilgilerini kaynak koddan kesin olarak ayırır.

## 2. Modüler Mimari
- `academic_pipeline/evidence.py`, `schema_v2.py`, `citation_readiness.py`: Katı `Evidence_Depth` ayrımları (`metadata_only`, `abstract_inspected`, `partial_text_inspected`, `full_text_inspected`), geri çekme/düzeltme denetimi ve CSV formül-enjeksiyon koruması.
- `academic_pipeline/http_client.py`, `providers/`: Varsayılan olarak ağ erişimi kapalı (`allow_live_network=False`), istek bütçesi sınırlı ve kimlik bilgisi maskeleyici `Crossref`, `OpenAlex`, `OpenAIRE` ve `DOAJ` bağdaştırıcıları.
- `academic_pipeline/zotero_ris.py`, `deduplication.py`, `consolidation.py`, `zotero_reconciliation.py`, `zotero_final_reconciliation.py`: Anti-transitif muhafazakâr çift kayıt tespiti, sürüm çatışması ayrımı ve Zotero RIS envanter uzlaştırması.
- `academic_pipeline/reading_calibration.py`, `reading_management.py`, `excel_workbooks.py`, `notebooklm_prep.py`: Yapılandırılabilir öncelik puanlaması, formül-güvenli çok dilli `.xlsx` çalışma kitapları, kullanıcı okuma notu koruyucu takipçi ve epistemik-etiketli NotebookLM istem şablonları.
- `academic_pipeline/phase_a9_4_finalization.py`, `phase_a9_4_outputs.py`: Çoklu sağlayıcı onaylı muhafazakâr eksik alan zenginleştirmesi (`Volume`, `Issue`, `Pages`) ve geri alınabilir sürüm manifestosu.
- `academic_pipeline/weekly_runner.py`, `drive_bridge.py`: Haftalık kontrollü akademik keşif yürütücüsü, salt-okunur yerel senkronizasyon köprüsü (`--drive-source-dir`), kalıcı ISO-haftalık istek bütçesi defteri (`25/25/15/15`, toplam `80`, `\$0.00`), SHA-256 dosya tekilleştirme, tek-örnek çalışma kilidi ve zaman damgalı inceleme kuyruğu çıktıları.

## 3. Kurulum ve İzole Ortam
- Önerilen kurulum yalnızca bağımsız bir sanal ortam (`.venv`) içinde yapılır:
  ```bash
  python -m pip install --no-deps -r requirements-core.txt
  python -m pip check
  ```
- Çekirdek kütüphane yalnızca standart Python kütüphanesi ile sabitlenmiş `openpyxl==3.1.5` ve `et-xmlfile==2.0.0` paketlerini kullanır.

## 4. Yapılandırma, Harici Aday Alımı ve Gizlilik
- Örnek ayar şablonları: `config/pipeline.example.json`, `config/research_profile.example.json`, `config/weekly_schedule.example.json`, `config/mistral_inbox_schema.example.json` ve `.env.example`.
- Varsayılan ayarlarda **`allow_live_network: false`**, tüm API sağlayıcıları kapalı (`enabled: false`) ve `llm_provider: null` durumundadır.
- Kişisel Zotero `.ris` çıktıları, okuma takip çalışma kitapları, çalışma verileri ve `.env` dosyası yalnızca Git dışında bırakılmış `runtime_data/` dizini içinde tutulur.
- **Harici Aday Dosyaları ve Google Drive Desktop Köprüsü:** `drive_bridge.py` yalnızca yapılandırılmış tek bir senkronize keşif klasöründen (`--drive-source-dir <SYNC_SOURCE_DIR>`) şema-uyumlu `.json`, `.jsonl` ve `.csv` dosyalarını salt-okunur kopyalar; orijinal Drive dosyalarını silmez veya değiştirmez. Bağlantı testlerini (`_connection_test*`, `production_data: false`), `.md`/geçici dosyaları, eksik indirmeleri ve sentetik test verilerini dışlar; SHA-256 özetiyle çift alımı önler. Diğer arşiv/rapor klasörlerinden otomatik veri enjeksiyonu **yapılmaz**.
- **Haftalık Zamanlama ve Manuel Onay:** Windows Task Scheduler için ayrıcalıksız (`LeastPrivilege`), çakışma korumalı (`IgnoreNew`), `20` dakika zaman sınırlı ve komut satırı argümanlarında kimlik bilgisi içermeyen şablon [WEEKLY_OPERATIONAL_GUIDE.md](WEEKLY_OPERATIONAL_GUIDE.md) içinde belgelenmiştir. Gelen tüm adaylar `unverified_candidate` ve `Pending` statüsünde kalır; araştırmacı onayı olmadan aktif kütüphaneye, Zotero'ya veya NotebookLM'ye aktarılmaz.

## 5. Çevrimdışı Doğrulama ve Testler
- Tüm testleri ağ soketleri kapalıyken çalıştırmak için:
  ```bash
  python -m compileall -q academic_pipeline live_acceptance tests
  python -B -m unittest discover -s tests -t .
  ```
- Tüm testler sentetik test verileri (`tests/fixtures/*.json`) ile çalışır; test sırasında ağ erişimi `_BlockedSocket` ile engellenir.

## 6. Zotero Senkronizasyonu ve Güvenlik İlkeleri
- Bu yazılım canlı Zotero SQLite veritabanına **hiçbir zaman otomatik yazmaz**, kayıt silmez veya başlık benzerliğine dayanarak otomatik birleştirme yapmaz.
- Masaüstü Zotero'dan alınan RIS UTF-8 yedeği (notlar ve dosya ekleri işaretsiz) `runtime_data/` altında çevrimdışı olarak uzlaştırılır; onaylanan eksik `Volume`/`Issue`/`Pages` alanları kullanıcı onayıyla seçici biçimde uygulanır.
- Toplu RIS yeniden içe aktarımı kesinlikle önerilmez.

## 7. Sınırlılıklar
- Tam metin akademik iddia doğrulaması ve atıf onayı otomatikleştirilmez; sistem çıktısı tek başına atıf yeterliliği vermez.
- Üretim sunucu dağıtımı, otomatik Zotero veritabanı yazımı veya harici LLM/Mistral API çağrısı mevcut değildir.
- Yalnızca tekil keşif gelen kutusu salt-okunur alınır; diğer altı rapor/arşiv klasöründen otomatik veri enjeksiyonu yapılmaz ve test edilmiş çevrimdışı/pilot sonuçlar uzun süreli katılımsız üretim performansının yerine geçmez.
