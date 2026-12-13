# Geliştirme notları

Bu klasör, veri merkezindeki UPS'lerden SNMP ile veri almak için yazılan aracın çalışma kopyası. Kullanım kılavuzu `README.md` içinde. Bu dosya geliştirmeye devam ederken bilinmesi gerekenleri topluyor.

## Klasör yapısı

| Dosya | Görevi |
|---|---|
| `galaxy7000.py` | Çekirdek ve komut satırı. Bağımlılıksız SNMP v1/v2c istemcisi, profil sistemi, alarm okuma, mini DHCP sunucusu, seri konsol otomasyonu, pasif dinleme (tcpdump), CLI komutları |
| `galaxy_gui.py` | Yerel web arayüzü: `127.0.0.1:8765` üzerinde çalışan HTTP sunucusu, API uçları ve tek sayfalık HTML/JS arayüz (dosyanın içinde `PAGE` değişkeni) |
| `bacnet.py` | Bağımlılıksız BACnet/IP istemcisi: Who-Is/I-Am, ReadProperty (segmentsiz; object-list dizi indeksiyle okunur), yönlendirici arkasındaki cihazlar için DNET/DADR, nokta tanıma, isimden özet değer seçimi (`pick_kpis`), tür tahmini. Yazma servisi yok |
| `modbus.py` | Bağımlılıksız Modbus TCP okuyucu, sadece fonksiyon 03/04. Henüz izlemeye bağlı değil: chiller'ın register listesi gelince `fleet.py`'ye Modbus worker'ı ve profil eklenecek |
| `fleet.py` | `cihazlar.json` okuma/yazma, SNMP+BACnet alt ağ taraması, cihaz başına `Worker` iş parçacığı, `FLEET` özet ve detay |
| `profile_*.json` | Cihaz profilleri: hangi OID'nin ne olduğu, çarpanı, birimi, alarm eşiği |
| `baslat_mac.command`, `baslat_windows.bat` | Çift tıklamayla başlatıcılar (yönetici yetkisini kendileri ister) |
| `tests/` | Sahte UPS kartları ve testler |
| `kayitlar/` | İzleme sırasında oluşan CSV dosyaları (ilk kayıtta oluşur, git'e girmez) |

Python 3.8+ yeterli. Tek isteğe bağlı paket: seri konsol için `pyserial`.

## Mimari

```
Tarayıcı (PAGE)  ──HTTP──▶  galaxy_gui.py (API, Monitor, Job)  ──▶  galaxy7000.py
                                                                     ├─ SnmpClient (UDP 161)
                                                                     ├─ run_dhcp (UDP 67)
                                                                     ├─ ConsoleSession (RS232 9600-8N1)
                                                                     └─ listen_link (tcpdump)
```

- **Cihaza özel keşif (Tüm cihazlar):** Bir SNMP cihazı ilk izlendiğinde `discover_metrics()` bütün `profile_*.json` dosyalarındaki OID'lerin hepsini (alternatif adresler dahil) sorar; cevap verenler `kesif.json`'a cihaz başına kaydedilir. `build_discovered()` bunlardan cihaza özel profil kurar: sysObjectID'ye göre seçilen profil önce gelir, aynı OID ya da aynı anahtar ikinci kez alınmaz. 3 veya daha az cevap gelirse (kart açılıyor olabilir) kayıt yapılmaz, 30 okumada bir tekrar denenir. Cihaz detayındaki **Yeniden keşfet** kaydı silip baştan yapar. Profil dosyası değişirse kayıtlı OID listesi aynı kalır ama etiket/çarpan güncel profilden gelir.
- **Profil seçimi:** `detect_profile()` kartın `sysObjectID` değerine bakar ve profildeki `match` önekleriyle eşleştirir. Eşleşme yoksa MGE MIB'e, sonra UPS-MIB'e cevap veriyor mu diye bakar.
- **Profil biçimi:** `metrics` listesindeki her satırda `group`, `key`, `label`, `oid`, isteğe bağlı `scale`, `unit`, `enum`, `alarm_if`, `alarm_above`, `alarm_below`. `{p}` içeren satırlar `phases` kadar (L1–L3) çoğaltılır. Kartın vermediği OID'ler ilk okumada işaretlenip atlanır.
- **Ortak anahtarlar:** Grafik ve özet kartları `batt_charge`, `out_load_1..3` gibi ortak `key` adlarını kullanır. Yeni profil yazarken aynı adları kullanın.
- **Alarmlar:** `read_alarms()` önce standart UPS-MIB alarm tablosunu (`1.3.6.1.2.1.33.1.6.2`) okur, sonra MGE durum bayraklarına bakar. Bilinmeyen alarm kodları OID olarak gösterilir.
- **Güvenlik:** SNMP tarafı salt okunurdur (SET yok). Yerel sunucu sadece `127.0.0.1`'de dinler; POST istekleri `X-Galaxy: 1` başlığı ister (başka sitelerin istek atmasını engeller).

## Test

```bash
bash tests/run_tests.sh
```

Üç sahte kartı başlatır ve testleri çalıştırır:

| Sahte kart | Port | Taklit ettiği |
|---|---|---|
| `fake_agent.py` | 16161 | MGE Galaxy (MGE MIB + 3 aktif alarm) |
| `fake_vertiv.py` | 16162 | Vertiv Unity (UPS-MIB) |
| `fake_apc.py` | 16163 | APC NMC2 (PowerNet) |
| `fake_bacnet.py --kind crah` | 47809 | Liebert PCW iCOM CRAH (BACnet, 10 nokta, 1 aktif su alarmı) |
| `fake_bacnet.py --kind chiller --instance 2001` | 47810 | Chiller (BACnet, 6 nokta) |

`test_fleet.py` tarama, liste kaydı ve 5 cihazlı çoklu izlemeyi uçtan uca dener (biri bilerek cevapsız). `CIHAZ_DOSYASI` ortam değişkeni listeyi geçici bir dosyaya yönlendirir.

`fakecard.py` seri konsol menüsünü, `fake_tcpdump.sh` ve `tcpdump_sample.txt` pasif dinlemeyi taklit eder. Arayüzü sahte kartla denemek için: `python3 tests/fake_agent.py &` sonra arayüzde IP `127.0.0.1`. Port 161 dışındaki sahte kartlar için arayüz port seçmiyor; onları komut satırından `--snmp-port` ile deneyin.

## Sahada öğrenilenler (25–26 Kasım 2026)

| UPS (her birinden 3 adet) | Ağ kartı | Durum |
|---|---|---|
| Galaxy 7000 | MGE 66123, `172.17.16.16`, `MGEUPS/MGEUPS` | Bağlandı. Akü değerleri geliyor, kart 8 aktif alarm bildiriyor. Faz/yük OID'leri gelmiyor |
| Galaxy 5000 → **aslında Galaxy PW 120 kVA** (etiketten) | MGE Transverse 66074 ya da eski SNMP 10BT kartı | Kart ağa hiç paket göndermiyor, DHCP istemiyor. Port ışığı sabit yeşil. IP bilinmiyor |
| Vertiv Liebert APM Plus | IntelliSlot Unity | DHCP bekliyordu, geçici IP verildi. Web arayüzü sadece HTTPS (`Liebert/Liebert`). SNMP kapalı |

Diğer bilgiler:
- APC NMC2 kartları (MAC `00:C0:B7…`) varsayılan olarak sadece DHCP ile IP alır, yedek IP'leri yoktur; giriş `apc/apc`.
- Mac'te 169.254.x.x trafiği Wi-Fi'den çıkabilir; dinleme ve denemelerde Wi-Fi kapalı olmalı.
- Kart eski bir IP isterse DHCP sunucusu NAK gönderip yeni IP'yi kabul ettirir.
- DHCP sunucusu her MAC adresine sırayla ayrı IP verir (aynı kart hep aynı IP'yi alır).
- Aynı modeldeki kartlar aynı varsayılan IP ile gelir: statik IP'ler kartlar ortak ağa alınmadan önce tek tek verilmeli.

## Yapılacaklar

- [ ] **Galaxy 7000 profili:** Ham veri sekmesinden "MGE UPS (tümü)" ve "Standart UPS-MIB" dallarını kaydedip faz, yük ve alarm OID'lerini düzelt; 8 alarmın kodlarını Türkçe adlara bağla.
- [ ] **Galaxy PW (eski adıyla Galaxy 5000):** Kartın türünü yuvadaki etiketten belirle. SNMP 10BT ise varsayılan IP `168.8.<MAC 5. bayt>.<MAC 6. bayt>` / 255.255.0.0; ayarı HWConf yazılımıyla yapılır, jumper 2-3 fabrika ayarına döndürür. Kartın IP'sini seri konsoldan (66074 menüsü test edilmedi, gerekirse terminal modu) ya da ağ ekibinin IP planından öğren; kart türünü etiketinden doğrula.
- [ ] **Vertiv:** Web arayüzünden SNMP'yi aç, SNMPv1 erişim listesine izleme bilgisayarını ekle, statik IP ver. Sonra UPS-MIB profilini gerçek veriyle doğrula.
- [ ] **Statik IP planı:** ağ `10.50.12.0/22`, maske `255.255.252.0`, ağ geçidi `10.50.12.1`, cihazlar şimdilik `10.50.15.5–.22` (18 adres). 9 UPS'ten sonra CRAH ve chiller'lar da bu aralığa girecek; sayıları kesinleşince aralık genişletilecek. Galaxy 7000 #1'e `10.50.12.5` girildi, plana göre `10.50.15.5` olmalı: kontrol et.
- [ ] **CRAH:** Liebert PCW Unity kartında BACnet IP'yi aç, gerçek nokta adlarıyla `pick_kpis` kurallarını doğrula.
- [ ] **Chiller:** ekran biçimi York/JCI VSD vidalı chiller (YVAA/YCIV/YCAV/YVWA) gösteriyor; etiketten model kesinleşecek. Panelde Ethernet yok (Port 1 TB3 RS-485). Panodaki gateway'i (SC-EQ / E-Link / üçüncü parti) belirle. BACnet IP çıkarsa hazır; Modbus TCP çıkarsa register listesine göre Modbus profili + `fleet.py` worker'ı yaz.
- [ ] CRAH için SNMP profili (Liebert LGP MIB, 476) — BACnet açılamazsa.
- [x] Birden çok cihazı aynı anda izleme (6 · Tüm cihazlar).
- [ ] Dinlemede tek kart görülünce onay beklemeden otomatik bağlanma.
- [ ] Windows'ta pasif dinleme (Npcap/pktmon).

## Asıl sistem için kararlar (konuşulanlar)

- Toplayıcı ve API: Go. BACnet için ayrı bir Python servisi (`bacpypes3`). Servisler Redis üzerinden ortak bir veri sözleşmesiyle haberleşir.
- Son değerler: Redis/Valkey. Geçmiş: VictoriaMetrics. Ayarlar ve alarm geçmişi: PostgreSQL.
- Arayüz cihazlarla doğrudan konuşmaz; toplayıcı her cihazı tek başına sorgular.
- Cihazlar tek bir yönetim VLAN'ında olacak; izleme sunucusu o VLAN'da, toplayıcı salt okunur.
- Protokoller: UPS'ler için SNMP, chiller/CRAH için BACnet/IP, enerji analizörleri için Modbus TCP.

Sunum: [UPS'lerden Veri Almak: Ethernet, IP ve SNMP](https://claude.ai/artifact/TF7Njhyeex8PQXZzEGMDZs)

## Alarm adları okunamayan kartlar (2026-12-01)

Bazı MGE Network Management Card & Modbus/JBus kartları (ör. 10.50.12.5–7, Galaxy 7000 500 kVA) SNMP'de `upsAlarmsPresent` sayısını verir ama `upsAlarmTable`'ı hiç sunmaz (v1, v2c, doğrudan GET hepsi boş). `read_alarms()` sırayla şunu dener:
1. Normal walk, 2. üst daldan walk + `upsAlarmDescr.N` doğrudan GET + v2c (`_alarm_fallback`; işe yaramazsa 20 okumada bir tekrar), 3. APC PowerNet durum bitleri (`_apc_state_alarms`), 4. kartın web sayfası `http://IP/ups_propAlarms.htm` (`fetch_mge_web_alarms`, sadece GET, gerekirse MGEUPS/MGEUPS). Web listesi gelirse kartın tam listesi sayılır. Örnek sayfa: `tests/mge_alarms_sample.htm`.
- Döküm: `python3 galaxy7000.py alarm-dump IP` → `kayitlar/alarm_dokum_*.json`; `--diff ESKI YENI` iki dökümü karşılaştırır.

## MAC adresinden cihaz bulma

`macbul.py` (arayüzde 3 · Cihaza IP ver → en üstteki kart). Alt ağa SNMP + BACnet yoklaması atar, `arp -an` ile MAC→IP eşler; `--listen N` (sudo) ile tcpdump'tan aynı IP'yi kullanan kartları (169.254.24.7 çakışması) ve DHCP bekleyenleri de gösterir. Liste `mac_listesi.txt`'de saklanır. Hiçbir ayar yazmaz.

## Vertiv V1A ön profili
10.50.12.18–21 adreslerinde Modbus CRAH kayıtlarına profil uygulanır. Diğer Modbus cihazları ham kalır. FC04 ve FC02 kullanılır. Doküman adresi -1 varsayılmıştır; sahada HMI ile karşılaştırılmalıdır. 54 isimlendirilmiş alarm ve diğer olayların kodları gösterilir; tam register kataloğu değildir. Alarm yok sonucu doğrulama tamamlanana kadar verilmez. Eski cihazlar.json dosyanızı koruyun. Kaynak: https://www.vertiv.com/4967c0/globalassets/products/thermal-management/room-cooling/vertiv-liebert-pcw-ph-models-chilled-water-floor-mount-cooling-unit/liebert-pdx-and-liebert-pcw-v1a-application-monitoring-user-guide-installer-user-guide-for-liebert-icom-3.pdf

## Vertiv Liebert PCW V1A CRAH'lar (Modbus TCP, 2026-12-02)

`vertiv_profile.py` + `vertiv_pcw_v1a.json`. Nokta listesi Vertiv'in "Liebert PDX and Liebert PCW V1A Application Monitoring Installer/User Guide" (iCOM 3) dokümanının 5. bölümünden alındı (`kayitlar/dokuman/`). Alarmlar: Input Status (FC02) 1–246, her birinin adı ve türü (Alarm/Warning/Message) JSON'da; mesajlar alarm sayılmaz. Ölçümler: FC04 (dönüş 53, nem 58, besleme 62, su 96/97, durum 280, fanlar 247–252/420–421). Genel alarm/uyarı bayrakları coil 1029/1030 (FC01). Dokümandaki numaralar 1'den başlar; protokol adresi = numara + offset. Offset (-1 ya da 0) ilk bağlantıda değerlerin makul olup olmadığına bakılarak seçilir; `cihazlar.json`'da `modbus_offset` ile sabitlenebilir. Canlı doğrulama: `python3 vertiv_profile.py IP`. Test: `tests/fake_pcw.py`, `tests/test_vertiv.py`. CRAH türündeki Modbus cihazları varsayılan olarak bu profili kullanır (fleet.py'deki sabit IP listesi kaldırıldı).
