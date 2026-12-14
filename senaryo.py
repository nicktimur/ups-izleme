# -*- coding: utf-8 -*-
"""
senaryo.py - Gercek bir olayin (13.12.2026, jenerator yakit dolumu icin kapatildi, 8 UPS ~4,5 dk aküde)
alarm akisi. Testlerde ve "deneme e-postasi"nda e-posta tasariminin ayni olayda nasil gorundugunu
gostermek icin bildirim.Notifier'a sahte saatle yeniden oynatilir.

Satir: saniye;a(alarm)/o(bitti);UPS sirasi (0-7);alarm adi;alarm kimligi
Aku yuzdeleri ve kalan sureler olayin gercek olcumu degildir: o gunku 12:30 olcumlerinden turetilmistir.
"""
import time

NAMES = ["UPS 1", "UPS 2", "UPS 3", "UPS 4", "UPS 5", "UPS 6", "UPS 7", "UPS 8"]
BASE = [(100, 104, 3.3), (99, 103, 3), (99, 103, 3), (99, 179, 3.3), (99, 507, 2), (99, 180, 4), (99, 180, 3), (99, 120, 5)]
BATT_KEYS = ("aküde çalışıyor", "şebeke yok", "çıkış kaynağı", "aküde geçen süre")
START = "2026-12-13 12:51:04"
EVENTS = """
0;a;1;Aküde çalışıyor;aküde çalışıyor
0;a;1;Bypass AC alarmı (×2);bypass ac alarmı
0;a;1;Giriş hatalı;giriş hatalı
0;a;1;Son giriş arızası: Şebeke kesik;son giriş arızası
0;a;1;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
0;a;1;Şebeke yok;şebeke yok
2;a;3;Aküde geçen süre: 60 sn;aküde geçen süre
2;a;3;Çıkış kaynağı: AKÜ;çıkış kaynağı
2;a;4;Aküde geçen süre: 60 sn;aküde geçen süre
2;a;4;Çıkış kaynağı: AKÜ;çıkış kaynağı
3;a;0;Aküde çalışıyor: EVET;aküde çalışıyor
3;a;0;Giriş hatalı: EVET;giriş hatalı
3;a;0;Şebeke yok: EVET;şebeke yok
3;a;2;Aküde çalışıyor: EVET;aküde çalışıyor
3;a;2;Giriş hatalı: EVET;giriş hatalı
3;a;2;Şebeke yok: EVET;şebeke yok
12;a;3;Aküde çalışıyor;aküde çalışıyor
12;a;3;Giriş hatalı;giriş hatalı
12;a;4;Aküde çalışıyor;aküde çalışıyor
12;a;4;Giriş hatalı;giriş hatalı
14;a;0;Bypass AC alarmı (×2);bypass ac alarmı
14;a;0;Son giriş arızası: Şebeke kesik;son giriş arızası
14;a;0;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
14;a;2;Bypass AC alarmı (×2);bypass ac alarmı
14;a;2;Son giriş arızası: Şebeke kesik;son giriş arızası
14;a;2;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
17;a;6;Giriş hatalı: EVET;giriş hatalı
22;a;6;Aküde geçen süre: 4 sn;aküde geçen süre
22;a;6;Aküde çalışıyor: EVET;aküde çalışıyor
22;a;6;Çıkış kaynağı: AKÜ;çıkış kaynağı
22;a;6;Şebeke yok: EVET;şebeke yok
22;a;7;Aküde geçen süre: 2 sn;aküde geçen süre
22;a;7;Aküde çalışıyor: EVET;aküde çalışıyor
22;a;7;Giriş hatalı: EVET;giriş hatalı
22;a;7;Şebeke yok: EVET;şebeke yok
31;a;5;1 alarm bildiriliyor;alarm bildiriliyor
31;a;5;Aküde çalışıyor;aküde çalışıyor
31;a;5;Giriş hatalı;giriş hatalı
31;a;5;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
31;a;5;Şebeke yok;şebeke yok
31;a;7;3 alarm bildiriliyor;alarm bildiriliyor
31;a;7;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
31;a;7;Çıkış kaynağı: AKÜ;çıkış kaynağı
31;o;7;Aküde geçen süre: 2 sn;aküde geçen süre
32;a;5;Aküde geçen süre: 2 sn;aküde geçen süre
32;a;6;3 alarm bildiriliyor;alarm bildiriliyor
32;a;6;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
32;o;6;Aküde geçen süre: 4 sn;aküde geçen süre
37;a;5;Çıkış kaynağı: AKÜ;çıkış kaynağı
37;o;5;Aküde geçen süre: 2 sn;aküde geçen süre
42;o;5;1 alarm bildiriliyor;alarm bildiriliyor
122;o;3;Aküde geçen süre: 60 sn;aküde geçen süre
122;o;4;Aküde geçen süre: 60 sn;aküde geçen süre
238;o;1;Son giriş arızası: Şebeke kesik;son giriş arızası
252;o;7;Aküde çalışıyor;aküde çalışıyor
253;o;1;Aküde çalışıyor;aküde çalışıyor
253;o;1;Bypass AC alarmı (×2);bypass ac alarmı
253;o;1;Giriş hatalı;giriş hatalı
253;o;1;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
253;o;1;Şebeke yok;şebeke yok
253;o;2;Aküde çalışıyor;aküde çalışıyor
253;o;2;Bypass AC alarmı (×2);bypass ac alarmı
253;o;2;Giriş hatalı;giriş hatalı
253;o;2;Son giriş arızası: Şebeke kesik;son giriş arızası
253;o;2;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
253;o;2;Şebeke yok;şebeke yok
253;o;3;Giriş hatalı;giriş hatalı
253;o;4;Giriş hatalı;giriş hatalı
253;o;6;Çıkış kaynağı: AKÜ;çıkış kaynağı
253;o;6;Aküde çalışıyor;aküde çalışıyor
254;o;0;Aküde çalışıyor;aküde çalışıyor
254;o;0;Bypass AC alarmı (×2);bypass ac alarmı
254;o;0;Giriş hatalı;giriş hatalı
254;o;0;Son giriş arızası: Şebeke kesik;son giriş arızası
254;o;0;Şebeke (normal AC) alarmı (×2);şebeke (normal ac) alarmı
254;o;0;Şebeke yok;şebeke yok
257;o;7;Çıkış kaynağı: AKÜ;çıkış kaynağı
263;o;3;Çıkış kaynağı: AKÜ;çıkış kaynağı
268;o;3;Aküde çalışıyor;aküde çalışıyor
268;o;5;Aküde çalışıyor;aküde çalışıyor
268;o;5;Giriş hatalı;giriş hatalı
268;o;5;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
268;o;5;Şebeke yok;şebeke yok
268;o;5;Çıkış kaynağı: AKÜ;çıkış kaynağı
268;o;6;3 alarm bildiriliyor;alarm bildiriliyor
268;o;6;Giriş hatalı;giriş hatalı
268;o;6;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
268;o;7;3 alarm bildiriliyor;alarm bildiriliyor
277;o;4;Çıkış kaynağı: AKÜ;çıkış kaynağı
283;o;4;Aküde çalışıyor;aküde çalışıyor
283;o;6;Şebeke yok;şebeke yok
283;o;7;Giriş hatalı;giriş hatalı
283;o;7;Son giriş arızası: Giriş gerilimi tolerans dışı;son giriş arızası
283;o;7;Şebeke yok;şebeke yok
"""


def events():
    out = []
    for l in EVENTS.strip().splitlines():
        t, lvl, slot, text, key = l.split(";", 4)
        out.append((int(t), "alarm" if lvl == "a" else "ok", int(slot), text, key))
    return out


def replay(notifier_cls, names=None, start=None, tail=360):
    """Senaryoyu sahte saatle yeni bir Notifier'a oynatir. Gonderilecek e-postalari
    [(zaman, konu, duz_metin, html)] olarak dondurur (hicbir sey gondermez)."""
    names = list(names or NAMES)[:8]
    names += NAMES[len(names):]
    t0 = start if start is not None else time.mktime(time.strptime(START, "%Y-%m-%d %H:%M:%S"))
    now = [t0 - 10]
    sent = []
    n = notifier_cls(clock=lambda: now[0], sender=lambda cfg, s, txt, html_body=None: sent.append((now[0], s, txt, html_body)))
    n.manual = True
    active = [dict() for _ in names]
    since = {}

    def state():
        out = []
        for i, nm in enumerate(names):
            on_b = any(k in active[i] for k in BATT_KEYS)
            c, r, l = BASE[i]
            if on_b:
                since.setdefault(i, now[0])
                m = (now[0] - since[i]) / 60.0
                c, r = c - int(m / 2), round(r * (1 - m / 60))
            else:
                since.pop(i, None)
            out.append({"name": nm, "type": "ups", "host": "", "ok": True, "error": None,
                        "mode": "battery" if on_b else "normal", "charge": c, "runtime": r, "load": l,
                        "alarms": list(active[i].values())})
        return out
    n.state_fn = state
    evs = events()
    i, end = 0, t0 + evs[-1][0] + tail
    while now[0] <= end:
        while i < len(evs) and t0 + evs[i][0] <= now[0]:
            _, lvl, slot, text, key = evs[i]
            i += 1
            if lvl == "alarm":
                active[slot][key] = text
            else:
                active[slot].pop(key, None)
            n.add({"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now[0])), "level": lvl,
                   "device": names[slot], "host": "", "text": text if lvl == "alarm" else "Bitti: " + text, "key": key})
        n.step()
        now[0] += 1
    return sent
