# -*- coding: utf-8 -*-
"""
fleet.py - Cihaz listesi (cihazlar.json) ve hepsini birden izleme.

Her cihaz icin ayri bir arka plan is parcacigi calisir; biri cevap vermezse
digerleri beklemez. Tum okumalar salt-okunurdur (SNMP GET, BACnet ReadProperty).

Cihaz kaydi:
  {"id": "a1b2c3", "name": "UPS-1", "type": "ups|crah|chiller|diger",
   "protocol": "snmp|bacnet", "host": "10.50.15.5",
   "community": "public", "version": "1", "port": 161,        # SNMP
   "bacnet_instance": 1001, "port": 47808,                     # BACnet
   "location": "Salon A", "enabled": true}
"""

import collections
import csv
import re
import ipaddress
import json
import os
import socket
import threading
import time
import uuid
from datetime import datetime

import bacnet
import bildirim
import modbus
import vertiv_profile
from concurrent.futures import ThreadPoolExecutor
import galaxy7000 as g

HERE = os.path.dirname(os.path.abspath(__file__))
DEVICES_FILE = os.environ.get("CIHAZ_DOSYASI") or os.path.join(HERE, "cihazlar.json")
DISCOVERY_FILE = os.environ.get("KESIF_DOSYASI") or os.path.join(HERE, "kesif.json")
_disc_lock = threading.Lock()


def _disc_key(d):
    return "%s:%s:%s" % (d["host"], d.get("port", 161), d.get("community", ""))


def load_discovery(d):
    try:
        with open(DISCOVERY_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get(_disc_key(d))
    except (OSError, ValueError):
        return None


def save_discovery(d, entry):
    with _disc_lock:
        try:
            with open(DISCOVERY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if entry is None:
            data.pop(_disc_key(d), None)
        else:
            data[_disc_key(d)] = entry
        tmp = DISCOVERY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DISCOVERY_FILE)
TYPES = ("ups", "crah", "chiller", "diger")
COMM_KEY = "__iletisim__"
RESTORE_MAX_SEC = 6 * 3600      # program kapat-ac: bu kadar eski olmayan durum geri yuklenir
COMM_FAILS = int(os.environ.get("ILETISIM_HATA_SAYISI", "3"))   # bu kadar art arda cevapsiz okuma = "İletişim yok"
# Kayitlar: cihaz listesinin yanindaki kayitlar/ klasorune yazilir (testlerde gecici klasor)
LOG_DIR = os.environ.get("KAYIT_KLASORU") or os.path.join(os.path.dirname(os.path.abspath(DEVICES_FILE)), "kayitlar")
EVENTS_FILE = os.path.join(LOG_DIR, "alarm_gecmisi.csv")
EVENT_FIELDS = ["zaman", "seviye", "cihaz", "tur", "ip", "olay"]
HIST_POINTS = 360           # cihaz basina grafik noktasi (10 sn aralikla ~1 saat)
SPARK_POINTS = 120
MEASURE_EVERY = 60          # olcum CSV'sine en fazla bu kadar saniyede bir satir
_file_lock = threading.Lock()


ARCHIVE_DIR = os.path.join(LOG_DIR, "arsiv")
STATE_FILE = os.path.join(LOG_DIR, "durum.json")      # son alarm durumu (kapat-ac icin)
IGNORE_FILE = os.environ.get("YOKSAY_DOSYASI") or os.path.join(os.path.dirname(os.path.abspath(DEVICES_FILE)), "yoksayilan_alarmlar.txt")
IGNORE_HEADER = ("# Burada yazan alarmlar izleme ekraninda, alarm sayisinda ve alarm gecmisinde gosterilmez.\n"
                 "# Her satira bir alarm adi ya da adin bir parcasini yazin (buyuk/kucuk harf fark etmez).\n"
                 "# Arayuzden de duzenlenebilir: Alarmlar ve kayitlar > Yok sayilan alarmlar.\n")
_ignore_cache = {"mtime": None, "words": []}


def _fold(t):
    return str(t).replace("İ", "i").replace("I", "ı").casefold()


def ignored_alarm_words():
    """yoksayilan_alarmlar.txt: her satir bir alarm adi (ya da adin bir parcasi). # ile baslayan satir aciklamadir."""
    try:
        m = os.path.getmtime(IGNORE_FILE)
    except OSError:
        return []
    if _ignore_cache["mtime"] != m:
        try:
            with open(IGNORE_FILE, "r", encoding="utf-8-sig") as f:
                words = [_fold(l.strip()) for l in f if l.strip() and not l.strip().startswith("#")]
        except OSError:
            return []
        _ignore_cache.update(mtime=m, words=words)
    return _ignore_cache["words"]


def is_ignored(text, words=None):
    words = ignored_alarm_words() if words is None else words
    t = _fold(text)
    return any(w in t for w in words)


# ---------------------------------------------------------------------------
#  Esik alarmlari (UPS olcumlerinden: yuk, aku doluluk, kalan sure, sicaklik, gerilim)
# ---------------------------------------------------------------------------
THRESH_FILE = os.environ.get("ESIK_DOSYASI") or os.path.join(os.path.dirname(os.path.abspath(DEVICES_FILE)), "esikler.json")
# 0 = o esik kapali. Gerilim sapmasi anma degerine gore %: kart faz-faz (~400 V) ya da faz-notr (~230 V)
# veriyor olabilir; anma degeri okunan degerden kendiliginden secilir.
THRESH_DEFAULTS = {"enabled": True, "delay": 30,
                   "load_high": 80, "charge_low": 50, "runtime_low": 10, "batt_temp_high": 35,
                   "out_v_dev": 10, "in_v_dev": 0}
# (ayar, olcum, yon, etiket, birim, geri donus payi)
THRESH_RULES = [
    ("load_high", "load_max", ">", "Yük yüksek", "%", 3),
    ("charge_low", "charge", "<", "Akü doluluğu düşük", "%", 3),
    ("runtime_low", "runtime", "<", "Kalan akü süresi kısa", "dk", 1),
    ("batt_temp_high", "batt_temp", ">", "Akü sıcaklığı yüksek", "°C", 1),
    ("out_v_dev", "out_v_dev", ">", "Çıkış gerilimi sapması", "%", 2),
    ("in_v_dev", "in_v_dev", ">", "Giriş gerilimi sapması", "%", 2),
]
_thresh_cache = {"mtime": -1, "cfg": dict(THRESH_DEFAULTS)}


def load_thresholds():
    try:
        m = os.path.getmtime(THRESH_FILE)
    except OSError:
        return dict(THRESH_DEFAULTS)
    if _thresh_cache["mtime"] != m:
        cfg = dict(THRESH_DEFAULTS)
        try:
            with open(THRESH_FILE, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            for k in THRESH_DEFAULTS:
                if k in raw:
                    cfg[k] = bool(raw[k]) if k == "enabled" else float(raw[k] or 0)
        except (OSError, ValueError, TypeError):
            pass
        _thresh_cache.update(mtime=m, cfg=cfg)
    return dict(_thresh_cache["cfg"])


def save_thresholds(raw):
    cfg = dict(THRESH_DEFAULTS)
    for k in THRESH_DEFAULTS:
        if k in raw:
            if k == "enabled":
                cfg[k] = bool(raw[k])
            else:
                try:
                    v = float(raw[k] or 0)
                except (TypeError, ValueError):
                    raise ValueError("Geçersiz değer: %s" % k)
                if v < 0 or v > 1000:
                    raise ValueError("Değer aralık dışında: %s" % k)
                cfg[k] = int(v) if v == int(v) else v
    tmp = THRESH_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, THRESH_FILE)
    return load_thresholds()


def _fmtv(v):
    return ("%d" % round(v)) if abs(v - round(v)) < 0.05 else ("%.1f" % v).replace(".", ",")


def threshold_alarms(ups, mem, now=None, cfg=None):
    """UPS ozetinden esik alarmlari. mem: cihaz basina durum sozlugu (kosulun ne zamandir surdugu).
    Kosul 'delay' saniye kesintisiz surerse alarm olur; deger sinirin 'pay' kadar iyi tarafina donunce biter
    (sinir uzerinde gidip gelen deger surekli alarm/bitti uretmesin)."""
    now = time.time() if now is None else now
    cfg = load_thresholds() if cfg is None else cfg
    out = []
    if not ups or not cfg.get("enabled"):
        mem.clear()
        return out
    vals = dict(ups)
    volts = {}
    for side in ("in_v", "out_v"):
        xs = [x for x in (ups.get(side) or []) if isinstance(x, (int, float)) and x > 50]   # 0 = kesinti/okunamadi
        vals[side + "_dev"] = None
        if xs and not (side == "in_v" and ups.get("mode") == "battery"):
            nom = 400.0 if sum(xs) / len(xs) > 300 else 230.0
            far = max(xs, key=lambda x: abs(x - nom))
            vals[side + "_dev"] = round(abs(far - nom) / nom * 100, 1)
            volts[side] = far
    if vals.get("load_max") is None:
        vals["load_max"] = ups.get("load")
    for key, field, op, label, unit, margin in THRESH_RULES:
        lim = float(cfg.get(key) or 0)
        v = vals.get(field)
        m = mem.setdefault(key, {"since": None, "on": False})
        if lim <= 0 or v is None:
            m.update(since=None, on=False)
            continue
        bad = v > lim if op == ">" else v < lim
        if m["on"]:
            clear = v <= lim - margin if op == ">" else v >= lim + margin
            if clear:
                m.update(since=None, on=False)
        elif bad:
            if m["since"] is None:
                m["since"] = now
            if now - m["since"] >= float(cfg.get("delay") or 0):
                m["on"] = True
        else:
            m["since"] = None
        if m["on"] and key.endswith("_v_dev"):
            side = key[:-4]
            out.append({"name": "%s: %%%s (%s V, sınır %%%s)" % (label, _fmtv(v), _fmtv(volts.get(side, 0)), _fmtv(lim)),
                        "since": "", "key": alarm_key(label), "kind": "esik"})
        elif m["on"]:
            u = "%" if unit == "%" else ""
            sfx = "" if unit == "%" else " " + unit
            out.append({"name": "%s: %s%s%s (sınır %s%s%s)" % (label, u, _fmtv(v), sfx, u, _fmtv(lim), sfx),
                        "since": "", "key": alarm_key(label), "kind": "esik"})
    return out


_VALUE_LABELS = ("son giriş arızası", "aküde geçen süre", "kalan süre", "çıkış kaynağı", "giriş kaynağı",
                 "yük yüksek", "akü doluluğu düşük", "kalan akü süresi kısa", "akü sıcaklığı yüksek",
                 "çıkış gerilimi sapması", "giriş gerilimi sapması")
_TRUE_WORDS = ("evet", "var", "aktif", "yes", "on", "true", "açık")


def alarm_key(name):
    """Bir alarmin sabit kimligi. Degeri her yoklamada degisen satirlar ("Aküde geçen süre: 87 sn",
    "3 alarm bildiriliyor", "(×2)") ayni alarm sayilir; "Aküde çalışıyor: EVET" ile "Aküde çalışıyor"
    ayni alarmdir. Boylece deger degisince yeni alarm + "Bitti" olayi uretilmez."""
    t = _fold(name).strip()
    t = re.sub(r"\s*\(×\d+\)", "", t)
    t = re.sub(r"\s*\((izleme başladığında aktifti|sıfırlamada hâlâ aktifti)\)$", "", t)
    if re.match(r"^\d+ alarm bildiriliyor", t):
        return "alarm bildiriliyor"
    for lab in _VALUE_LABELS:                 # "etiket: deger" bicimindeki durum satirlari
        if t.startswith(lab + ":"):
            return lab
    t = re.sub(r":\s*(%s)$" % "|".join(_TRUE_WORDS), "", t)
    return t.strip()


def flag_alarm(label, text):
    """SNMP satirindan alarm: kimlik etiket (deger degisse de ayni alarm), ad 'etiket: deger'."""
    txt = str(text).strip()
    name = label if (not txt or _fold(txt) in _TRUE_WORDS) else "%s: %s" % (label, txt)
    return {"name": name, "since": "", "key": alarm_key(label)}


def merge_alarms(named, flags):
    """Karttan okunan alarm adlari + SNMP bayraklari; ayni alarm iki kaynaktan gelirse bir kez yazilir."""
    out, seen = [], set()
    for a in named:
        k = a.get("key") or alarm_key(a["name"])
        if k not in seen:
            seen.add(k)
            out.append(dict(a, key=k))
    for f in flags:
        k = f["key"]
        if k in seen or any(x.startswith(k + ":") for x in seen) or "alarm sayısı" in k:
            continue
        seen.add(k)
        out.append(f)
    return out


def drop_ignored(alarms):
    """Yok sayilan alarmlari listeden cikarir (adinda bu ifadelerden biri gecenler)."""
    words = ignored_alarm_words()
    if not words:
        return alarms
    return [a for a in alarms if not is_ignored(a.get("name", ""), words)]


def save_ignored(lines):
    lines = [str(l).strip() for l in lines if str(l).strip() and not str(l).strip().startswith("#")][:200]
    with open(IGNORE_FILE, "w", encoding="utf-8") as f:
        f.write(IGNORE_HEADER + "".join(l[:200] + "\n" for l in lines))
    return lines


def read_ignored():
    try:
        with open(IGNORE_FILE, "r", encoding="utf-8-sig") as f:
            return [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]
    except OSError:
        return []


def list_archives():
    try:
        names = sorted((n for n in os.listdir(ARCHIVE_DIR) if re.match(r"^alarm_gecmisi_[0-9_]+\.csv$", n)), reverse=True)
    except OSError:
        return []
    out = []
    for n in names:
        p = os.path.join(ARCHIVE_DIR, n)
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                cnt = max(0, sum(1 for _ in f) - 1)
        except OSError:
            cnt = 0
        m = re.match(r"^alarm_gecmisi_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", n)
        when = "%s.%s.%s %s:%s" % (m.group(3), m.group(2), m.group(1), m.group(4), m.group(5)) if m else n
        out.append({"name": n, "rows": cnt, "time": when})
    return out


def archive_path(name):
    if not re.match(r"^alarm_gecmisi_[0-9_]+\.csv$", str(name or "")):
        return None
    p = os.path.join(ARCHIVE_DIR, name)
    return p if os.path.exists(p) else None


def read_event_file(path, limit=5000):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f, delimiter=";"))[-limit:]
    except (OSError, csv.Error):
        return []
    return [{"time": r.get("zaman", ""), "level": r.get("seviye", ""), "device": r.get("cihaz", ""),
             "type": r.get("tur", ""), "host": r.get("ip", ""), "text": r.get("olay", "")} for r in reversed(rows)]


def load_measure_history(names, minutes=60):
    """Olcum dosyalarindan (dakikada bir) son 'minutes' dakikanin grafik noktalarini geri yukler."""
    out = {n: [] for n in names}
    if not names:
        return out
    since = time.time() - minutes * 60
    days = sorted({datetime.fromtimestamp(since).strftime("%Y%m%d"), datetime.now().strftime("%Y%m%d")})
    num = lambda v: float(v.replace(",", ".")) if v not in ("", None) else None
    for day in days:
        p = os.path.join(LOG_DIR, "olcumler_%s.csv" % day)
        try:
            with open(p, "r", encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f, delimiter=";"):
                    if r.get("cihaz") not in out:
                        continue
                    try:
                        t = time.mktime(time.strptime(r["zaman"], "%Y-%m-%d %H:%M:%S"))
                        if t < since:
                            continue
                        out[r["cihaz"]].append([int(t * 1000)] + [num(r.get(k)) for k in (
                            "yuk_ort", "yuk_L1", "yuk_L2", "yuk_L3", "aku_yuzde", "kalan_dk", "giris_V", "cikis_V")])
                    except (ValueError, KeyError):
                        continue
        except OSError:
            continue
    return out


def _append_csv(path, fields, row):
    """Kayit yazilamazsa izleme durmasin."""
    try:
        with _file_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            new = not os.path.exists(path)
            with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
                w = csv.writer(f, delimiter=";")
                if new:
                    w.writerow(fields)
                w.writerow([row.get(k, "") for k in fields])
    except OSError:
        pass


def _num(by, key):
    for k in (key, "std_" + key):
        r = by.get(k)
        if r is not None:
            v = r.get("value")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return round(float(v), 2)
    return None


def _raw(by, key):
    for k in (key, "std_" + key):
        if k in by:
            return by[k].get("value")
    return None


def _is(by, key, vals):
    v = _raw(by, key)
    return v is not None and str(v) in [str(x) for x in vals]


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def _phases(by, base):
    xs = [_num(by, "%s_%d" % (base, p)) for p in (1, 2, 3)]
    xs = [x for x in xs if x is not None]
    if not xs and _num(by, base) is not None:
        xs = [_num(by, base)]
    return xs


def ups_summary(rows):
    """SNMP satirlarindan arayuz icin sayisal UPS ozeti (profilden bagimsiz anahtarlar)."""
    by = {r["key"]: r for r in rows}
    loads = _phases(by, "out_load")
    if _is(by, "on_battery", [1]) or _is(by, "out_source", [5]) or _is(by, "out_status", [3]):
        mode = "battery"
    elif _is(by, "on_bypass", [1]) or _is(by, "out_source", [4]) or _is(by, "out_status", [6, 9, 10]):
        mode = "bypass"
    elif _is(by, "out_source", [2]) or _is(by, "out_status", [7]) or _is(by, "inverter_off", [1]):
        mode = "off"
    elif not by:
        mode = None
    else:
        mode = "normal"
    model = ""
    for k in ("ups_model", "ups_family", "ups_name"):
        r = by.get(k)
        if r and str(r.get("text", "")).strip() not in ("", "-"):
            model = str(r["text"]).strip()
            break
    runtime = _num(by, "batt_runtime")
    if runtime is None:
        runtime = _num(by, "batt_minutes")
    power = [x for x in (_num(by, "out_power_%d" % p) for p in (1, 2, 3)) if x is not None]
    temp = _num(by, "batt_temp")
    if temp is not None and temp <= 0:      # bazi kartlarda sensor yok ve 0 doner: "yok" say (veri merkezinde aku 0 °C olamaz)
        temp = None
    return {
        "mode": mode, "model": model,
        "load": _avg(loads), "load_max": max(loads) if loads else None, "phases": loads,
        "charge": _num(by, "batt_charge"), "runtime": runtime,
        "batt_temp": temp, "batt_volt": _num(by, "batt_voltage"),
        "in_v": _phases(by, "in_volt"), "out_v": _phases(by, "out_volt"),
        "in_freq": _num(by, "in_freq_1") if _num(by, "in_freq_1") is not None else _num(by, "in_freq"),
        "out_freq": _num(by, "out_freq_1") if _num(by, "out_freq_1") is not None else _num(by, "out_freq"),
        "out_power": round(sum(power)) if power else None,
        "input_fail": bool(_is(by, "utility_off", [1])),
    }
RECHECK_EVERY = 30          # bu kadar okumada bir, "yok" denen OID'ler yeniden sorulur
TYPE_NAMES = {"ups": "UPS", "crah": "CRAH / CRAC", "chiller": "Chiller", "diger": "Diğer"}


# ---------------------------------------------------------------------------
#  Liste dosyasi
# ---------------------------------------------------------------------------

def _clean(d):
    out = {
        "id": str(d.get("id") or uuid.uuid4().hex[:8]),
        "name": str(d.get("name") or d.get("host") or "?")[:60],
        "type": d.get("type") if d.get("type") in TYPES else "diger",
        "protocol": d.get("protocol") if d.get("protocol") in ("bacnet", "modbus") else "snmp",
        "host": str(d.get("host", "")).strip(),
        "location": str(d.get("location", ""))[:60],
        "enabled": d.get("enabled", True) is not False,
    }
    try:
        ipaddress.ip_address(out["host"])
    except ValueError:
        raise ValueError("Geçersiz IP: %r (%s)" % (out["host"], out["name"]))
    if out["protocol"] == "snmp":
        out["community"] = str(d.get("community") or "public")
        out["version"] = "2c" if str(d.get("version")) in ("2", "2c") else "1"
        out["port"] = int(d.get("port") or 161)
    elif out["protocol"] == "modbus":
        out["unit"] = int(d.get("unit", 1))
        out["port"] = int(d.get("port") or 502)
        out["modbus_profile"] = d.get("modbus_profile") or ("vertiv" if out["type"] == "crah" else "raw")
        if d.get("modbus_offset") not in (None, ""):
            out["modbus_offset"] = int(d["modbus_offset"])
        if not 0 <= out["unit"] <= 255: raise ValueError("Geçersiz Modbus Unit ID")
    else:
        inst = d.get("bacnet_instance")
        out["bacnet_instance"] = int(inst) if inst not in (None, "") else None
        out["port"] = int(d.get("port") or bacnet.BACNET_PORT)
    return out


def load_devices(path=None):
    path = path or DEVICES_FILE
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return [_clean(d) for d in (data.get("devices", []) if isinstance(data, dict) else data)]


def save_devices(devs, path=None):
    path = path or DEVICES_FILE
    clean = [_clean(d) for d in devs]
    seen = set()
    for d in clean:
        k = (d["host"], d["protocol"], d.get("bacnet_instance", d.get("unit")), d["port"])
        if k in seen:
            raise ValueError("Aynı cihaz iki kez var: %s" % d["host"])
        seen.add(k)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"devices": clean}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return clean


# ---------------------------------------------------------------------------
#  Tur tahmini
# ---------------------------------------------------------------------------

def guess_snmp_type(sys_oid, descr):
    s = (descr or "").lower()
    if any(w in s for w in ("icom", "pcw", "crah", "crac", "pdx", "thermal", "cooling", "liebert ds", "liebert cw")):
        return "crah"
    if "chill" in s:
        return "chiller"
    if sys_oid.startswith("1.3.6.1.4.1.705") or sys_oid.startswith("1.3.6.1.4.1.318") or "ups" in s:
        return "ups"
    if sys_oid.startswith("1.3.6.1.4.1.476") or sys_oid.startswith("1.3.6.1.4.1.13400"):
        return "ups"
    return "diger"


# ---------------------------------------------------------------------------
#  Tarama
# ---------------------------------------------------------------------------

def scan(subnet=None, ips=None, communities=("public",), snmp=True, bac=True,
         snmp_port=161, bacnet_port=bacnet.BACNET_PORT, log=None, mb=False, modbus_port=502, unit=1):
    log = log or (lambda m: None)
    hosts = list(ips or [])
    if subnet:
        net = ipaddress.ip_network(subnet, strict=False)
        if net.num_addresses > 4096:
            raise ValueError("Alt ağ çok büyük (en fazla /20).")
        hosts += [str(h) for h in net.hosts()]
    if not hosts:
        raise ValueError("Alt ağ veya IP girin.")
    known = {(d["host"], d["protocol"]) for d in load_devices()}
    res = {"snmp": [], "bacnet": [], "modbus": [], "tried": len(hosts)}
    if snmp:
        log("SNMP: %d adres soruluyor..." % len(hosts))
        found = {}
        for comm in communities:
            for ver in ("1", "2c"):
                for ip, descr in g.snmp_sweep(hosts, comm, ver, port=snmp_port).items():
                    found.setdefault(ip, {"host": ip, "community": comm, "version": ver, "descr": str(descr)})
        for f in found.values():
            try:
                c = g.SnmpClient(f["host"], f["community"], f["version"], snmp_port, 1.5, 1)
                r = c.get([g.SYS_OBJECT_ID, "1.3.6.1.2.1.1.5.0"])
                c.close()
            except Exception:
                r = {}
            so = str(r.get(g.SYS_OBJECT_ID, ""))
            f.update({"protocol": "snmp", "port": snmp_port, "vendor": g.vendor_of(so), "sys_oid": so,
                      "sys_name": str(r.get("1.3.6.1.2.1.1.5.0", "")),
                      "type": guess_snmp_type(so, f["descr"]), "known": (f["host"], "snmp") in known})
        res["snmp"] = sorted(found.values(), key=lambda x: socket.inet_aton(x["host"]))
        log("SNMP: %d cihaz" % len(res["snmp"]))
    if bac:
        log("BACnet: Who-Is gönderiliyor...")
        targets = [(h, bacnet_port) for h in hosts]
        if subnet:
            targets.append((str(ipaddress.ip_network(subnet, strict=False).broadcast_address), bacnet_port))
        c = bacnet.BacnetClient(bind_port=bacnet.BACNET_PORT)
        try:
            iams = c.who_is(targets, wait=3.0)
        finally:
            c.close()
        hostset = set(hosts)
        out = []
        for d in iams:
            if subnet and d["ip"] not in hostset:
                continue
            item = {"host": d["ip"], "protocol": "bacnet", "port": d["port"], "bacnet_instance": d["instance"],
                    "vendor_id": d["vendor_id"], "routed": bool(d["snet"]), "name": "", "vendor": "", "model": ""}
            dev = bacnet.BacnetDevice(d["ip"], d["instance"], d["port"], timeout=1.0)
            try:
                info = dev.device_info()
                item.update(name=str(info["name"]), vendor=str(info["vendor"]), model=str(info["model"]))
            except bacnet.BacnetError:
                pass
            finally:
                dev.close()
            item["type"] = bacnet.guess_type(item["name"], item["vendor"], item["model"])
            item["known"] = (d["ip"], "bacnet") in known
            out.append(item)
        res["bacnet"] = out
        log("BACnet: %d cihaz" % len(out))
    if mb:
        log("Modbus TCP: salt okunur FC03 sorgusu...")
        def check(host):
            c = modbus.ModbusTCP(host, modbus_port, unit, timeout=1.5)
            try:
                c.read(0, 1)
                return {"host": host, "protocol": "modbus", "port": modbus_port,
                        "unit": unit, "type": "diger", "name": "", "known": (host, "modbus") in known}
            except (OSError, modbus.ModbusError, ValueError):
                return None
            finally:
                c.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            res["modbus"] = [x for x in pool.map(check, dict.fromkeys(hosts)) if x]
        log("Modbus: %d cihaz" % len(res["modbus"]))
    return res


# ---------------------------------------------------------------------------
#  Izleme
# ---------------------------------------------------------------------------

class Worker:
    def __init__(self, dev, interval):
        self.dev = dev
        self.interval = interval
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.state = {"ok": None, "error": None, "time": None, "kpis": [], "alarms": [],
                      "detail": [], "profile": "", "info": {}, "polls": 0, "since_fail": None, "discovery": None,
                      "note": ""}
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.hist = collections.deque(maxlen=HIST_POINTS)
        self.on_event = None            # Fleet baglar: on_event(worker, seviye, metin)
        self.on_state = None            # Fleet baglar: alarm/iletisim durumu degisince diske yazar
        self._last_ok = None
        self._last_alarms = None
        self._last_measure = 0
        self.thresh_mem = {}            # esik alarmlari: kosulun ne zamandir surdugu

    def emit(self, level, text, key=None):
        if self.on_event:
            try:
                self.on_event(self, level, text, key)
            except Exception:
                pass

    def track(self):
        """Iletisim ve alarm degisikliklerini olay olarak bildirir."""
        with self.lock:
            ok = self.state["ok"]
            err = self.state["error"]
            cur = {(a.get("key") or alarm_key(a["name"])): a["name"] for a in self.state["alarms"]} if ok else None
        if ok is False and self._last_ok is not False:
            self.emit("alarm", "İletişim yok: %s" % (err or ""), COMM_KEY)
        elif ok and self._last_ok is False:
            self.emit("ok", "İletişim geri geldi", COMM_KEY)
        if ok is not None:
            if self._last_ok != ok and self.on_state:
                self._last_ok = ok
                self.on_state()
            self._last_ok = ok
        if cur is None:
            return
        prev = self._last_alarms
        if isinstance(prev, list):              # eski bicim (ad listesi)
            prev = {alarm_key(n): n for n in prev}
        if prev is None:
            for k, n in cur.items():
                self.emit("alarm", "%s (%s)" % (n, getattr(self, "start_note", "izleme başladığında aktifti")), k)
        else:
            for k, n in cur.items():
                if k not in prev:
                    self.emit("alarm", n, k)
            for k, n in prev.items():
                if k not in cur:
                    self.emit("ok", "Bitti: %s" % n, k)
        changed = prev != cur
        self._last_alarms = dict(cur)
        if changed and self.on_state:
            self.on_state()

    def record_ups(self, ups):
        now = time.time()
        self.hist.append([int(now * 1000), ups["load"], ups["phases"][0] if ups["phases"] else None,
                          ups["phases"][1] if len(ups["phases"]) > 1 else None,
                          ups["phases"][2] if len(ups["phases"]) > 2 else None,
                          ups["charge"], ups["runtime"], _avg(ups["in_v"]), _avg(ups["out_v"])])
        if now - self._last_measure >= MEASURE_EVERY:
            self._last_measure = now
            ph = ups["phases"] + [None] * 3
            row = {"zaman": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "cihaz": self.dev["name"],
                   "ip": self.dev["host"], "durum": ups["mode"] or "", "yuk_ort": ups["load"],
                   "yuk_L1": ph[0], "yuk_L2": ph[1], "yuk_L3": ph[2], "aku_yuzde": ups["charge"],
                   "kalan_dk": ups["runtime"], "giris_V": _avg(ups["in_v"]), "cikis_V": _avg(ups["out_v"]),
                   "aku_C": ups["batt_temp"]}
            fields = list(row.keys())
            _append_csv(os.path.join(LOG_DIR, "olcumler_%s.csv" % datetime.now().strftime("%Y%m%d")), fields,
                        {k: ("" if v is None else str(v).replace(".", ",") if isinstance(v, float) else v)
                         for k, v in row.items()})

    def set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def view(self, detail=False):
        with self.lock:
            s = dict(self.state)
            hist = list(self.hist)
        if not detail:
            s.pop("detail", None)
            s["spark"] = [h[1] for h in hist[-SPARK_POINTS:]]
        else:
            s["hist"] = hist
        return s

    def run(self):
        try:
            if self.dev["protocol"] == "snmp":
                self.run_snmp()
            elif self.dev["protocol"] == "modbus":
                self.run_modbus()
            else:
                self.run_bacnet()
        except Exception as e:          # beklenmeyen hata worker'i oldurmesin
            self.set(ok=False, error="iç hata: %s" % e)

    def fail(self, err):
        self._fails = getattr(self, "_fails", 0) + 1
        if self._fails < COMM_FAILS and self.state["ok"] is not False:
            # tek bir zaman asimi (kayip UDP paketi, kartin mesgul anı) hemen "İletişim yok" alarmi olmasin
            with self.lock:
                self.state["note_comm"] = "Son okuma cevapsız (%d/%d): %s" % (self._fails, COMM_FAILS, err)
            return
        with self.lock:
            if self.state["ok"] is not False:
                self.state["since_fail"] = datetime.now().strftime("%H:%M:%S")
            self.state.update(ok=False, error=str(err))
        self.track()

    def good(self, **kw):
        self._fails = 0
        kw.setdefault("note_comm", "")
        if kw.get("alarms"):
            kw["alarms"] = [dict(a, key=a.get("key") or alarm_key(a["name"])) for a in drop_ignored(kw["alarms"])]
        with self.lock:
            self.state.update(ok=True, error=None, since_fail=None,
                              time=datetime.now().strftime("%H:%M:%S"), **kw)
            self.state["polls"] += 1
        self.track()

    # --- SNMP ---------------------------------------------------------------
    def run_snmp(self):
        d = self.dev
        client = g.SnmpClient(d["host"], d["community"], d["version"], d["port"], 2.0, 1)
        prof = None
        try:
            while prof is None and not self.stop.is_set():
                try:
                    path, sys_oid, descr, why = g.detect_profile(client)
                    cache = load_discovery(d)
                    if cache and cache.get("oids"):
                        found = cache["oids"]
                        how = "kayıtlı keşif (%s)" % cache.get("time", "")
                    else:
                        self.set(note="İlk bağlantı: bilinen bütün OID'ler deneniyor...")
                        found = g.discover_metrics(client, path)
                        if len(found) <= 3:          # kart aciliyor olabilir: kaydetme, sonra tekrar dene
                            how = "keşif (az cevap, kaydedilmedi)"
                        else:
                            save_discovery(d, {"time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                               "profile": os.path.basename(path), "oids": found})
                            how = "yeni keşif"
                    prof = g.build_discovered(found, path)
                    if len(found) <= 3:
                        self.pending_rediscover = True
                    self.set(discovery={"count": len(prof["expanded"]), "sources": prof["sources"], "how": how})
                    note = ""
                    if d["type"] in ("crah", "chiller"):
                        note = ("Bu cihaz için hazır SNMP profili yok; UPS profili deneniyor. "
                                "CRAH/chiller'ı BACnet ile eklemeniz önerilir.")
                    self.set(profile=prof.get("name", ""), note=note,
                             info={"descr": str(descr), "vendor": g.vendor_of(sys_oid), "sys_oid": sys_oid})
                except g.SnmpError as e:
                    self.fail(e)
                    self.stop.wait(self.interval)
            unsupported = set()
            n = 0
            alarms = []
            while not self.stop.is_set():
                t0 = time.time()
                if n % RECHECK_EVERY == 0 and n:
                    unsupported.clear()             # kart yeniden baslarken "yok" dediyse tekrar sor
                    if getattr(self, "pending_rediscover", False):
                        try:
                            found = g.discover_metrics(client, path)
                            if len(found) > 3:
                                save_discovery(d, {"time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                                   "profile": os.path.basename(path), "oids": found})
                                prof = g.build_discovered(found, path)
                                self.pending_rediscover = False
                                self.set(profile=prof["name"], discovery={"count": len(prof["expanded"]),
                                         "sources": prof["sources"], "how": "yeni keşif"})
                        except g.SnmpError:
                            pass
                try:
                    rows = g.poll(client, prof, unsupported)
                    if n % 3 == 0:
                        try:
                            alarms = [{"name": a["name"], "since": a.get("since", "")} for a in g.read_alarms(client)]
                        except g.SnmpError:
                            pass
                    by = {r["key"]: r for r in rows}
                    kpis = [{"label": by[k]["label"], "text": by[k]["text"], "alarm": bool(by[k]["alarm"])}
                            for k in prof.get("kpi", []) if k in by]
                    all_al = merge_alarms(alarms, [flag_alarm(r["label"], r["text"]) for r in rows if r["alarm"]])
                    detail = [{"group": r["group"], "label": r["label"], "text": r["text"], "alarm": bool(r["alarm"])}
                              for r in rows]
                    ups = ups_summary(rows) if d["type"] == "ups" else None
                    if ups:
                        self.record_ups(ups)
                        all_al = all_al + threshold_alarms(ups, self.thresh_mem)
                    self.good(kpis=kpis, alarms=all_al, detail=detail, ups=ups)
                    n += 1
                except g.SnmpError as e:
                    self.fail(e)
                    unsupported.clear()             # iletisim gelince hepsini bastan sor
                self.stop.wait(max(0.5, self.interval - (time.time() - t0)))
        finally:
            client.close()

    def run_modbus(self):
        d = self.dev
        c = modbus.ModbusTCP(d["host"], d["port"], d.get("unit", 1))
        if d.get("modbus_profile") == "vertiv":
            vstate = {"offset": d.get("modbus_offset")}
            try:
                while not self.stop.is_set():
                    try:
                        self.good(**vertiv_profile.poll(c, vstate))
                    except (OSError, modbus.ModbusError, ValueError) as e:
                        c.close()
                        self.fail(e)
                    self.stop.wait(max(5, self.interval))
            finally:
                c.close()
            return
        self.set(profile="Modbus TCP (ham veri)", note="Register haritası doğrulanmadı; alarm durumu bilinmiyor.")
        try:
            while not self.stop.is_set():
                try:
                    vals = c.read(0, 2)
                    self.good(kpis=[], alarms=[], detail=[{"group":"FC03", "label":"Register %d" % i, "id":str(i), "text":str(v), "alarm":False} for i,v in enumerate(vals)])
                except (OSError, modbus.ModbusError, ValueError) as e:
                    c.close()
                    self.fail(e)
                self.stop.wait(max(5, self.interval))
        finally:
            c.close()

    # --- BACnet -------------------------------------------------------------
    def run_bacnet(self):
        d = self.dev
        dev = bacnet.BacnetDevice(d["host"], d.get("bacnet_instance", d.get("unit")), d["port"], timeout=1.5)
        try:
            while not dev.points and not self.stop.is_set():
                try:
                    info = dev.device_info()
                    self.set(info={k: str(v) for k, v in info.items()}, note="Noktalar okunuyor...")
                    dev.describe_points(300, log=lambda m: self.set(note=m))
                    self.set(profile="%d nokta" % len(dev.points), note="")
                    if not dev.points:
                        self.set(note="Cihaz cevap veriyor ama nokta listesi boş.")
                        dev.points = []
                        break
                except bacnet.BacnetError as e:
                    self.fail(e)
                    self.stop.wait(self.interval)
            kpi_ids = bacnet.pick_kpis(dev.points)
            while not self.stop.is_set():
                t0 = time.time()
                try:
                    vals = dev.read_values()
                    by = {v["id"]: v for v in vals}
                    kpis = [{"label": k["label"], "text": by[k["id"]]["text"], "alarm": False}
                            for k in kpi_ids if k["id"] in by]
                    alarms = [{"name": v["name"], "since": ""} for v in bacnet.active_alarms(vals)]
                    detail = [{"group": bacnet.OBJ_SHORT[v["type"]], "label": v["name"], "id": v["id"],
                               "text": v["text"] if not v["error"] else "(%s)" % v["error"],
                               "alarm": bool(bacnet.is_alarm_point(v) and v["value"])} for v in vals]
                    self.good(kpis=kpis, alarms=alarms, detail=detail)
                except bacnet.BacnetError as e:
                    self.fail(e)
                self.stop.wait(max(0.5, self.interval - (time.time() - t0)))
        finally:
            dev.close()


class Fleet:
    def __init__(self):
        self.lock = threading.Lock()
        self.workers = {}
        self.interval = 10.0
        self.started = None
        self.events = collections.deque(maxlen=500)
        self.ev_lock = threading.Lock()
        self._events_loaded = False
        self.prev = {}          # yeniden baslatmada ayni alarmlari tekrar "yeni" yazmamak icin

    def load_events(self):
        """Onceki calismalardan kalan alarm gecmisini (son 500 satir) yukler."""
        if self._events_loaded:
            return
        self._events_loaded = True
        rows = read_event_file(EVENTS_FILE, 500)
        with self.ev_lock:
            for e in reversed(rows):
                self.events.appendleft(e)

    def reset_events(self):
        """Alarm gecmisini SILMEDEN sifirlar: dosya kayitlar/arsiv/ altina tasinir, ekrandaki liste bosalir.
        Hala aktif olan alarmlar yeni kayda "sifirlamada aktifti" notuyla tekrar yazilir."""
        self.load_events()
        archived = None
        with _file_lock:
            if os.path.exists(EVENTS_FILE):
                os.makedirs(ARCHIVE_DIR, exist_ok=True)
                archived = "alarm_gecmisi_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M%S")
                os.replace(EVENTS_FILE, os.path.join(ARCHIVE_DIR, archived))
        with self.ev_lock:
            n = len(self.events)
            self.events.clear()
        with self.lock:
            ws = list(self.workers.values())
            self.prev = {}
        for w in ws:
            w.start_note = "sıfırlamada hâlâ aktifti"
            w._last_alarms = None
            if w._last_ok is False:
                w._last_ok = None
            w.track()
        return {"ok": True, "archived": archived, "cleared": n}

    def on_event(self, w, level, text, key=None):
        if is_ignored(text):
            return
        e = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "level": level, "device": w.dev["name"],
             "type": w.dev["type"], "host": w.dev["host"], "id": w.dev["id"], "text": text,
             "key": key or alarm_key(text[7:] if text.startswith("Bitti: ") else text)}
        with self.ev_lock:
            self.events.appendleft(e)
        _append_csv(EVENTS_FILE, EVENT_FIELDS, {"zaman": e["time"], "seviye": level, "cihaz": e["device"],
                                                "tur": e["type"], "ip": e["host"], "olay": text})
        try:
            bildirim.NOTIFIER.add(e)
        except Exception:
            pass

    def running(self):
        return bool(self.workers)

    def start(self, interval=10.0, devices=None):
        self.stop()
        self.load_events()
        self.interval = max(2.0, float(interval))
        devs = [d for d in (devices if devices is not None else load_devices()) if d.get("enabled", True)]
        bildirim.NOTIFIER.state_fn = self.notify_state
        bildirim.NOTIFIER.restore(os.path.join(LOG_DIR, "olay_durumu.json"))
        saved = self.load_state()
        hist = load_measure_history([d["name"] for d in devs if d.get("type") == "ups"])
        with self.lock:
            for d in devs:
                w = Worker(d, self.interval)
                w.on_event = self.on_event
                w.on_state = self.save_state
                w._last_ok, w._last_alarms = self.prev.get(d["id"]) or saved.get(d["id"]) or (None, None)
                for h in hist.get(d["name"], []):
                    w.hist.append(h)
                if hist.get(d["name"]):
                    w._last_measure = time.time()
                self.workers[d["id"]] = w
                w.thread.start()
            self.started = datetime.now().strftime("%H:%M:%S")
        return len(devs)

    def load_state(self):
        """Program kapatilip acilinca: son bilinen alarm/iletisim durumu (kayitlar/durum.json).
        Boylece suren alarmlar yeniden "yeni alarm" sayilmaz, kapaliyken bitenler "Bitti" olarak yazilir."""
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if time.time() - float(st.get("saved", 0)) > RESTORE_MAX_SEC:
                return {}
            return {k: (v.get("ok"), v.get("alarms")) for k, v in st.get("devices", {}).items()}
        except (OSError, ValueError, AttributeError):
            return {}

    def save_state(self):
        with self.lock:
            ws = list(self.workers.values())
        data = {"saved": time.time(), "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "devices": {w.dev["id"]: {"name": w.dev["name"], "ok": w._last_ok, "alarms": w._last_alarms}
                            for w in ws}}
        try:
            with _file_lock:
                os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
                tmp = STATE_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, STATE_FILE)
        except OSError:
            pass

    def stop(self):
        with self.lock:
            ws = list(self.workers.values())
            for w in ws:
                self.prev[w.dev["id"]] = (w._last_ok, w._last_alarms)
        if ws:
            self.save_state()
        with self.lock:
            self.workers = {}
        for w in ws:
            w.stop.set()
        for w in ws:
            w.thread.join(timeout=3)

    def notify_state(self):
        """E-posta bildirimi icin cihazlarin o anki durumu (bildirim.Notifier kullanir)."""
        with self.lock:
            ws = list(self.workers.values())
        out = []
        for w in ws:
            with w.lock:
                st = w.state
                u = st.get("ups") or {}
                out.append({"id": w.dev["id"], "name": w.dev["name"], "type": w.dev["type"], "host": w.dev["host"],
                            "ok": st["ok"], "error": st["error"], "mode": u.get("mode") if st["ok"] else None,
                            "charge": u.get("charge"), "runtime": u.get("runtime"), "load": u.get("load"),
                            "alarms": [a["name"] for a in st["alarms"]] if st["ok"] else []})
        return out

    def snapshot(self):
        with self.lock:
            ws = list(self.workers.values())
        devices = []
        for w in ws:
            s = w.view()
            devices.append(dict(device=w.dev, **s))
        summary = {t: {"total": 0, "ok": 0, "down": 0, "alarm": 0} for t in TYPES}
        for d in devices:
            t = summary[d["device"]["type"]]
            t["total"] += 1
            if d["ok"]:
                t["ok"] += 1
            elif d["ok"] is False:
                t["down"] += 1
            if d["alarms"]:
                t["alarm"] += 1
        return {"running": bool(ws), "started": self.started, "interval": self.interval,
                "devices": devices, "summary": summary, "type_names": TYPE_NAMES,
                "events": self.recent_events(150), "events_file": EVENTS_FILE}

    def recent_events(self, n=150):
        self.load_events()
        words = ignored_alarm_words()
        with self.ev_lock:
            ev = list(self.events)
        if words:
            ev = [e for e in ev if not is_ignored(e.get("text", ""), words)]
        return ev[:n]

    def rediscover(self, dev_id):
        """Kayitli kesfi siler ve o cihazin okuyucusunu yeniden baslatir."""
        with self.lock:
            w = self.workers.get(dev_id)
        if not w:
            return False
        save_discovery(w.dev, None)
        w.stop.set()
        w.thread.join(timeout=5)
        nw = Worker(w.dev, self.interval)
        nw.on_event = self.on_event
        nw._last_ok, nw._last_alarms = w._last_ok, w._last_alarms
        nw.hist = w.hist
        with self.lock:
            self.workers[dev_id] = nw
        nw.thread.start()
        return True

    def detail(self, dev_id):
        with self.lock:
            w = self.workers.get(dev_id)
        if not w:
            return None
        return dict(device=w.dev, **w.view(detail=True))


FLEET = Fleet()


# ---------------------------------------------------------------------------
#  Tek IP yoklama: SNMP kapali olsa bile kartin canli olup olmadigini anlamak icin
# ---------------------------------------------------------------------------

def _tcp_open(ip, port, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe(ip, communities=("public",), snmp_port=161, bacnet_port=bacnet.BACNET_PORT, web_ports=(443, 80)):
    """Bir IP'de ne cevap veriyor? Hicbir sey yazmaz."""
    r = {"ip": ip, "https": False, "http": False, "modbus": False, "snmp": None, "bacnet": None}
    for p in web_ports:
        ok = _tcp_open(ip, p)
        if p in (443, 8443) and ok:
            r["https"] = True
        elif ok:
            r["http"] = True
    r["modbus"] = _tcp_open(ip, 502, 1.0)
    try:
        for comm in communities:
            for ver in ("1", "2c"):
                hit = g.snmp_sweep([ip], comm, ver, port=snmp_port, timeout=1.5)
                if hit:
                    r["snmp"] = {"community": comm, "version": ver, "descr": str(hit[ip])}
                    break
            if r["snmp"]:
                break
    except Exception:
        pass
    try:
        dev = bacnet.BacnetDevice(ip, None, bacnet_port, timeout=1.2)
        try:
            info = dev.device_info()
            r["bacnet"] = {k: str(v) for k, v in info.items()}
        finally:
            dev.close()
    except Exception:
        pass
    r["alive"] = bool(r["https"] or r["http"] or r["snmp"] or r["bacnet"] or r["modbus"])
    return r


def probe_text(r):
    lines = []
    lines.append("  Web (HTTPS 443): %s" % ("AÇIK" if r["https"] else "yok"))
    lines.append("  Web (HTTP 80):   %s" % ("AÇIK" if r["http"] else "yok"))
    if r["snmp"]:
        lines.append("  SNMP:            AÇIK (community %s, v%s) %s" % (r["snmp"]["community"], r["snmp"]["version"], r["snmp"]["descr"][:60]))
    else:
        lines.append("  SNMP:            cevap yok (Unity kartında fabrikadan kapalıdır ya da bu bilgisayarın IP'si %s "
                     "kartın SNMPv1 erişim listesinde değil)" % g.local_ip_for(r["ip"]))
    if r["bacnet"]:
        b = r["bacnet"]
        lines.append("  BACnet:          AÇIK (cihaz no %s, %s %s)" % (b.get("instance"), b.get("vendor", ""), b.get("name", "")))
    else:
        lines.append("  BACnet:          cevap yok (henüz etkin değil)")
    lines.append("  Modbus TCP 502:  %s" % ("AÇIK" if r["modbus"] else "yok"))
    return "\n".join(lines)
