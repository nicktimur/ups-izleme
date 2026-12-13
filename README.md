# Veri Merkezi Cihaz Aracı (UPS · CRAH · Chiller)

## Arayüz (2026-12 sürümü)

Uygulama açılınca **İzleme** ekranı gelir ve `cihazlar.json` içindeki cihazlar kendiliğinden izlenmeye başlar (istemezseniz `--no-autostart`).
- Üstte genel durum ve özet kutucuklar: çevrimiçi UPS, aktif alarm, ortalama yük, en düşük akü, aküde/bypass sayısı.
- Her UPS için kart: yük göstergesi, akü doluluğu ve kalan süre, L1/L2/L3 faz yükleri, giriş/çıkış gerilimi, frekans, son 20 dakikanın yük eğrisi. Karta tıklayınca sağdan ayrıntı paneli açılır (son 1 saat grafikleri ve tüm değerler).
- Diğer bütün bölümler sol menüdedir (☰ ile açılır/kapanır): Alarmlar ve kayıtlar, Cihaz listesi ve tarama, Tek UPS canlı izleme, Ham veri, Kartı bul, Cihaza IP ver, Bilgisayar ve ağ ayarı.
- Sağ üstteki düğmeyle açık/koyu tema seçilir.
- Kayıtlar `kayitlar/` klasörüne yazılır: `alarm_gecmisi.csv` (alarm başlangıç/bitiş ve iletişim kesintileri, uygulama yeniden açılınca geri yüklenir) ve `olcumler_YYYYMMDD.csv` (her UPS için dakikada bir ölçüm). Dosyalar Excel'de açılır (noktalı virgül ayraçlı).
- Önceki sürüm `_yedek_20261211/` klasöründe.

## Tüm cihazlar: statik IP'li ağda hepsini birden izlemek

Cihazlar switch'e bağlanıp statik IP aldıktan sonra kullanılacak bölüm: arayüzde **6 · Tüm cihazlar**.

1. **Bilgisayarı cihaz ağına alın.** Plana göre: boş bir `10.50.12.x` ya da `10.50.15.x` adresi, maske `255.255.252.0`, ağ geçidi `10.50.12.1`. (Maske /22 olmalı; yoksa `10.50.12.1` ile `10.50.15.x` aynı ağda görünmez.)
2. **Tara.** Alt ağ `10.50.12.0/22`. Araç her adrese SNMP ve BACnet sorar, hiçbir ayarı değiştirmez. Bulunanlar türüyle (UPS / CRAH / Chiller) listelenir; tür ve ad düzeltilebilir.
3. **Seçilenleri listeye ekle → Kaydet.** Liste `cihazlar.json` dosyasına yazılır. Bulunamayan bir cihaz **+ SNMP / + BACnet cihazı ekle** ile elle eklenir.
4. **İzlemeyi başlat.** Her cihaz kendi iş parçacığında okunur; cevap vermeyen cihaz diğerlerini bekletmez. Üstte tür bazında özet (kaç cihaz cevap veriyor, kaçında alarm var), altında her cihazın ana değerleri durur. Karta tıklayınca tüm noktalar açılır.

| Cihaz | Protokol | Cihazda açılması gereken |
|---|---|---|
| UPS (Galaxy 7000, Galaxy PW, APM Plus) | SNMP v1/v2c, UDP 161 | SNMP açık, community `public` (Vertiv'de bilgisayarın IP'si SNMPv1 erişim listesinde) |
| Liebert PCW CRAH (iCOM, Unity kart) | BACnet/IP, UDP 47808 | iCOM servis menüsü → BMS / Network, ya da Unity web → Protocols → BACnet IP etkin; IP, maske, ağ geçidi aynı yerden |
| Chiller | BACnet/IP (çoğu marka) | Chiller'ın BMS/BACnet kartı. Sadece Modbus TCP konuşuyorsa ayrıca eklenecek |

BACnet'te cihaz kendi noktalarını adı ve birimiyle söyler; araç "dönüş/besleme sıcaklığı, nem, fan, vana, çıkış/giriş suyu, güç" gibi değerleri isimlerinden seçip özet karta koyar. Adında *alarm / fault / arıza* geçen ikili noktalar aktifse alarm sayılır.

### CRAH ve chiller'a IP vermek
Arayüzde **3 · Cihaza IP ver** sekmesinin en üstünde:
- **CRAH (Liebert PCW / iCOM):** IP, iCOM ekranından verilir: Service (parola 5010) → BMS & Teamwork Setup → IS-Unity Setup → Configuration → Network → IPv4. Önce BMS Setup → IntelliSlot Card Settings → Monitoring Protocol'e bakın: "Embedded" değilse ve değiştirecekseniz iCOM yeniden başlar ve ünite birkaç dakika soğutmaz. Bilgisayarla yapmak için **Bilgisayarı al ve CRAH'ı bul** (169.254.24.7, tek başına bağlıyken).
- **Chiller (York / JCI, ekran biçiminden):** kontrol panelinde Ethernet yok, BMS bağlantısı RS-485 (Port 1, TB3). IP, panodaki ağ geçidine (SC-EQ, E-Link ya da RS-485→Ethernet gateway) verilir.
- **Bu IP'yi kontrol et:** verilen IP'de web, SNMP, BACnet ve Modbus TCP'den hangisinin açık olduğunu gösterir. Hiçbir şey yazmaz.

Modbus TCP için: `python3 modbus.py 10.50.15.20 --find-unit` ve `python3 modbus.py 10.50.15.20 --start 0 --count 20` (sadece okuma).

**Uyarı:** Liebert iCOM'daki teamwork (U2U) Ethernet portu ayrı bir ağdır, izleme switch'ine bağlanmaz. İzleme için Unity kartın kendi Ethernet portu kullanılır.

Komut satırından BACnet: `python3 bacnet.py scan 10.50.12.0/22` ve `python3 bacnet.py points 10.50.15.12 --watch 5`.

---

Aşağısı tek bir UPS'i doğrudan bilgisayara bağlayıp ilk ayarını yapmak içindir.


## Desteklenen kartlar
| UPS | Ağ kartı | Bilgisayara verilecek IP | Kartın varsayılan IP'si | Profil |
|---|---|---|---|---|
| MGE / APC Galaxy 7000 | Network Management Card & Modbus/Jbus (66123) | 172.17.16.1 / 255.255.0.0 | 172.17.16.16 | `profile_galaxy7000.json` (MGE MIB) |
| MGE Galaxy 5000 | MGE SNMP/Web Card (66074) | 172.17.16.1 / 255.255.0.0 | 172.17.16.16 | `profile_galaxy7000.json` (MGE MIB) |
| Galaxy 5000 (yükseltme kitli), 2012 sonrası Galaxy 7000 | APC NMC2 (AP9630 / AP9631 / AP9635) | 192.168.10.1 / 255.255.255.0 | Yedek IP yok: DHCP ile verin | `profile_apc_powernet.json` (PowerNet MIB) |
| Vertiv Liebert APM Plus ve diğer Liebert UPS'ler | IntelliSlot Unity (IS-UNITY-DP / SNMP) | 169.254.24.1 / 255.255.0.0 | 169.254.24.7 | `profile_ups_mib.json` (standart UPS-MIB) |

Web girişleri: MGE kartları `MGEUPS / MGEUPS`, APC NMC2 `apc / apc`, Vertiv Unity `Liebert / Liebert`.

**APC NMC2 kartı:** Kartın MAC adresi `00:C0:B7` ile başlar. Varsayılan olarak sadece DHCP ile IP alır. Bilgisayara 192.168.10.1/24 verip arayüzün 3. sekmesinden DHCP'yi başlatın; kayıtta "(APC NMC kartı)" satırı görünür. SNMP, kartın web arayüzünde Configuration → Network → SNMPv1 altında açılır. 3 faz tablolarındaki değerleri ilk bağlantıda UPS paneliyle karşılaştırın.

Kartın türü sysObjectID ile otomatik tanınır ve uygun profil seçilir. Tanınmayan UPS'lerde standart UPS-MIB profili denenir.

## En kolay yol: kartın mevcut IP'sini dinleyerek bulmak (kartın ayarına dokunmadan)

Arayüzde **2 · Kartı bul** sekmesinin en üstündeki bölüm:
1. Kartın bağlı olduğu Ethernet arayüzünü seçin (Mac'te `USB 10/100 LAN (en7)` gibi) ve **Dinlemeyi başlat**'a basın.
2. Kartın Ethernet kablosunu çıkarıp 5 saniye sonra yeniden takın. Kart açılırken kendini ağa duyurur.
3. Tabloda kart görünür:
   - **IP'si var:** **Bu ağa geç ve bağlan**'a basın. Bilgisayar kartın ağından boş bir IP alır, kart SNMP ile bulunur ve canlı izleme başlar.
   - **DHCP bekliyor:** Kartın kayıtlı bir IP'si yoktur. **Geçici IP ver ve bağlan**'a basın. Bilgisayar 192.168.10.1 olur, karta geçici olarak 192.168.10.2 verilir ve bağlanılır.

Bu akış kartın hiçbir ayarını değiştirmez. Dinleme Mac ve Linux'ta çalışır, yönetici yetkisi ister (`baslat_mac.command` bunu zaten sağlar). Windows'ta dinleme için Wireshark/Npcap gerekir; orada DHCP bekleyen kartlar için 3. sekmedeki DHCP'yi kullanın.

Komut satırı karşılığı: `sudo python3 galaxy7000.py listen --iface en7`

Kart IP'de bulunduğu halde SNMP'ye cevap vermiyorsa kartta SNMP kapalı ya da community adı farklıdır. Bunu görmek için kartın web arayüzünü açın. Vertiv Unity kartlarında SNMP'nin açılması ve bilgisayarın erişim listesine eklenmesi gerekebilir; bu, veri almak için yapılması gereken tek ayardır.

### Vertiv Unity kartı için ek adımlar
Unity kartında SNMP'yi web arayüzünden açmanız gerekebilir:
1. Bilgisayara 169.254.24.1 / 255.255.0.0 verin ve tarayıcıda `http://169.254.24.7` adresini açın. Ayar değiştirmek için **Edit**'e basınca varsayılan kullanıcı ve parola **Liebert / Liebert**.
2. **Communications → Protocols** altında SNMP'yi etkinleştirin.
3. **SNMPv1 Access** (v1/v2c erişim listesi) bölümüne bilgisayarınızın IP'sini ekleyin ve community adını okuma yetkisiyle tanımlayın.
4. Kaydedip aramayı tekrarlayın.

Menü adları firmware sürümüne göre biraz farklı olabilir. Unity kartında seri konsol ve DHCP adımları gerekmez; IP ayarı web arayüzünden yapılır.

---

# Ayrıntılar

MGE / APC Galaxy 7000 UPS'teki **Network Management Card & Modbus/Jbus (66123)** kartına tek bir Ethernet kablosuyla PC'den bağlanmak için hazırlanmış araç. Araçla şunları yapabilirsiniz:

- PC'ye statik IP vermek
- Kartın IP'sini öğrenmek, statik IP vermek ya da fabrika ayarlarına döndürmek (seri konsoldan)
- Kart DHCP modundaysa ona PC'den IP vermek (mini DHCP sunucusu)
- Kartı bulmak, kimlik bilgilerini ve bütün SNMP verisini okumak
- Canlı değerleri terminalde ya da tarayıcıda izlemek, CSV'ye kaydetmek

Araç Windows ve Linux'ta çalışır. Python 3.8 veya üstü yeterli; ek paket gerekmez. Sadece seri konsol komutu için `pip install pyserial` gerekir.
**SNMP tarafı salt okunurdur:** UPS'e hiçbir komut ya da ayar yazmaz.

## Dosyalar
| Dosya | Ne işe yarar |
|---|---|
| `galaxy_gui.py` | Grafik arayüz (tarayıcıda açılır) |
| `baslat_mac.command` | Mac'te çift tıklayarak arayüzü açar |
| `baslat_windows.bat` | Windows'ta çift tıklayarak arayüzü açar |
| `galaxy7000.py` | Komut satırı aracı; arayüz de bunu kullanır |
| `bacnet.py` | Salt-okunur BACnet/IP istemcisi (CRAH, chiller) |
| `modbus.py` | Salt-okunur Modbus TCP okuyucu (chiller gateway'leri) |
| `fleet.py` | Cihaz listesi ve hepsini birden izleme |
| `cihazlar.json` | Kaydedilen cihaz listesi (ilk kayıtta oluşur) |
| `profile_galaxy7000.json` | Okunacak değerlerin listesi: OID, etiket, çarpan, birim, alarm eşiği. Düzenlenebilir |
| `kayitlar/` | Canlı izlemede tutulan CSV kayıtları (ilk kayıtta oluşur) |

## Arayüz (önerilen kullanım)

Arayüz bilgisayarınızda küçük bir yerel sunucu açar ve tarayıcıda görünür. Sadece o bilgisayardan erişilebilir, internete çıkmaz.

### Gerekenler
- **Python 3.8 veya üstü.** Mac'te `python3 --version` ile kontrol edin; yoksa Terminal'de `xcode-select --install` çalıştırın. Windows'ta python.org'dan kurun ve kurulumda **"Add python.exe to PATH"** kutusunu işaretleyin.
- **pyserial:** Sadece seri konsol için gerekir. Başlatma dosyaları eksikse kendisi kurar (internet gerekir).

### Mac'te çalıştırma
1. Zip'i açın, klasöre girin.
2. `baslat_mac.command` dosyasına çift tıklayın. Mac "tanımlanamayan geliştirici" uyarısı verirse dosyaya **sağ tıklayıp Aç** deyin, açılan pencerede de **Aç**'a basın.
3. Terminal'de Mac kullanıcı parolanız istenir. Yazarken ekranda görünmez; yazıp Enter'a basın.
4. Tarayıcıda arayüz kendiliğinden açılır. Açılmazsa Terminal'de yazan adresi (`http://127.0.0.1:8765/`) tarayıcıya yapıştırın.

Terminal ile: `cd` ile klasöre girip `sudo python3 galaxy_gui.py`

### Windows'ta çalıştırma
1. Zip'i bir klasöre çıkarın (zip içinden doğrudan çalıştırmayın).
2. `baslat_windows.bat` dosyasına çift tıklayın. Yönetici izni sorulur, **Evet** deyin.
3. Tarayıcıda arayüz açılır.

Terminal ile: Komut İstemi'ni **Yönetici olarak çalıştır** ile açıp klasöre girin, `python galaxy_gui.py` yazın.

Kapatmak için siyah pencerede `Ctrl+C`'ye basın ya da pencereyi kapatın.

### Arayüzde adımlar
| Sekme | Ne yapılır |
|---|---|
| **1 · Bilgisayar** | Ethernet arayüzünü seçin, **172.17.16.1 / 255.255.0.0** verip "IP'yi uygula"ya basın. İş bitince "Otomatiğe geri al" ile eski haline döndürebilirsiniz |
| **2 · Kartı bul** | "Ara"ya basın. Kart bulununca satırdaki **İzle** düğmesi sizi doğrudan canlı izlemeye götürür |
| **3 · Cihaza IP ver** | Kart bulunamazsa: seri konsoldan ayarları okuyup kalıcı statik IP yazın, ya da DHCP ile geçici IP verin |
| **4 · Canlı izleme** | Akü, yük, kalan süre kartları; son 1 saatin grafiği; alarm ve olay günlüğü; bütün değerlerin tablosu; CSV kaydı ve indirme |
| **5 · Ham veri** | Kartın verdiği bütün SNMP değerlerini okuyun, filtreleyin, TXT olarak indirin. Profilde olmayan değerleri bulmak için |

Yönetici yetkisi olmadan da arayüz açılır. O durumda sadece "IP'yi uygula" ve "DHCP" çalışmaz; bilgisayarın IP'sini işletim sisteminin ağ ayarlarından elle verebilirsiniz.

---

## Komut satırı kullanımı

Arayüzün yaptığı her şey komut satırından da yapılabilir. Bu bölümden sonrası komut satırını anlatıyor.

## Mac ve Windows farkları

| | macOS | Windows |
|---|---|---|
| Python | `python3` (Xcode Command Line Tools ya da Homebrew ile gelir) | `python` veya `py` (python.org'dan) |
| Yetki | Komutun başına `sudo` | Terminali "Yönetici olarak çalıştır" ile açın |
| `pc-ip --iface` | **Servis adı**, örneğin `"USB 10/100/1000 LAN"`. Liste: `networksetup -listallnetworkservices` | Arayüz adı, örneğin `"Ethernet"`. Liste: `netsh interface ipv4 show interfaces` |
| `dhcp --iface` | **BSD adı**, örneğin `en7`. Liste: `networksetup -listallhardwareports` | Gerekmez |
| Seri port | `/dev/cu.usbserial-XXXX` (`tty.` değil, `cu.` olanı kullanın) | `COM3` gibi |
| Güvenlik duvarı | `dhcp` veya `serve` ilk çalıştığında Python için "gelen bağlantılara izin ver" sorulursa izin verin | Bağlantıyı **Özel ağ** yapın, Python'a izin verin |

**Mac'e özel notlar:**
- Çoğu Mac'te Ethernet portu yok; USB-C/Thunderbolt Ethernet adaptörü kullanın. Adaptör takılınca `networksetup -listallnetworkservices` listesinde görünür.
- Deneme sırasında **Wi-Fi'yi kapatmanız** iyi olur. Böylece trafik yanlışlıkla Wi-Fi'den gitmez ve adres çakışması yaşanmaz.
- USB-RS232 adaptörlerin çoğu (FTDI, CH340) macOS'ta sürücüsüz çalışır. Bazı Prolific (PL2303) modelleri üreticinin sürücüsünü ister.

Örnek (Mac):
```bash
sudo python3 galaxy7000.py pc-ip --ip 172.17.16.1 --mask 255.255.0.0 --iface "USB 10/100/1000 LAN" --apply
python3 galaxy7000.py find
sudo python3 galaxy7000.py dhcp --server-ip 192.168.10.1 --offer-ip 192.168.10.2 --iface en7
python3 galaxy7000.py serial --port /dev/cu.usbserial-1410 --ip 192.168.10.2
```
Aşağıdaki örneklerde `python` yazan yerlerde Mac'te `python3` kullanın; yetki gereken komutların başına da `sudo` ekleyin.

---

## 1. Kablolama
- Kartın **ETHERNET** portunu PC'nin Ethernet portuna normal bir Cat5e/Cat6 kabloyla bağlayın. Modern ağ kartları düz ve çapraz kabloyu kendisi ayırt eder (auto-MDIX).
- Kart 10/100 Mbit çalışır. Kartın 10M/100M ışıklarından biri yanmalı.
- Kartta iki RS232 portu vardır. **Settings/Sensor** portu yapılandırma konsoludur (9600-8N1). **UPS data** portu UPS iletişimi içindir; ona dokunmayın.
- Kartı ya da kabloyu takıp çıkarmak UPS'in çıkışını etkilemez. Kart çalışırken takılıp çıkarılabilir.

## 2. Kartın IP'sini bilmiyorsanız: üç yol

Kartın kılavuzuna göre kart varsayılan olarak **DHCP/BOOTP** modundadır. DHCP sunucusu bulamazsa **172.17.16.16 / 255.255.0.0** yedek adresini kullanır.

### Yol A – Yedek IP'yi denemek (en kolay)
```bash
# Windows'ta "Yönetici olarak çalıştır" ile açılmış terminalde:
python galaxy7000.py pc-ip --ip 172.17.16.1 --mask 255.255.0.0 --iface "Ethernet" --apply
python galaxy7000.py find
```
`find` komutu kartı bulursa doğrudan 3. adıma geçin.

### Yol B – Seri konsoldan okumak ve statik IP vermek (en güvenilir)
Bunun için kartın kendi seri kablosu (3402226700) ve bir USB-RS232 dönüştürücü gerekir.
```bash
pip install pyserial
python galaxy7000.py serial --list                     # COM portunu bul
python galaxy7000.py serial --port COM3                # sadece mevcut ağ ayarlarını göster
python galaxy7000.py serial --port COM3 --ip 192.168.10.2 --mask 255.255.255.0 --gw 0.0.0.0
```
Araç menüye `MGEUPS` ile girer, DHCP'yi kapatır, IP, maske ve gateway'i yazar, "Done" mesajını bekler, sonra onay isteyip kartı yeniden başlatır. Yeniden başlatma **sadece ağ kartını** etkiler, UPS çalışmaya devam eder. Kart yaklaşık 1 dakika içinde yeni IP'yle açılır.

- Fabrika ayarlarına dönmek için `--factory` ekleyin (menüde 4. seçenek). Hangi ayarların sıfırlanacağı kılavuzda yazmıyor; ağ dışındaki ayarlar da sıfırlanabilir. Araç önce onay ister.
- Otomatik akış takılırsa elle devam edebilirsiniz: `python galaxy7000.py serial --port COM3 --terminal`. Menü adımları: **2** (Network configuration) → **2** (Modify) → soruları cevaplayın → "Done" → **0** → **1** (Reset) → **2** (Restart).

### Yol C – PC'den DHCP ile IP vermek (seri kablo yoksa)
```bash
python galaxy7000.py pc-ip --ip 192.168.10.1 --iface "Ethernet" --apply
python galaxy7000.py dhcp --server-ip 192.168.10.1 --offer-ip 192.168.10.2      # yönetici olarak
```
Kart bir istek gönderince ekranda MAC adresi ve verilen IP görünür. MGE kartlarının MAC adresi `00:06:23` ile başlar. İsteği hızlandırmak için Ethernet kablosunu çıkarıp yeniden takabilirsiniz. Windows Güvenlik Duvarı Python'a izin isterse **Özel ağ** için izin verin.
Bu yolla verilen IP kalıcı değildir. Sonrasında web arayüzünden (`http://192.168.10.2/`, kullanıcı ve parola `MGEUPS`) **Network** menüsünde statik IP girin.

## 3. Veri almak

Önce web arayüzünden SNMP'nin açık olduğunu ve community adını kontrol edin. Aşağıdaki örneklerde `public` kullanılıyor. Kart SNMPv1 desteklediği için araç varsayılan olarak v1 kullanır.

```bash
python galaxy7000.py info 192.168.10.2                          # kart ve UPS kimliği
python galaxy7000.py walk 192.168.10.2 --save walk.txt          # MGE dalının tamamı (ham veri)
python galaxy7000.py watch 192.168.10.2                         # canlı değerler, 5 sn'de bir
python galaxy7000.py watch 192.168.10.2 --interval 10 --csv ups.csv    # aynı zamanda CSV kaydı
python galaxy7000.py serve 192.168.10.2                         # tarayıcıda http://localhost:8080
```
Community farklıysa `--community ozelad` ekleyin.

**Okunan değerler:** akü doluluğu, kalan süre, akü gerilimi, akımı ve sıcaklığı; faz faz giriş ve çıkış gerilimi, frekansı ve akımı; faz başına yük yüzdesi; akü modu, bypass, şebeke yok, inverter kapalı, aşırı yük, aşırı sıcaklık, akü arızası ve akü değişimi gibi durum bilgileri. Kart standart UPS-MIB'i (RFC 1628) de destekliyorsa onun değerleri de ayrı bir grupta görünür. Kartın vermediği değerler otomatik atlanır.

Alarm eşiğini aşan değerler kırmızı görünür. Varsayılan eşikler: akü %40'ın altında, kalan süre 10 dakikanın altında, yük %90'ın üstünde, akü sıcaklığı 35°C'nin üstünde, ve durum bilgilerinde "EVET". Eşikleri profil dosyasından değiştirebilirsiniz.

## 4. İlk bağlantıda mutlaka yapın: değerleri doğrulayın

Profildeki OID'ler ve çarpanlar (örneğin gerilimin 0,1 V birimle gelmesi) NUT'un MGE MIB tanımından alındı. Firmware'e göre farklı olabilir. Bu yüzden:
1. `walk ... --save walk.txt` ile ham veriyi alın.
2. `watch` ekranındaki değerleri UPS'in ön panelindeki değerlerle karşılaştırın.
3. Uyuşmayan bir değer olursa `profile_galaxy7000.json` içinde o satırın `scale` (çarpan) değerini düzeltin, ya da `walk.txt`'ten doğru OID'yi bulup yazın.

## Sorun giderme
| Belirti | Kontrol edin |
|---|---|
| `find` hiçbir şey bulmuyor | PC'nin IP'si kartla aynı subnet'te mi? Kartın Ethernet ışığı yanıyor mu? Community doğru mu (`--community public private`)? Kart DHCP bekliyor olabilir (Yol C) |
| `pc-ip --apply` başarısız | Terminali yönetici olarak açın. Arayüz adını `netsh interface ipv4 show interfaces` ile kontrol edin |
| `dhcp` "port 67 açılamadı" diyor | Yönetici yetkisi gerekli. PC'de İnternet Bağlantı Paylaşımı ya da başka bir DHCP servisi açıksa kapatın |
| Seri menü açılmıyor | Doğru COM portu mu, 9600-8N1 mi? Kartın kendi kablosu mu? `--terminal` ile Enter'a basıp `MGEUPS` yazmayı deneyin |
| Bazı değerler `-` ya da hiç yok | Kart o OID'yi desteklemiyor. `walk` çıktısında karşılığını arayın |

## Notlar
- Bu araç tek bir UPS ve doğrudan bağlantı için hazırlandı. Kod ileride kurulacak çok cihazlı sistemin SNMP toplayıcısına temel olacak şekilde yazıldı: istemci bağımlılıksız ve tek UDP soketi kullanıyor, değer tanımları profil dosyasında duruyor.
- Testler sahte bir SNMP ajanı, sahte DHCP paketleri ve kartın menüsünü taklit eden bir simülasyonla yapıldı. Gerçek kartın konsol mesajları biraz farklıysa otomatik seri akış takılabilir; o durumda `--terminal` ile elle devam edin.

### Modbus TCP (deneysel)
6. sekmede Modbus TCP kutusunu seçin. İlk deneme için yalnızca yetkili cihaz IP'sini girin (10.50.12.18), alt ağı boş bırakın. FC03 adres 0, Unit ID 1 ile keşif yapılır; sadece geçerli okuma cevabı cihaz olarak listelenir. Modbus cihazı elle de eklenebilir. İzleme şu an FC03 adres 0–1 ham değerlerini gösterir; model ve alarm haritası doğrulanmadığından alarm durumu bilinmiyor. SNMP/BACnet korunmuştur. Modbus varsayılan olarak taramada kapalıdır.
