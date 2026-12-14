#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
galaxy7000.py - MGE / APC Galaxy 7000 (Network Management Card 66123) icin
dogrudan PC baglantisi araci.

Komutlar:
  pc-ip     PC'nin ag kartina statik IP verme komutlarini gosterir / uygular
  serial    Kartin RS232 konsolundan IP okur, statik IP verir, fabrika ayarina doner
  dhcp      PC uzerinde mini DHCP/BOOTP sunucusu calistirir (kart DHCP modundaysa IP verir)
  find      Karti SNMP ile arar (varsayilan yedek IP 172.17.16.16 veya bir subnet)
  info      Kart ve UPS kimlik bilgilerini okur
  walk      Bir OID dalinin tamamini okur (ham veri)
  watch     Canli degerleri terminalde gosterir, istenirse CSV'ye kaydeder
  serve     Canli degerleri tarayicida gosteren kucuk bir web sayfasi acar

Bagimlilik: Python 3.8+. Sadece 'serial' komutu icin: pip install pyserial
Cihaza hicbir SNMP SET (yazma) islemi gondermez; SNMP tarafi salt okunurdur.
"""

import argparse
import ipaddress
import json
import os
import platform
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROFILE = os.path.join(HERE, "profile_galaxy7000.json")
FALLBACK_IP = "172.17.16.16"          # MGE 66123: kilavuza gore DHCP yoksa kartin yedek IP'si
VERTIV_DEFAULT_IP = "169.254.24.7"     # Vertiv/Liebert Unity karti: dogrudan baglantida varsayilan IP
DEFAULT_CANDIDATES = [FALLBACK_IP, VERTIV_DEFAULT_IP]
MGE_OUI = "00:06:23"                   # MGE kartlarinin MAC on eki
APC_OUI = "00:c0:b7"                   # APC NMC kartlarinin MAC on eki

if os.name == "nt":
    os.system("")                      # Windows terminalinde ANSI renklerini ac


def _add_sudo_user_site():
    """sudo ile calisinca, normal kullanicinin 'pip install --user' paketlerini (pyserial) de bul."""
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user or os.name == "nt":
        return
    try:
        import pwd
        import site
        user_home = pwd.getpwnam(sudo_user).pw_dir
        us = site.getusersitepackages()
        my_home = os.path.expanduser("~")
        cand = us.replace(my_home, user_home, 1) if us.startswith(my_home) else us
        for path in {us, cand}:
            if os.path.isdir(path) and path not in sys.path:
                sys.path.append(path)
    except Exception:
        pass


_add_sudo_user_site()


# ============================================================================
#  SNMP v1/v2c istemcisi (bagimliliksiz, BER kodlama)
# ============================================================================

class SnmpError(Exception):
    pass


def _enc_len(n):
    if n < 0x80:
        return bytes([n])
    out = b""
    while n:
        out = bytes([n & 0xFF]) + out
        n >>= 8
    return bytes([0x80 | len(out)]) + out


def _tlv(tag, payload):
    return bytes([tag]) + _enc_len(len(payload)) + payload


def _enc_int(v):
    if v == 0:
        return _tlv(0x02, b"\x00")
    out = b""
    neg = v < 0
    while True:
        out = bytes([v & 0xFF]) + out
        v >>= 8
        if (not neg and v == 0 and not (out[0] & 0x80)) or (neg and v == -1 and (out[0] & 0x80)):
            break
    return _tlv(0x02, out)


def _enc_oid(oid):
    arcs = [int(x) for x in oid.strip(".").split(".")]
    if len(arcs) < 2:
        raise ValueError("OID en az iki parcali olmali: %s" % oid)
    body = bytes([arcs[0] * 40 + arcs[1]])
    for a in arcs[2:]:
        chunk = [a & 0x7F]
        a >>= 7
        while a:
            chunk.insert(0, 0x80 | (a & 0x7F))
            a >>= 7
        body += bytes(chunk)
    return _tlv(0x06, body)


def _dec_tlv(data, pos):
    tag = data[pos]
    pos += 1
    ln = data[pos]
    pos += 1
    if ln & 0x80:
        nb = ln & 0x7F
        ln = int.from_bytes(data[pos:pos + nb], "big")
        pos += nb
    return tag, data[pos:pos + ln], pos + ln


def _dec_oid(b):
    if not b:
        return ""
    arcs = [b[0] // 40, b[0] % 40]
    val = 0
    for byte in b[1:]:
        val = (val << 7) | (byte & 0x7F)
        if not byte & 0x80:
            arcs.append(val)
            val = 0
    return ".".join(str(a) for a in arcs)


END_OF_MIB = object()
NO_SUCH = object()


def _dec_value(tag, b):
    if tag == 0x02:                                   # INTEGER
        return int.from_bytes(b, "big", signed=True)
    if tag == 0x04:                                   # OCTET STRING
        try:
            s = b.decode("utf-8")
            if all(c.isprintable() or c in "\r\n\t" for c in s):
                return s.strip("\x00").strip()
        except UnicodeDecodeError:
            pass
        return "0x" + b.hex()
    if tag == 0x05:
        return None
    if tag == 0x06:
        return _dec_oid(b)
    if tag == 0x40:                                   # IpAddress
        return ".".join(str(x) for x in b)
    if tag in (0x41, 0x42, 0x43, 0x46):               # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(b, "big")
    if tag in (0x80, 0x81):
        return NO_SUCH
    if tag == 0x82:
        return END_OF_MIB
    return "0x" + b.hex()


def _build_request(version, community, pdu_tag, req_id, oids):
    vbs = b"".join(_tlv(0x30, _enc_oid(o) + b"\x05\x00") for o in oids)
    pdu = _tlv(pdu_tag, _enc_int(req_id) + _enc_int(0) + _enc_int(0) + _tlv(0x30, vbs))
    return _tlv(0x30, _enc_int(version) + _tlv(0x04, community.encode()) + pdu)


def _parse_response(data):
    _, msg, _ = _dec_tlv(data, 0)
    pos = 0
    _, ver, pos = _dec_tlv(msg, pos)
    _, comm, pos = _dec_tlv(msg, pos)
    tag, pdu, pos = _dec_tlv(msg, pos)
    if tag != 0xA2:
        raise SnmpError("Beklenmeyen PDU tipi 0x%02x" % tag)
    p = 0
    _, rid, p = _dec_tlv(pdu, p)
    _, est, p = _dec_tlv(pdu, p)
    _, eix, p = _dec_tlv(pdu, p)
    _, vbl, p = _dec_tlv(pdu, p)
    binds = []
    q = 0
    while q < len(vbl):
        _, vb, q = _dec_tlv(vbl, q)
        _, oidb, r = _dec_tlv(vb, 0)
        vtag, vval, r = _dec_tlv(vb, r)
        binds.append((_dec_oid(oidb), _dec_value(vtag, vval)))
    return (int.from_bytes(rid, "big", signed=True),
            int.from_bytes(est, "big"), int.from_bytes(eix, "big"), binds)


def local_ip_for(host, port=161):
    """Bu bilgisayarin 'host'a giderken kullandigi kaynak IP (paket gondermez)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, port))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "?"


class SnmpClient:
    """Tek UDP soketi uzerinden salt okunur SNMP istemcisi."""

    def __init__(self, host, community="public", version="2c", port=161,
                 timeout=2.0, retries=1):
        self.host = host
        self.port = port
        self.community = community
        self.version = 1 if version in ("2c", "2") else 0
        self.timeout = timeout
        self.retries = retries
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)

    def close(self):
        self.sock.close()

    def _request(self, pdu_tag, oids):
        req_id = random.randint(1, 0x7FFFFFFF)
        pkt = _build_request(self.version, self.community, pdu_tag, req_id, oids)
        for _ in range(self.retries + 1):
            self.sock.sendto(pkt, (self.host, self.port))
            deadline = time.time() + self.timeout
            while time.time() < deadline:
                try:
                    self.sock.settimeout(max(0.05, deadline - time.time()))
                    data, _ = self.sock.recvfrom(65535)
                except socket.timeout:
                    break
                except ConnectionResetError:      # Windows: ICMP port unreachable
                    break
                try:
                    rid, est, eix, binds = _parse_response(data)
                except Exception:
                    continue
                if rid == req_id:
                    return est, eix, binds
        raise SnmpError("Cevap yok: %s (community/surum dogru mu? Bu bilgisayar %s adresinden soruyor; "
                        "Vertiv Unity kartinda bu IP SNMPv1 erisim listesinde olmali)" % (self.host, local_ip_for(self.host)))

    def get(self, oids, chunk=20):
        """Birden fazla OID okur. Desteklenmeyenleri atlar. {oid: deger} doner."""
        result = {}
        oids = list(oids)
        for i in range(0, len(oids), chunk):
            part = oids[i:i + chunk]
            while part:
                est, eix, binds = self._request(0xA0, part)
                if est == 0:
                    for o, v in binds:
                        if v is not NO_SUCH and v is not END_OF_MIB:
                            result[o] = v
                    break
                if est == 2 and 1 <= eix <= len(part):     # noSuchName (v1): o OID'yi cikar
                    part.pop(eix - 1)
                    continue
                if est == 1 and len(part) > 1:              # tooBig: ikiye bol
                    half = len(part) // 2
                    result.update(self.get(part[:half], chunk=half))
                    result.update(self.get(part[half:], chunk=half))
                    break
                raise SnmpError("SNMP hata kodu %d (index %d)" % (est, eix))
        return result

    def walk(self, root, max_rows=5000):
        root = root.strip(".")
        cur = root
        rows = []
        while len(rows) < max_rows:
            est, eix, binds = self._request(0xA1, [cur])
            if est != 0 or not binds:
                break
            oid, val = binds[0]
            if val is END_OF_MIB or not (oid == root or oid.startswith(root + ".")):
                break
            if oid == cur:
                break
            rows.append((oid, val))
            cur = oid
        return rows


def snmp_sweep(hosts, community, version, port=161, timeout=2.5, oid="1.3.6.1.2.1.1.1.0"):
    """Birden cok IP'ye ayni anda sysDescr sorar. {ip: sysDescr} doner."""
    ver = 1 if version in ("2c", "2") else 0
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.2)
    ids = {}
    for h in hosts:
        rid = random.randint(1, 0x7FFFFFFF)
        ids[rid] = str(h)
        try:
            sock.sendto(_build_request(ver, community, 0xA0, rid, [oid]), (str(h), port))
        except OSError:
            pass
        time.sleep(0.004)                       # kartlari yormamak icin kucuk aralik
    found = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            continue
        except OSError:                         # Mac: "Host is down" (ARP cevabi yok) vb.
            time.sleep(0.05)
            continue
        try:
            rid, est, _, binds = _parse_response(data)
        except Exception:
            continue
        if rid in ids and est == 0 and binds:
            found[addr[0]] = binds[0][1]
    sock.close()
    return found


# ============================================================================
#  Profil (OID listesi) ve deger bicimlendirme
# ============================================================================

def load_profile(path):
    with open(path, "r", encoding="utf-8") as f:
        prof = json.load(f)
    phases = prof.get("phases", 3)
    metrics = []
    for m in prof["metrics"]:
        if "{p}" in m["oid"]:
            for p in range(1, phases + 1):
                mm = dict(m)
                mm["oid"] = m["oid"].replace("{p}", str(p))
                mm["key"] = m["key"].replace("{p}", str(p))
                mm["label"] = m["label"].replace("{p}", str(p))
                metrics.append(mm)
                for alt in m.get("alt_oids", []):           # ayni deger, baska kart surumunde baska adres
                    metrics.append(dict(mm, oid=alt.replace("{p}", str(p)), alt=True))
        else:
            metrics.append(dict(m))
            for alt in m.get("alt_oids", []):
                metrics.append(dict(m, oid=alt, alt=True))
    prof["expanded"] = metrics
    return prof


VENDORS = {"705": "MGE / APC (Galaxy)", "318": "APC / Schneider", "476": "Vertiv / Liebert",
           "534": "Eaton"}
SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
SYS_DESCR = "1.3.6.1.2.1.1.1.0"


def vendor_of(sys_oid):
    """sysObjectID'den uretici adini tahmin et (1.3.6.1.4.1.<numara>...)."""
    s = str(sys_oid or "").strip(".")
    if s.startswith("1.3.6.1.4.1."):
        num = s.split(".")[6] if len(s.split(".")) > 6 else ""
        return VENDORS.get(num, "Uretici no %s" % num)
    return ""


def list_profiles():
    out = []
    for fn in sorted(os.listdir(HERE)):
        if fn.startswith("profile_") and fn.endswith(".json"):
            path = os.path.join(HERE, fn)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                out.append({"path": path, "file": fn, "name": d.get("name", fn),
                            "match": d.get("match", []), "fallback": d.get("fallback", False)})
            except Exception:
                pass
    return out


def detect_profile(client):
    """Kartin sysObjectID'sine gore profil secer. (profil_yolu, sysObjectID, sysDescr, neden) doner."""
    info = client.get([SYS_OBJECT_ID, SYS_DESCR])
    sys_oid = str(info.get(SYS_OBJECT_ID, ""))
    descr = info.get(SYS_DESCR, "")
    profs = list_profiles()
    for p in profs:
        for pre in p["match"]:
            if pre and (sys_oid == pre or sys_oid.startswith(pre + ".")):
                return p["path"], sys_oid, descr, "sysObjectID %s" % sys_oid
    # Tanimsiz: hangi MIB'e cevap veriyor diye bak
    probe = client.get(["1.3.6.1.4.1.705.1.5.2.0", "1.3.6.1.2.1.33.1.2.4.0"])
    if "1.3.6.1.4.1.705.1.5.2.0" in probe:
        p = next((x for x in profs if "1.3.6.1.4.1.705" in x["match"]), None)
        if p:
            return p["path"], sys_oid, descr, "MGE MIB cevap veriyor"
    p = next((x for x in profs if x["fallback"]), None) or (profs[0] if profs else None)
    why = "UPS-MIB cevap veriyor" if "1.3.6.1.2.1.33.1.2.4.0" in probe else "varsayilan profil"
    return (p["path"] if p else DEFAULT_PROFILE), sys_oid, descr, why


def all_known_metrics(preferred_path=None):
    """Butun profillerdeki metrikler; tercih edilen profil once. Ayni OID iki kez gelmez."""
    profs = list_profiles()
    profs.sort(key=lambda p: (0 if preferred_path and os.path.abspath(p["path"]) == os.path.abspath(preferred_path) else 1, p["file"]))
    out, seen_oid, kpis = [], set(), []
    for p in profs:
        prof = load_profile(p["path"])
        for m in prof["expanded"]:
            if m["oid"] in seen_oid:
                continue
            seen_oid.add(m["oid"])
            out.append(dict(m, source=prof.get("name", p["file"])))
        for k in prof.get("kpi", []):
            if k not in kpis:
                kpis.append(k)
    return out, kpis


def build_discovered(found_oids, preferred_path=None):
    """Kesifte cevap veren OID'lerden cihaza ozel profil kurar."""
    found = set(found_oids)
    metrics, kpis = all_known_metrics(preferred_path)
    chosen, keys = [], set()
    for m in metrics:
        if m["oid"] in found and m["key"] not in keys:
            keys.add(m["key"])
            chosen.append(m)
    pref_kpi = load_profile(preferred_path).get("kpi", []) if preferred_path else []
    kpi = []
    for k in pref_kpi + kpis:
        if len(kpi) >= 6:
            break
        k2 = k if k in keys else ("std_" + k if "std_" + k in keys else None)
        if k2 and k2 not in kpi:
            kpi.append(k2)
    sources = {}
    for m in chosen:
        sources[m["source"]] = sources.get(m["source"], 0) + 1
    name = "Keşif: %d değer (%s)" % (len(chosen), ", ".join("%s %d" % (k.split(" (")[0], v) for k, v in sources.items()))
    return {"name": name, "expanded": chosen, "kpi": kpi, "sources": sources}


def discover_metrics(client, preferred_path=None):
    """Bilinen butun OID'leri karta sorar; cevap verenleri dondurur."""
    metrics, _ = all_known_metrics(preferred_path)
    raw = client.get([m["oid"] for m in metrics])
    return [o for o in raw]


def resolve_profile(client, profile):
    if profile and profile != "auto":
        return profile, None
    path, sys_oid, descr, why = detect_profile(client)
    return path, "%s (%s)" % (os.path.basename(path), why)


def fmt_value(m, raw):
    if raw is None:
        return None, "-", False
    enum = m.get("enum")
    if enum is not None:
        txt = enum.get(str(raw), str(raw))
        alarm = str(raw) in [str(x) for x in m.get("alarm_if", [])]
        return raw, txt, alarm
    if isinstance(raw, int) and m.get("unit") == "ticks":
        s = raw // 100
        return s, "%dg %02d:%02d:%02d" % (s // 86400, s % 86400 // 3600, s % 3600 // 60, s % 60), False
    if isinstance(raw, int):
        v = raw * m.get("scale", 1)
        v = round(v, 2)
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        txt = "%s %s" % (v, m.get("unit", "")) if m.get("unit") else str(v)
        alarm = False
        if "alarm_below" in m and v < m["alarm_below"]:
            alarm = True
        if "alarm_above" in m and v > m["alarm_above"]:
            alarm = True
        return v, txt.strip(), alarm
    return raw, str(raw), False


def poll(client, prof, unsupported):
    metrics = [m for m in prof["expanded"] if m["oid"] not in unsupported]
    raw = client.get([m["oid"] for m in metrics])
    out = []
    seen = set()
    for m in metrics:
        if m["oid"] not in raw:
            unsupported.add(m["oid"])
            continue
        if m["key"] in seen:                # ana adres de alternatif de varsa ilki yeter
            continue
        seen.add(m["key"])
        val, txt, alarm = fmt_value(m, raw[m["oid"]])
        out.append({"group": m["group"], "key": m["key"], "label": m["label"],
                    "value": val, "text": txt, "alarm": alarm, "oid": m["oid"]})
    return out


# ============================================================================
#  Komut: pc-ip
# ============================================================================

def os_kind():
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "mac"
    return "linux"


def parse_mac_services(out):
    """'networksetup -listnetworkserviceorder' ciktisini [{service, port, device}] listesine cevirir."""
    items = []
    lines = out.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^\((\d+|\*)\)\s+(.+)$", line.strip())
        if m and i + 1 < len(lines):
            hw = re.search(r"Hardware Port:\s*([^,]+),\s*Device:\s*([^)]*)\)", lines[i + 1])
            if hw:
                items.append({"service": m.group(2).strip(), "port": hw.group(1).strip(),
                              "device": hw.group(2).strip(), "enabled": m.group(1) != "*"})
    return items


def mac_services():
    try:
        out = subprocess.run(["networksetup", "-listnetworkserviceorder"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return []
    return parse_mac_services(out)


def resolve_mac_service(iface, services=None):
    """en7 / donanim adi / servis adi -> networksetup'in bekledigi servis adi."""
    services = mac_services() if services is None else services
    if not iface:
        eth = [x for x in services if x["device"].startswith("en") and "wi-fi" not in x["port"].lower()
               and x["device"] != "en0" and x.get("enabled", True)]
        return eth[0]["service"] if len(eth) == 1 else "USB 10/100/1000 LAN"
    for x in services:
        if iface in (x["service"], x["device"], x["port"]):
            return x["service"]
    return iface


def mac_device_of(service, services=None):
    services = mac_services() if services is None else services
    for x in services:
        if service in (x["service"], x["port"], x["device"]):
            return x["device"]
    return None


def pc_ip_commands(kind, ip, mask, iface):
    """(statik IP komutu, geri alma komutu, arayuz listeleme komutu) doner."""
    net = ipaddress.ip_interface("%s/%s" % (ip, mask))
    if kind == "windows":
        name = iface or "Ethernet"
        set_cmd = ['netsh', 'interface', 'ipv4', 'set', 'address', 'name=%s' % name,
                   'static', ip, str(net.netmask)]
        revert = 'netsh interface ipv4 set address name="%s" source=dhcp' % name
        lst = "netsh interface ipv4 show interfaces"
    elif kind == "mac":
        # macOS'ta --iface, 'networksetup -listallnetworkservices' ciktisindaki servis adidir
        name = resolve_mac_service(iface) if sys.platform == "darwin" else (iface or "USB 10/100/1000 LAN")
        set_cmd = ['networksetup', '-setmanual', name, ip, str(net.netmask)]
        revert = 'sudo networksetup -setdhcp "%s"' % name
        lst = "networksetup -listallnetworkservices   (BSD adi icin: networksetup -listallhardwareports)"
    else:
        name = iface or "eth0"
        set_cmd = ['ip', 'addr', 'add', str(net), 'dev', name]
        revert = "sudo ip addr del %s dev %s" % (net, name)
        lst = "ip -br link"
    return set_cmd, revert, lst


def mac_current_ip(device):
    try:
        out = subprocess.run(["ipconfig", "getifaddr", device], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""
    return out if re.match(r"^\d+\.\d+\.\d+\.\d+$", out) else ""


def cmd_pc_ip(a):
    kind = os_kind()
    set_cmd, revert, lst = pc_ip_commands(kind, a.ip, a.mask, a.iface)
    print("Sistem: %s" % kind)
    print("Arayuz adlarini gormek icin:  " + lst)
    shown = " ".join('"%s"' % x if " " in x else x for x in set_cmd)
    print("Statik IP komutu (%s):\n  %s" % ("yonetici olarak" if kind == "windows" else "sudo ile", shown))
    print("Geri almak icin:\n  " + revert)
    if a.apply:
        if kind != "windows" and hasattr(os, "geteuid") and os.geteuid() != 0:
            set_cmd = ["sudo"] + set_cmd
        print("\nUygulaniyor...")
        r = subprocess.run(set_cmd, text=True)
        print("Komut tamam." if r.returncode == 0 else "Basarisiz (yonetici olarak calistirdiniz mi?)")
        if kind == "mac" and r.returncode == 0:
            dev = mac_device_of(set_cmd[-3])
            time.sleep(1.5)
            got = mac_current_ip(dev) if dev else ""
            if got == a.ip:
                print("Dogrulandi: %s = %s" % (dev, got))
            else:
                print("UYARI: %s arayuzunde IP %s gorunuyor, beklenen %s. Arayuz adini kontrol edin." % (dev, got or "-", a.ip))


# ============================================================================
#  Komut: serial (RS232 konsol otomasyonu)
# ============================================================================

class ConsoleSession:
    """Kartin 9600-8N1 konsol menusunu adim adim yonetir. ser: read/write nesnesi."""

    def __init__(self, ser, echo=True, login="MGEUPS", password="MGEUPS"):
        self.ser = ser
        self.echo = echo
        self.login = login
        self.password = password
        self.buf = ""

    def _read(self, wait):
        end = time.time() + wait
        got = ""
        while time.time() < end:
            chunk = self.ser.read(256)
            if chunk:
                t = chunk.decode("latin-1", "replace")
                got += t
                if callable(self.echo):
                    self.echo(t)
                elif self.echo:
                    sys.stdout.write(t)
                    sys.stdout.flush()
                end = max(end, time.time() + 0.4)      # veri akarken biraz daha bekle
            else:
                time.sleep(0.05)
        self.buf += got
        return got

    def send(self, s):
        self.ser.write(s.encode("latin-1"))

    def expect(self, words, timeout=6.0):
        end = time.time() + timeout
        seen = ""
        while time.time() < end:
            seen += self._read(0.3)
            low = seen.lower()
            for w in words:
                if w.lower() in low:
                    return w, seen
        return None, seen

    def open_menu(self):
        for _ in range(6):
            self.send("\r")
            hit, seen = self.expect(["Network configuration", "assword", "ogin", "MGEUPS"], 3)
            if hit == "Network configuration":
                return True
            if hit == "assword":
                self.send(self.password + "\r")
            else:
                self.send(self.login + "\r")
            hit, seen = self.expect(["Network configuration", "assword"], 4)
            if hit == "Network configuration":
                return True
            if hit == "assword":
                self.send(self.password + "\r")
                hit, _ = self.expect(["Network configuration"], 4)
                if hit:
                    return True
        return False

    def key(self, k, expect_words, timeout=5):
        self.send(k)
        hit, seen = self.expect(expect_words, timeout)
        if not hit:                         # bazi surumler Enter bekler
            self.send("\r")
            hit, seen = self.expect(expect_words, timeout)
        return hit, seen

    def to_main(self):
        """Ana menu ('Return to Default' satiri gorunene kadar) 0 ile geri cik."""
        for _ in range(4):
            hit, _ = self.key("0", ["Return to Default"], 3)
            if hit:
                return True
        return False

    def read_network(self):
        self.key("2", ["Read Network", "Modify"])
        _, seen = self.key("1", ["Gateway", "Mode"], 6)
        self._read(1.0)
        self.to_main()
        return seen

    def _read_prompt(self, timeout=4.0):
        """Bir soru (?, :, ] ile biten satir) ya da 'Done' gelene kadar oku."""
        end = time.time() + timeout
        got = ""
        quiet_since = time.time()
        while time.time() < end:
            t = self._read(0.15)
            if t:
                got += t
                quiet_since = time.time()
                continue
            tail = got.rstrip()
            if "done" in got.lower() or (tail[-1:] in ("?", ":", "]") and time.time() - quiet_since > 0.25):
                break
        return got

    def modify_network(self, ip, mask, gw):
        self.key("2", ["Modify"])
        self.send("2")
        answered = 0
        while answered < 20:
            got = self._read_prompt()
            if not got:
                self.send("\r")
                got = self._read_prompt()
                if not got:
                    raise RuntimeError("Konsol cevap vermiyor.")
            if "done" in got.lower():
                return True
            line = got.strip().splitlines()[-1].lower() if got.strip() else ""
            if not (line.endswith("?") or line.endswith(":") or line.endswith("]")):
                continue
            if "dhcp" in line or "bootp" in line:
                ans = "n"
            elif "gateway" in line:
                ans = gw
            elif "mask" in line:
                ans = mask
            elif "ip" in line and "address" in line:
                ans = ip
            elif "should" in line or "save" in line or "y/n" in line or "(y" in line:
                ans = "y"
            else:
                ans = ""                        # bilinmeyen soru: mevcut degeri koru
            self.send(ans + "\r")
            answered += 1
        raise RuntimeError("Beklenen 'Done' mesaji gelmedi.")

    def restart(self):
        self.to_main()
        self.key("1", ["Restart"])
        self.send("2")
        self._read(2.0)

    def factory_defaults(self):
        self.send("4")
        hit, _ = self.expect(["?", "y/n", "Done", "Network configuration"], 6)
        if hit in ("?", "y/n"):
            self.send("y\r")
            self._read(3)


def _open_serial(port):
    try:
        import serial  # pyserial
    except ImportError:
        sys.exit("pyserial gerekli:  pip install pyserial")
    return serial.Serial(port, 9600, bytesize=8, parity="N", stopbits=1,
                         xonxoff=False, rtscts=False, timeout=0.1)


def _confirm(msg, yes):
    if yes:
        return True
    return input(msg + " [e/H]: ").strip().lower() in ("e", "evet", "y", "yes")


def cmd_serial(a):
    if a.list:
        try:
            from serial.tools import list_ports
        except ImportError:
            sys.exit("pyserial gerekli:  pip install pyserial")
        for p in list_ports.comports():
            print("%-10s %s" % (p.device, p.description))
        return
    if not a.port:
        sys.exit("--port gerekli (ornek: --port COM3 veya --port /dev/ttyUSB0). Liste: serial --list")
    ser = _open_serial(a.port)
    s = ConsoleSession(ser)
    if a.terminal:
        print("Terminal modu. Cikis: Ctrl+C\n")
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                d = ser.read(256)
                if d:
                    sys.stdout.write(d.decode("latin-1", "replace"))
                    sys.stdout.flush()
        threading.Thread(target=reader, daemon=True).start()
        try:
            while True:
                ser.write((input() + "\r").encode("latin-1"))
        except (KeyboardInterrupt, EOFError):
            stop.set()
        return
    print("Konsol menusune giriliyor...\n")
    if not s.open_menu():
        sys.exit("\nMenu acilamadi. Kablo, port ve 9600-8N1 ayarini kontrol edin; 'serial --terminal' ile elle deneyin.")
    print("\n--- Mevcut ag ayarlari ---")
    s.read_network()
    if a.factory:
        if _confirm("\nKart FABRIKA AYARLARINA donecek (ag ve diger ayarlar sifirlanabilir). Devam?", a.yes):
            s.factory_defaults()
            print("\nFabrika ayarlari istegi gonderildi.")
    if a.ip:
        print("\n--- Statik IP yaziliyor: %s / %s / gw %s ---" % (a.ip, a.mask, a.gw))
        s.modify_network(a.ip, a.mask, a.gw)
        print("\nAyarlar kaydedildi.")
        if _confirm("Kart yeniden baslatilsin mi? (UPS'in kendisi etkilenmez, sadece ag karti ~1 dk yeniden baslar)", a.yes):
            s.restart()
            print("\nKart yeniden baslatiliyor. ~1 dakika sonra:  python galaxy7000.py find --ip %s" % a.ip)
        else:
            print("Yeni ayar, kart yeniden baslatilinca gecerli olur.")
    ser.close()


# ============================================================================
#  Komut: dhcp (mini DHCP/BOOTP sunucusu)
# ============================================================================

def _mac_str(b):
    return ":".join("%02x" % x for x in b)


def parse_dhcp_options(req):
    """DHCP seceneklerini {kod: bayt} sozlugune cevirir."""
    opts = {}
    if len(req) < 240 or req[236:240] != b"\x63\x82\x53\x63":
        return opts
    i = 240
    while i < len(req):
        o = req[i]
        if o == 255:
            break
        if o == 0:
            i += 1
            continue
        if i + 1 >= len(req):
            break
        ln = req[i + 1]
        opts[o] = req[i + 2:i + 2 + ln]
        i += 2 + ln
    return opts


def build_dhcp_reply(req, server_ip, offer_ip, mask, lease=86400):
    """Gelen DHCP/BOOTP istegine cevap uretir.
    (paket | None, tur, mac, bilgi) doner. tur: OFFER, ACK, NAK, BOOTP ya da yok sayilma nedeni."""
    if len(req) < 240 or req[0] != 1:
        return None, None, None, {}
    xid = req[4:8]
    flags = req[10:12]
    giaddr = req[24:28]
    chaddr = req[28:44]
    mac = _mac_str(chaddr[:req[2] or 6])
    opts = parse_dhcp_options(req)
    info = {}
    if 50 in opts and len(opts[50]) == 4:
        info["istenen_ip"] = socket.inet_ntoa(opts[50])
    if 54 in opts and len(opts[54]) == 4:
        info["sunucu"] = socket.inet_ntoa(opts[54])
    if 60 in opts:
        info["cihaz_sinifi"] = opts[60].decode("latin-1", "replace")
    if 12 in opts:
        info["hostname"] = opts[12].decode("latin-1", "replace")
    ciaddr = req[12:16]
    if ciaddr != b"\x00\x00\x00\x00":
        info["mevcut_ip"] = socket.inet_ntoa(ciaddr)
    mtype = opts[53][0] if 53 in opts and opts[53] else None

    if mtype is not None and mtype not in (1, 3):              # sadece DISCOVER / REQUEST
        return None, "yok sayildi (tip %d)" % mtype, mac, info
    if mtype == 3:
        if info.get("sunucu") and info["sunucu"] != server_ip:  # baska sunucunun teklifini secmis
            return None, "yok sayildi (baska sunucu)", mac, info
        wanted = info.get("istenen_ip") or info.get("mevcut_ip")
        if wanted and wanted != offer_ip:
            reply_type = 6                                     # NAK: eski IP'yi birak, bastan basla
        else:
            reply_type = 5                                     # ACK
    elif mtype == 1:
        reply_type = 2                                         # OFFER
    else:
        reply_type = None                                      # BOOTP

    rep = bytearray(240)
    rep[0] = 2
    rep[1] = req[1]
    rep[2] = req[2]
    rep[4:8] = xid
    rep[10:12] = flags
    rep[24:28] = giaddr
    rep[28:44] = chaddr
    rep[236:240] = b"\x63\x82\x53\x63"
    o = b""
    if reply_type == 6:
        o += bytes([53, 1, 6]) + bytes([54, 4]) + socket.inet_aton(server_ip)
    else:
        rep[16:20] = socket.inet_aton(offer_ip)
        rep[20:24] = socket.inet_aton(server_ip)
        if reply_type is not None:
            o += bytes([53, 1, reply_type])
            o += bytes([54, 4]) + socket.inet_aton(server_ip)
            o += bytes([51, 4]) + struct.pack("!I", lease)
            o += bytes([58, 4]) + struct.pack("!I", lease // 2)
            o += bytes([59, 4]) + struct.pack("!I", lease * 7 // 8)
        o += bytes([1, 4]) + socket.inet_aton(mask)
        o += bytes([3, 4]) + socket.inet_aton(server_ip)       # gateway: bazi cihazlar bunu sart kosar
        o += bytes([6, 4]) + socket.inet_aton(server_ip)       # DNS (kullanilmasa da)
        o += bytes([28, 4]) + socket.inet_aton(str(ipaddress.ip_interface("%s/%s" % (server_ip, mask)).network.broadcast_address))
        if "APC" in info.get("cihaz_sinifi", "") or mac.startswith(MGE_OUI) or mac.startswith(APC_OUI):
            o += bytes([43, 6, 1, 4]) + b"1APC"               # APC/MGE kartlari icin vendor cookie
    o += b"\xff"
    rep += o
    if len(rep) < 300:
        rep += b"\x00" * (300 - len(rep))
    kind = {2: "OFFER", 5: "ACK", 6: "NAK", None: "BOOTP"}[reply_type]
    return bytes(rep), kind, mac, info


def reply_targets(server_ip, mask):
    """Cevabin gidecegi adresler: genel yayin + o subnet'in yayin adresi.
    macOS/Linux genel yayini (255.255.255.255) varsayilan arayuzden (cogu zaman Wi-Fi)
    gonderebilir; subnet yayini ise dogru Ethernet arayuzunden cikar."""
    net = ipaddress.ip_interface("%s/%s" % (server_ip, mask)).network
    return ["255.255.255.255", str(net.broadcast_address)]


def _bind_to_iface(sock, iface):
    """Soketi belirli bir ag arayuzune bagla (macOS: IP_BOUND_IF, Linux: SO_BINDTODEVICE)."""
    if not iface:
        return False
    try:
        if sys.platform == "darwin":
            sock.setsockopt(socket.IPPROTO_IP, 25, socket.if_nametoindex(iface))   # IP_BOUND_IF
            return True
        if sys.platform.startswith("linux"):
            sock.setsockopt(socket.SOL_SOCKET, 25, iface.encode() + b"\0")        # SO_BINDTODEVICE
            return True
    except OSError as e:
        print("Uyari: '%s' arayuzune baglanamadi (%s). Subnet yayini kullanilacak." % (iface, e))
    return False


def run_dhcp(server_ip, offer_ip, mask, iface=None, log=print, stop=None, port=67, only_macs=None):
    """Mini DHCP/BOOTP sunucusu. stop (threading.Event) set edilince durur.
    only_macs verilirse sadece o MAC'lere cevap verir (paylasilan switch'te diger cihazlara dokunmamak icin).
    Hata durumunda RuntimeError firlatir."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if os.name != "nt":
        _bind_to_iface(sock, iface)
    bind_ip = server_ip if os.name == "nt" else ""
    try:
        sock.bind((bind_ip, port))
    except PermissionError:
        sock.close()
        raise RuntimeError("Port 67 icin yonetici/root yetkisi gerekli.")
    except OSError as e:
        sock.close()
        raise RuntimeError("Port 67 acilamadi (%s). PC'de baska bir DHCP servisi calisiyor olabilir "
                           "ya da PC'de bu IP (%s) tanimli degil." % (e, server_ip))
    sock.settimeout(1.0)
    targets = reply_targets(server_ip, mask)
    net = ipaddress.ip_interface("%s/%s" % (server_ip, mask)).network
    leases = {}                                   # MAC -> IP: her karta ayri adres

    def ip_for(mac):
        if mac not in leases:
            used = set(leases.values()) | {server_ip}
            cand = ipaddress.ip_address(offer_ip)
            while str(cand) in used and cand + 1 in net:
                cand += 1
            leases[mac] = str(cand)
            log("%s  %s  icin %s ayrildi" % (datetime.now().strftime("%H:%M:%S"), mac, cand))
        return leases[mac]

    log("DHCP/BOOTP sunucusu dinliyor. Kartlara %s adresinden baslayarak sirayla IP verilecek (%s)." % (offer_ip, mask))
    log("Kart DHCP modundaysa birkac dakika icinde istek gelir. Hizlandirmak icin kartin "
        "Ethernet kablosunu cikarip takabilirsiniz.")
    acked = False
    ignored = set()
    if only_macs:
        only_macs = {m.lower() for m in only_macs}
        log("Sadece şu MAC'lere cevap verilecek: %s" % ", ".join(sorted(only_macs)))
    try:
        while not (stop and stop.is_set()):
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue
            if len(data) < 240 or data[0] != 1:
                continue
            req_mac = _mac_str(data[28:28 + (data[2] or 6)])
            if only_macs and req_mac.lower() not in only_macs:
                if req_mac not in ignored:
                    ignored.add(req_mac)
                    log("%s  %s  DHCP istedi, listede olmadığı için cevap verilmedi" % (
                        datetime.now().strftime("%H:%M:%S"), req_mac))
                continue
            my_ip = ip_for(req_mac)
            rep, kind, mac, info = build_dhcp_reply(data, server_ip, my_ip, mask)
            if not mac:
                continue
            tag = "  (MGE karti)" if mac.startswith(MGE_OUI) else ("  (APC NMC karti)" if mac.startswith(APC_OUI) else "")
            extra = "  ".join("%s=%s" % (k, v) for k, v in info.items())
            now = datetime.now().strftime("%H:%M:%S")
            if rep is None:
                log("%s  %s  %s  %s" % (now, mac, kind, extra))
                continue
            if kind == "NAK":
                log("%s  %s  ->  NAK  (kart eski IP'sini %s istiyor; reddedildi, %s teklif edilecek)%s" % (
                    now, mac, info.get("istenen_ip") or info.get("mevcut_ip"), my_ip, tag))
            else:
                log("%s  %s  ->  %s  %s%s%s" % (now, mac, kind, my_ip, tag, ("  [" + extra + "]") if extra else ""))
            for dst in targets:
                try:
                    sock.sendto(rep, (dst, 68))
                except OSError:
                    pass
            if kind in ("ACK", "BOOTP"):
                acked = True
                log("Kart IP aldi: %s (%s). Kalici statik IP icin web arayuzunden ya da seri konsoldan "
                    "ayarlayin." % (my_ip, mac))
    finally:
        sock.close()
    return acked


def cmd_dhcp(a):
    try:
        run_dhcp(a.server_ip, a.offer_ip, a.mask, a.iface)
    except RuntimeError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        pass


# ============================================================================
#  Aktif alarmlar
# ============================================================================

# RFC 1628 UPS-MIB: upsWellKnownAlarms (1.3.6.1.2.1.33.1.6.3.x)
UPS_MIB_ALARMS = {
    1: "Akü arızalı (değişmeli)", 2: "Aküde çalışıyor", 3: "Akü düşük", 4: "Akü tükendi",
    5: "Sıcaklık sınır dışı", 6: "Giriş hatalı", 7: "Çıkış hatalı", 8: "Çıkış aşırı yük",
    9: "Bypass'ta", 10: "Bypass hatalı", 11: "Çıkış istekle kapatıldı", 12: "UPS istekle kapatıldı",
    13: "Şarj cihazı arızalı", 14: "UPS çıkışı kapalı", 15: "UPS sistemi kapalı", 16: "Fan arızası",
    17: "Sigorta arızası", 18: "Genel arıza", 19: "Teşhis testi başarısız", 20: "İletişim kaybı",
    21: "Şebeke bekleniyor", 22: "Kapanma bekliyor", 23: "Kapanma yakın", 24: "Test sürüyor",
}

# MGE MIB durum bayraklari (deger 1 = evet/alarm). NUT MGE MIB tanimina gore.
MGE_FLAGS = {
    "1.3.6.1.4.1.705.1.5.9.0": "Akü arızası", "1.3.6.1.4.1.705.1.5.10.0": "Akü yok",
    "1.3.6.1.4.1.705.1.5.11.0": "Akü değişimi gerekli", "1.3.6.1.4.1.705.1.5.12.0": "Akü kullanılamıyor",
    "1.3.6.1.4.1.705.1.5.13.0": "Akü tam dolu değil", "1.3.6.1.4.1.705.1.5.14.0": "Akü düşük",
    "1.3.6.1.4.1.705.1.5.15.0": "Şarj cihazı arızası", "1.3.6.1.4.1.705.1.5.16.0": "Akü düşük durumu",
    "1.3.6.1.4.1.705.1.5.17.0": "Akü yeniden şarj düşük",
    "1.3.6.1.4.1.705.1.6.3.0": "Giriş hatalı",
    "1.3.6.1.4.1.705.1.7.3.0": "Aküde çalışıyor", "1.3.6.1.4.1.705.1.7.4.0": "Bypass'ta",
    "1.3.6.1.4.1.705.1.7.5.0": "Bypass kullanılamıyor", "1.3.6.1.4.1.705.1.7.6.0": "Bypass yok",
    "1.3.6.1.4.1.705.1.7.7.0": "Şebeke yok", "1.3.6.1.4.1.705.1.7.8.0": "Boost modunda",
    "1.3.6.1.4.1.705.1.7.9.0": "İnverter kapalı", "1.3.6.1.4.1.705.1.7.10.0": "Aşırı yük",
    "1.3.6.1.4.1.705.1.7.11.0": "Aşırı sıcaklık", "1.3.6.1.4.1.705.1.7.12.0": "Buck modunda",
}
MGE_FAIL_CAUSE = {"2": "Giriş gerilimi tolerans dışı", "3": "Giriş frekansı tolerans dışı", "4": "Şebeke kesik"}


def _ago(ticks_now, ticks_then):
    try:
        sec = max(0, (int(ticks_now) - int(ticks_then)) // 100)
    except Exception:
        return ""
    if sec < 60:
        return "%d sn" % sec
    if sec < 3600:
        return "%d dk" % (sec // 60)
    if sec < 86400:
        return "%d sa %d dk" % (sec // 3600, sec % 3600 // 60)
    return "%d gün %d sa" % (sec // 86400, sec % 86400 // 3600)


ALARM_ROW = "1.3.6.1.2.1.33.1.6.2.1"          # upsAlarmEntry: .2 = descr, .3 = time


def _collect_alarm_rows(rows, descr, times):
    """upsAlarmEntry satirlarini (<sutun>.<satir>[.0]) descr/times sozluklerine ekler."""
    for oid, val in rows:
        if not oid.startswith(ALARM_ROW + "."):
            continue
        rel = oid[len(ALARM_ROW) + 1:].split(".")
        if len(rel) < 2:
            continue
        col, idx = rel[0], rel[1]
        if col == "2" and val not in (None, "", NO_SUCH, END_OF_MIB):
            descr.setdefault(idx, str(val))
        elif col == "3":
            times.setdefault(idx, val)


def _alarm_fallback(client, present, descr, times):
    """Alarm tablosunu GETNEXT ile vermeyen kartlar icin yedek yollar.
    1) ust daldan (1.3.6.1.2.1.33.1.6) walk  2) upsAlarmDescr.N'leri dogrudan GET
    3) kart v1 ile konusuyorsa ayni yollari v2c ile dene. Ne ise yaradigi client'ta hatirlanir."""
    def by_walk(c):
        try:
            _collect_alarm_rows(c.walk("1.3.6.1.2.1.33.1.6", 400), descr, times)
        except SnmpError:
            pass

    def by_get(c):
        top = max(64, present * 4)
        oids = ["%s.2.%d" % (ALARM_ROW, i) for i in range(1, top + 1)]
        oids += ["%s.2.%d.0" % (ALARM_ROW, i) for i in range(1, 17)]
        try:
            got = c.get(oids)
        except SnmpError:
            return
        _collect_alarm_rows(sorted(got.items()), descr, times)
        idx = [k for k in descr if k not in times]
        if idx:
            try:
                tg = c.get(["%s.3.%s" % (ALARM_ROW, i) for i in idx])
                _collect_alarm_rows(tg.items(), descr, times)
            except SnmpError:
                pass

    for step in (by_walk, by_get):
        step(client)
        if len(descr) >= present:
            return
    if client.version == 0 and not getattr(client, "_no_v2c", False):
        c2 = SnmpClient(client.host, client.community, "2c", client.port, client.timeout, 0)
        try:
            n0 = len(descr)
            for step in (by_walk, by_get):
                step(c2)
                if len(descr) >= present:
                    break
            if len(descr) == n0:
                client._no_v2c = True
        except Exception:
            client._no_v2c = True
        finally:
            c2.close()


# APC PowerNet upsBasicStateOutputState (1.3.6.1.4.1.318.1.1.1.11.1.1.0): 64 haneli "0/1" dizisi
APC_STATE_BITS = {
    1: "Anormal durum var", 2: "Aküde çalışıyor", 3: "Akü düşük", 5: "Akü değişmeli",
    7: "AVR boost aktif", 8: "AVR trim aktif", 9: "Aşırı yük", 10: "Çalışma süresi kalibrasyonu",
    11: "Aküler boşaldı", 12: "Manuel bypass", 13: "Yazılım bypass'ı", 14: "İç arıza nedeniyle bypass'ta",
    15: "Besleme arızası nedeniyle bypass'ta", 16: "Fan arızası nedeniyle bypass'ta",
    17: "Zamanlayıcıyla uykuda", 18: "Şebeke dönene kadar uykuda", 20: "Yeniden başlıyor",
    21: "Akü iletişimi kayıp", 22: "Kontrollü kapanma başladı", 23: "Boost/trim arızası",
    24: "Çıkış gerilimi hatalı", 25: "Şarj cihazı arızası", 26: "Akü sıcaklığı yüksek",
    27: "Akü sıcaklığı uyarı", 28: "Akü sıcaklığı kritik", 29: "Kendi testi sürüyor",
    30: "Akü düşük / aküde", 31: "Üst cihazdan kapanma komutu", 32: "Alt cihazdan kapanma komutu",
    33: "Akü bağlı değil", 37: "İnverter DC dengesizliği", 38: "Transfer rölesi arızası",
    39: "Kapanma ya da transfer yapılamıyor", 40: "Akü düşük nedeniyle kapanma",
    41: "Elektronik ünite fan arızası", 42: "Ana röle arızası", 43: "Bypass rölesi arızası",
    44: "Geçici bypass", 45: "İç sıcaklık yüksek", 46: "Akü sıcaklık sensörü arızası",
    47: "Giriş bypass için aralık dışı", 48: "DC bara aşırı gerilim", 49: "PFC arızası",
    50: "Kritik donanım arızası", 53: "Acil kapatma (EPO) aktif", 54: "Yük alarmı",
    55: "Bypass faz hatası", 56: "UPS iç iletişim hatası", 58: "Kapalı", 60: "Küçük alarm / ortam alarmı",
}


def _apc_state_alarms(client):
    if getattr(client, "_no_apc_state", False):
        return []
    try:
        v = client.get(["1.3.6.1.4.1.318.1.1.1.11.1.1.0"]).get("1.3.6.1.4.1.318.1.1.1.11.1.1.0")
    except SnmpError:
        v = None
    if not isinstance(v, str) or not set(v) <= set("01") or len(v) < 8:
        client._no_apc_state = True
        return []
    return [{"source": "APC", "name": APC_STATE_BITS[i + 1], "since": "", "oid": "318.11.1.1#%d" % (i + 1)}
            for i, ch in enumerate(v) if ch == "1" and (i + 1) in APC_STATE_BITS]


# MGE Network Management Card web arayuzu: http://IP/ups_propAlarms.htm (SNMP'de alarm adi vermeyen kartlar)
MGE_WEB_ALARMS_TR = [
    ("end of warranty", "Garanti süresi bitiyor (MGE: ömür döngüsü uyarısı)"),
    ("technical check recommended", "Teknik kontrol önerilir"),
    ("battery check recommended", "Akü kontrolü önerilir"),
    ("protection lost", "Koruma kaybı (yük korumasız)"),
    ("fan fault", "Fan arızası"),
    ("on battery", "Aküde çalışıyor"), ("low battery", "Akü düşük"), ("overload", "Aşırı yük"),
    ("load on bypass", "Yük bypass'ta"), ("on bypass", "Bypass'ta"), ("inverter off", "İnverter kapalı"),
    ("rectifier", "Doğrultucu alarmı"), ("charger fault", "Şarj cihazı arızası"),
    ("normal ac", "Şebeke (normal AC) alarmı"), ("bypass ac", "Bypass AC alarmı"),
    ("temperature", "Sıcaklık alarmı"), ("emergency", "Acil durum alarmı"),
]
_RE_WEB_ROW = re.compile(r"<tr[^>]*>\s*<td[^>]*>.*?</td>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>\s*</tr>",
                         re.I | re.S)


def _strip_html(x):
    x = re.sub(r"<[^>]+>", " ", x).replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", x).strip()


def parse_mge_web_alarms(html):
    """ups_propAlarms.htm -> [{'time','text','severity'}]"""
    out = []
    for t, d, sev in _RE_WEB_ROW.findall(html):
        text = _strip_html(d)
        if not text or text.lower() == "alarm description":
            continue
        sv = "kritik" if "critical" in sev.lower() else "uyarı" if "warning" in sev.lower() else ""
        out.append({"time": _strip_html(t), "text": text, "severity": sv})
    return out


def mge_web_alarm_name(text):
    low = text.lower()
    for key, tr in MGE_WEB_ALARMS_TR:
        if key in low:
            return tr
    return text


WEB_ERR = {}      # host -> son web okuma hatasinin kisa aciklamasi (alarm satirinda gosterilir)


EVENT_LOG_HOSTS = set()   # alarm sayfasi bos cikan kartlar (Galaxy PW): dogrudan olay kaydi okunur


def _auth_heads(user, password):
    import base64
    return [{}, {"Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()}]


def _from_event_log(host, timeout, user, password, why):
    """Olay kaydindan suren alarmlar; okunamazsa None (sebep WEB_ERR[host])."""
    log = fetch_mge_event_log(host, timeout, user, password)
    if log is None:
        WEB_ERR[host] = (why + "; " if why else "") + WEB_ERR.get(host, "olay kaydı okunamadı")
        return None
    EVENT_LOG_HOSTS.add(host)
    act = active_from_event_log(log)
    if not act:
        WEB_ERR[host] = "olay kaydında süren alarm bulunamadı"
        return None
    WEB_ERR.pop(host, None)
    return [{"time": a["since"], "text": a["name"], "severity": "", "event_log": True} for a in act]


def fetch_mge_web_alarms(host, timeout=3.0, user="MGEUPS", password="MGEUPS"):
    """Kartin web sayfasindan aktif alarmlari okur (sadece GET). Sayfa yoksa None (sebep WEB_ERR[host]).
    Alarm sayfasi bos/okunamaz ise kartin olay kaydina (pagelogevent.csv) bakilir."""
    import urllib.error
    import urllib.request
    if host in EVENT_LOG_HOSTS:                   # Galaxy PW: bos sayfayi her seferinde beklemeyelim
        return _from_event_log(host, timeout, user, password, "")
    url = "http://%s/ups_propAlarms.htm" % host
    why = ""
    for h in _auth_heads(user, password):
        try:
            req = urllib.request.Request(url, headers=dict(h, **{"User-Agent": "ups-izleme"}))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                html = r.read().decode("latin-1", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                why = "web sayfası parola istiyor"
                continue
            why = "web sayfası HTTP %d" % e.code
            break
        except Exception as e:
            t = "%s %s" % (type(e).__name__, e)
            why = ("web sayfası %d sn içinde cevap vermedi" % timeout) if "timed out" in t or "timeout" in t.lower() \
                else ("web sayfasına bağlanılamadı (%s)" % t[:60])
            break
        if "Alarm Description" not in html and "listline" not in html:
            return _from_event_log(host, timeout, user, password, "web sayfasında alarm tablosu yok")
        WEB_ERR.pop(host, None)
        return parse_mge_web_alarms(html)
    # Alarm sayfasi hic okunamadi: yine de olay kaydini dene (kart alarm aninda yavas olabilir)
    return _from_event_log(host, timeout, user, password, why)


# Galaxy PW gibi kartlarda alarm sayfasi bos gelir; olay kaydi (pagelogevent.csv) okunur ve
# "basladi" olayindan sonra "bitti" olayi gelmemis olanlar o an suren alarm sayilir.
# (baslangic ifadesi, bitis ifadeleri, Turkce ad) - ifadeler kartin Ingilizce olay metninden.
MGE_EVENT_PAIRS = [
    ("utility failure", ("utility restored",), "Şebeke arızası"),
    ("output on battery", ("return on ups",), "Aküde çalışıyor"),
    ("ups off sequence started", ("return on ups", "utility restored"), "Kapanma sırası başladı (sunuculara)"),
    ("ups off sequence in progress", ("return on ups", "utility restored"), "Kapanma sırası sürüyor"),
    ("output on bypass", ("bypass : return on ups", "bypass: return on ups"), "Bypass'ta"),
    ("output not protected", ("output on",), "Çıkış korumasız"),
    ("battery fault", ("battery ok",), "Akü arızası"),
    ("low battery", ("ups return from low battery",), "Akü düşük"),
    ("ups battery entering minimum condition", ("ups battery exiting from minimum condition",), "Akü minimum seviyede"),
    ("ups overload", ("ups return to normal load",), "Aşırı yük"),
    ("ups over temperature", ("ups return to normal temperature",), "Aşırı sıcaklık"),
    ("ups battery charger is not active", ("ups battery charger is active",), "Şarj cihazı çalışmıyor"),
    ("ups communication failed", ("ups communication restored",), "UPS ile kart arasında iletişim yok"),
]


def parse_mge_event_csv(text):
    """pagelogevent.csv -> (kartin saati 'YYYY/MM/DD HH:MM:SS' ya da '', [(zaman, olay)])"""
    lines = [l.strip() for l in text.splitlines()]
    now = lines[0] if lines and re.match(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d$", lines[0]) else ""
    rows = []
    for l in lines:
        m = re.match(r"^(\d{4}/\d\d/\d\d),\s*(\d\d:\d\d:\d\d)\s*,\s*(.+)$", l)
        if m:
            rows.append(("%s %s" % (m.group(1), m.group(2)), m.group(3).strip()))
    return now, rows


def active_from_event_log(text, hours=24):
    """Olay kaydindan su an suren alarmlar (en yenisi once). Kartin kendi saatine gore son 'hours' saat."""
    now, rows = parse_mge_event_csv(text)
    if not rows:
        return []
    try:
        ref = time.mktime(time.strptime(now or max(r[0] for r in rows), "%Y/%m/%d %H:%M:%S"))
    except ValueError:
        return []
    active = {}
    for t, ev in rows:                       # kayit kronolojik; ayni saniyedekiler de sirayla
        low = ev.lower()
        for start, ends, name in MGE_EVENT_PAIRS:
            if low == start:
                active[name] = t
            elif low in ends:                # tam eslesme: "Output on" bitisi "Output on battery" ile karismasin
                active.pop(name, None)
    out = []
    for name, t in sorted(active.items(), key=lambda x: x[1], reverse=True):
        try:
            age = ref - time.mktime(time.strptime(t, "%Y/%m/%d %H:%M:%S"))
        except ValueError:
            continue
        if age <= hours * 3600:
            out.append({"source": "Olay kaydı", "name": name, "since": t.replace("/", "-") + " (kart saati)",
                        "oid": "eventlog"})
    return out


def fetch_mge_event_log(host, timeout=6.0, user="MGEUPS", password="MGEUPS"):
    """Kartin olay kaydini CSV olarak indirir (sadece GET; parola isterse kartin varsayilan
    web hesabiyla bir kez daha dener). Olmazsa None (sebep WEB_ERR[host])."""
    import urllib.error
    import urllib.request
    for h in _auth_heads(user, password):
        try:
            req = urllib.request.Request("http://%s/pagelogevent.csv" % host, headers=dict(h, **{"User-Agent": "ups-izleme"}))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read(400000).decode("latin-1", "replace")
        except urllib.error.HTTPError as e:
            WEB_ERR[host] = "olay kaydı HTTP %d" % e.code
            if e.code == 401:
                continue
            return None
        except Exception as e:
            WEB_ERR[host] = "olay kaydı okunamadı (%s)" % ("%s %s" % (type(e).__name__, e))[:60]
            return None
        if "Description" in text[:200]:
            return text
        WEB_ERR[host] = "olay kaydı beklenen biçimde değil"
        return None
    return None


def _web_alarm_items(rows):
    """Ayni alarm birden cok kez listelenirse tek satir + adet."""
    agg = {}
    for r in rows:
        name = r["text"] if r.get("event_log") else mge_web_alarm_name(r["text"])
        a = agg.setdefault(name, {"source": "Web", "name": name, "since": "", "oid": "web", "count": 0,
                                  "severity": r["severity"], "original": r["text"]})
        a["count"] += 1
        if r["severity"] == "kritik":
            a["severity"] = "kritik"
        y = r["time"][:4]
        if y.isdigit() and int(y) >= 2000 and not a["since"]:
            a["since"] = r["time"]
    out = []
    for a in sorted(agg.values(), key=lambda a: a["severity"] != "kritik"):
        if a["count"] > 1:
            a["name"] += " (×%d)" % a["count"]
        if a["severity"] == "kritik":
            a["name"] += " · kritik"
        out.append(a)
    return out


def read_alarms(client):
    """UPS'in su an aktif alarmlarini okur. [{kaynak, ad, sure, oid}] doner."""
    out = []
    try:
        uptime = client.get(["1.3.6.1.2.1.1.3.0"]).get("1.3.6.1.2.1.1.3.0")
    except SnmpError:
        uptime = None
    # 1) Standart UPS-MIB alarm tablosu
    root = "1.3.6.1.2.1.33.1.6.2.1"
    try:
        rows = client.walk(root, 500)
    except SnmpError:
        rows = []
    try:
        present = client.get(["1.3.6.1.2.1.33.1.6.1.0"]).get("1.3.6.1.2.1.33.1.6.1.0")
    except SnmpError:
        present = None
    descr, times = {}, {}
    for oid, val in rows:
        rel = oid[len(root) + 1:].split(".")     # <sutun>.<satir>  (bazi MGE kartlari: <sutun>.<satir>.0)
        if len(rel) < 2:
            continue
        col, idx = rel[0], ".".join(x for x in rel[1:2])
        if col == "2":
            descr[idx] = str(val)
        elif col == "3":
            times[idx] = val
    named_idx = set(descr)
    for idx, d in descr.items():
        name = d
        if d.startswith("1.3.6.1.2.1.33.1.6.3."):
            try:
                name = UPS_MIB_ALARMS.get(int(d.split(".")[-1]), d)
            except ValueError:
                pass
        out.append({"source": "UPS-MIB", "name": name, "since": _ago(uptime, times.get(idx)) if uptime else "",
                    "oid": d})
    web_items = None
    if isinstance(present, int) and present > len(descr):
        # Kart alarm sayisini veriyor ama tabloyu GETNEXT ile vermiyor: yedek yollari dene.
        # Ise yaramadigi gorulen SNMP yollari 20 okumada bir tekrar denenir.
        n = getattr(client, "_fb_calls", 0)
        client._fb_calls = n + 1
        if not getattr(client, "_fb_useless", False) or n % 20 == 0:
            before = len(descr)
            _alarm_fallback(client, present, descr, times)
            client._fb_useless = len(descr) == before
        web_port = getattr(client, "web_port", 80 if client.port == 161 else None)
        last_fail = getattr(client, "_no_web_at", None)
        fails = getattr(client, "_web_fails", 0)
        # Kart alarm aninda yavas cevap verebilir: ilk 5 hatada her seferinde yeniden dene, sonra 5 okumada bir.
        if present > len(descr) and web_port and (last_fail is None or fails < 5 or n - last_fail >= 5):
            web_host = "%s:%d" % (client.host, web_port) if web_port != 80 else client.host
            rows_web = fetch_mge_web_alarms(web_host, timeout=6.0)
            if rows_web is None:
                client._no_web_at = n
                client._web_fails = fails + 1
                client._web_err = WEB_ERR.get(web_host, "")
            else:
                client._web_fails = 0
                client._web_err = ""
                web_items = _web_alarm_items(rows_web)
    for idx, d in descr.items():
        if idx in named_idx:
            continue
        name = d
        if d.startswith("1.3.6.1.2.1.33.1.6.3."):
            try:
                name = UPS_MIB_ALARMS.get(int(d.split(".")[-1]), d)
            except ValueError:
                pass
        out.append({"source": "UPS-MIB", "name": name, "since": _ago(uptime, times.get(idx)) if uptime else "",
                    "oid": d})
    # APC PowerNet durum bitleri (kart PowerNet MIB veriyorsa)
    out.extend(_apc_state_alarms(client))
    if web_items is not None:
        out = [a for a in out if a["source"] != "UPS-MIB"] + web_items     # web listesi kartin tam listesi
    elif isinstance(present, int) and present > len(descr):
        out.append({"source": "UPS-MIB", "name": "%d alarm bildiriliyor%s" % (
            present, "" if not descr else " (%d tanesinin adı okunabildi)" % len(descr)) +
            " — adlar karttan okunamadı" + (" (%s)" % client._web_err if getattr(client, "_web_err", "") else "") +
            ". Döküm için: python3 galaxy7000.py alarm-dump " + str(client.host),
            "since": "", "oid": "1.3.6.1.2.1.33.1.6.1.0", "unnamed": True})
    # 2) MGE durum bayraklari
    try:
        flags = client.get(list(MGE_FLAGS) + ["1.3.6.1.4.1.705.1.6.4.0"])
    except SnmpError:
        flags = {}
    for oid, name in MGE_FLAGS.items():
        if str(flags.get(oid)) == "1":
            out.append({"source": "MGE", "name": name, "since": "", "oid": oid})
    cause = str(flags.get("1.3.6.1.4.1.705.1.6.4.0", ""))
    if cause in MGE_FAIL_CAUSE:
        out.append({"source": "MGE", "name": "Son giriş arızası: " + MGE_FAIL_CAUSE[cause], "since": "",
                    "oid": "1.3.6.1.4.1.705.1.6.4.0"})
    # ayni adi iki kaynaktan gelirse tekle
    seen, uniq = set(), []
    for a in out:
        k = a["name"].lower()
        if k not in seen:
            seen.add(k)
            uniq.append(a)
    return uniq


DUMP_BRANCHES = [
    ("UPS-MIB alarm", "1.3.6.1.2.1.33.1.6"),
    ("UPS-MIB tamamı", "1.3.6.1.2.1.33"),
    ("MGE", "1.3.6.1.4.1.705"),
    ("APC PowerNet UPS", "1.3.6.1.4.1.318.1.1.1"),
    ("Liebert/Vertiv", "1.3.6.1.4.1.476"),
]
ALARM_WORDS = re.compile(r"alarm|fault|fail|arıza|ariza|defaut|défaut|warning|uyarı|trouble|abnormal", re.I)


def alarm_dump(host, community="public", port=161, timeout=2.0, log=print):
    """Karttaki alarm ile ilgili butun dallari v1 ve v2c ile doker. {'v1': {oid: deger}, 'v2c': {...}, 'notes': [...]}"""
    res = {"host": host, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "notes": []}
    for ver in ("1", "2c"):
        c = SnmpClient(host, community, ver, port, timeout, 1)
        vals = {}
        try:
            try:
                ident = c.get(["1.3.6.1.2.1.1.1.0", "1.3.6.1.2.1.1.2.0", "1.3.6.1.2.1.33.1.6.1.0"])
            except SnmpError as e:
                res["notes"].append("v%s: cevap yok (%s)" % (ver, e))
                continue
            vals.update(ident)
            done = set()
            for name, root in DUMP_BRANCHES:
                if any(root.startswith(d + ".") or root == d for d in done):
                    continue
                try:
                    rows = c.walk(root, 6000)
                except SnmpError:
                    rows = []
                log("  v%-3s %-18s %5d satır" % (ver, name, len(rows)))
                for o, v in rows:
                    vals[o] = v
                if name != "UPS-MIB alarm":
                    done.add(root)
            # alarm tablosunu dogrudan GET ile de sor
            oids = ["%s.%d.%d" % (ALARM_ROW, col, i) for col in (2, 3) for i in range(1, 65)]
            try:
                got = c.get(oids)
            except SnmpError:
                got = {}
            log("  v%-3s %-18s %5d değer" % (ver, "alarm tablosu GET", len(got)))
            vals.update(got)
        finally:
            c.close()
        res["v" + ver] = {o: (v if isinstance(v, (int, str)) or v is None else str(v)) for o, v in vals.items()}
    return res


def summarize_dump(res):
    lines = []
    for ver in ("v1", "v2c"):
        vals = res.get(ver)
        if not vals:
            continue
        lines.append("== %s ==" % ver)
        lines.append("  sysObjectID      : %s" % vals.get("1.3.6.1.2.1.1.2.0"))
        lines.append("  upsAlarmsPresent : %s" % vals.get("1.3.6.1.2.1.33.1.6.1.0"))
        rows = [(o, v) for o, v in vals.items() if o.startswith(ALARM_ROW + ".2.")]
        lines.append("  alarm tablosu    : %d satır" % len(rows))
        for o, v in sorted(rows):
            nm = v
            if isinstance(v, str) and v.startswith("1.3.6.1.2.1.33.1.6.3."):
                try:
                    nm = "%s (%s)" % (UPS_MIB_ALARMS.get(int(v.split(".")[-1]), v), v)
                except ValueError:
                    pass
            lines.append("     %s = %s" % (o, nm))
        flags = [(o, MGE_FLAGS[o]) for o in MGE_FLAGS if str(vals.get(o)) == "1"]
        if flags:
            lines.append("  MGE bayrakları   : " + ", ".join(n for _, n in flags))
        texts = [(o, v) for o, v in sorted(vals.items()) if isinstance(v, str) and ALARM_WORDS.search(v)]
        if texts:
            lines.append("  alarm kelimesi geçen metinler:")
            for o, v in texts[:60]:
                lines.append("     %s = %s" % (o, v))
    lines += ["  not: " + n for n in res.get("notes", [])]
    return "\n".join(lines)


def diff_dumps(a, b):
    """Iki dokum arasinda degisen OID'ler. Alarm oldugunda/kalktiginda hangi OID'nin oynadigini bulmak icin."""
    out = []
    for ver in ("v1", "v2c"):
        x, y = a.get(ver) or {}, b.get(ver) or {}
        for o in sorted(set(x) | set(y), key=lambda s: [int(p) if p.isdigit() else 0 for p in s.split(".")]):
            if o == "1.3.6.1.2.1.1.3.0":
                continue
            if x.get(o) != y.get(o):
                out.append("%-4s %-45s %s  ->  %s" % (ver, o, x.get(o, "(yok)"), y.get(o, "(yok)")))
    return out


def cmd_alarm_dump(a):
    if a.diff:
        with open(a.diff[0], encoding="utf-8") as f:
            x = json.load(f)
        with open(a.diff[1], encoding="utf-8") as f:
            y = json.load(f)
        d = diff_dumps(x, y)
        print("\n".join(d) if d else "Fark yok.")
        print("\n%d OID değişmiş." % len(d))
        return
    if not a.host:
        sys.exit("IP adresi gerekli: python3 galaxy7000.py alarm-dump 10.50.12.5")
    print("%s dökülüyor (v1 ve v2c)..." % a.host)
    res = alarm_dump(a.host, a.community, a.snmp_port, a.timeout)
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kayitlar")
    os.makedirs(out_dir, exist_ok=True)
    path = a.save or os.path.join(out_dir, "alarm_dokum_%s_%s.json" % (a.host, time.strftime("%Y%m%d_%H%M%S")))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(summarize_dump(res))
    print("\nKaydedildi: %s" % path)
    print("Alarm kalkınca ya da yeni alarm gelince tekrar dökün, sonra karşılaştırın:\n"
          "  python3 galaxy7000.py alarm-dump --diff ESKI.json YENI.json")


def cmd_alarms(a):
    c = _client(a)
    al = read_alarms(c)
    if not al:
        print("Aktif alarm yok (ya da kart alarm listesini SNMP ile vermiyor).")
        return
    print("Aktif alarmlar (%d):" % len(al))
    for x in al:
        print("  - %-34s %-12s %s" % (x["name"], x["since"] and ("%s'dir" % x["since"]) or "", x["source"]))


# ============================================================================
#  Pasif dinleme: kartin mevcut IP'sini kablodan gecen paketlerden bul
# ============================================================================

OUI_NAMES = {"00:06:23": "MGE", "00:c0:b7": "APC", "28:29:86": "APC", "00:09:f5": "Vertiv/Emerson",
             "00:0a:5c": "Carel (pCOWeb, CRAH/chiller)"}
_RE_MACS = re.compile(r"^\S+\s+([0-9a-f]{2}(?::[0-9a-f]{2}){5}) > ([0-9a-f]{2}(?::[0-9a-f]{2}){5})", re.I)
_RE_WHOHAS = re.compile(r"who-has (\d+\.\d+\.\d+\.\d+)(?: \(\S+\))? tell (\d+\.\d+\.\d+\.\d+)")
_RE_ISAT = re.compile(r"Reply (\d+\.\d+\.\d+\.\d+) is-at")
_RE_IPV4 = re.compile(r"ethertype IPv4 \(0x0800\), length \d+: (\d+\.\d+\.\d+\.\d+)(?:\.\d+)? > (\d+\.\d+\.\d+\.\d+)")


def own_mac(iface):
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["ifconfig", iface], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"ether ([0-9a-f:]{17})", out)
            return m.group(1).lower() if m else ""
        with open("/sys/class/net/%s/address" % iface) as f:
            return f.read().strip().lower()
    except Exception:
        return ""


def own_ips(iface):
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["ifconfig", iface], capture_output=True, text=True, timeout=5).stdout
        else:
            out = subprocess.run(["ip", "-4", "addr", "show", "dev", iface], capture_output=True, text=True, timeout=5).stdout
        return set(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out))
    except Exception:
        return set()


def _usable_ip(ip):
    return ip and ip != "0.0.0.0" and not ip.startswith("255.") and not ip.startswith("224.") \
        and not ip.endswith(".255")


class LinkWatcher:
    """tcpdump satirlarindan cihazlari (MAC -> IP, DHCP modu, ARP hedefleri) cikarir."""

    def __init__(self, my_mac="", my_ips=()):
        self.my_mac = (my_mac or "").lower()
        self.my_ips = set(my_ips)
        self.devices = {}

    def _dev(self, mac):
        d = self.devices.get(mac)
        if d is None:
            d = {"mac": mac, "vendor": OUI_NAMES.get(mac[:8], ""), "ips": [], "dhcp": False,
                 "asks_for": [], "packets": 0, "first": time.time(), "last": time.time()}
            self.devices[mac] = d
        d["packets"] += 1
        d["last"] = time.time()
        return d

    def feed(self, line):
        m = _RE_MACS.search(line)
        if not m:
            return None
        src = m.group(1).lower()
        if src == self.my_mac:
            return None
        d = self._dev(src)
        new = None
        w = _RE_WHOHAS.search(line)
        if w:
            target, sender = w.group(1), w.group(2)
            if _usable_ip(sender) and sender not in d["ips"]:
                d["ips"].append(sender)
                new = sender
            if target != sender and target not in d["asks_for"]:
                d["asks_for"].append(target)
        a = _RE_ISAT.search(line)
        if a and _usable_ip(a.group(1)) and a.group(1) not in d["ips"]:
            d["ips"].append(a.group(1))
            new = a.group(1)
        if "BOOTP/DHCP" in line and "Request" in line:
            d["dhcp"] = True
        v = _RE_IPV4.search(line)
        if v:
            ip = v.group(1)
            if _usable_ip(ip) and ip not in d["ips"]:
                d["ips"].append(ip)
                new = ip
        return new


def suggest_pc_ip(card_ip, avoid=()):
    """Kartla ayni aga girmek icin bilgisayara (IP, maske) oner."""
    if card_ip.startswith("172.17.") or card_ip.startswith("169.254."):
        mask = "255.255.0.0"
    else:
        mask = "255.255.255.0"
    a, b, c, d = [int(x) for x in card_ip.split(".")]
    used = set(avoid) | {card_ip}
    for cand in [d + 1, d - 1, d + 2, d - 2, 250, 251, 252, 253, 10, 11]:
        if 1 <= cand <= 254:
            ip = "%d.%d.%d.%d" % (a, b, c, cand)
            if ip not in used:
                return ip, mask
    return "%d.%d.%d.200" % (a, b, c), mask


def summarize_devices(watcher):
    out = []
    for d in sorted(watcher.devices.values(), key=lambda x: x["first"]):
        if watcher.my_ips and set(d["ips"]) & watcher.my_ips:
            continue                                   # bilgisayarin kendisi
        card_ips = [ip for ip in d["ips"]]
        item = dict(d)
        item["state"] = ("ip" if card_ips else ("dhcp" if d["dhcp"] else "sessiz"))
        if card_ips:
            item["card_ip"] = card_ips[-1]
            item["pc_ip"], item["pc_mask"] = suggest_pc_ip(card_ips[-1], d["asks_for"])
            if d["asks_for"]:
                item["gateway_guess"] = d["asks_for"][0]
        out.append(item)
    return out


def poke_broadcast(iface, community="public"):
    """Arayuzden 255.255.255.255'e SNMP (v1+v2c) ve BACnet Who-Is yollar (sadece okuma sorulari).
    IP'si bilinmeyen, sessiz duran bir kart cevap vermeye calisirken kendi IP'siyle ARP sorar;
    dinleme o paketi yakalar. Kartin ayarina dokunmaz."""
    sent = 0
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        _bind_to_iface(sock, iface)
    except OSError:
        return 0
    pkts = [(_build_request(v, community, 0xA0, random.randint(1, 0x7FFFFFFF), ["1.3.6.1.2.1.1.1.0"]), 161)
            for v in (0, 1)]
    pkts.append((b"\x81\x0b\x00\x0c\x01\x20\xff\xff\x00\xff\x10\x08", 47808))   # BVLC + NPDU yayin + Who-Is
    for data, port in pkts:
        try:
            sock.sendto(data, ("255.255.255.255", port))
            sent += 1
        except OSError:
            pass
    sock.close()
    return sent


def listen_link(iface, seconds=120, log=print, stop=None, on_update=None, cmd=None, poke=False):
    """tcpdump ile arayuzu dinler. (watcher) doner. root/yonetici gerekir (macOS/Linux)."""
    if os.name == "nt":
        raise RuntimeError("Windows'ta pasif dinleme icin Wireshark (Npcap) gerekir. Bunun yerine "
                           "DHCP bolumunu baslatin: DHCP bekleyen kartlar orada gorunur.")
    cmd = cmd or ["tcpdump", "-l", "-n", "-e", "-i", iface]
    watcher = LinkWatcher(own_mac(iface), own_ips(iface))
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    except FileNotFoundError:
        raise RuntimeError("tcpdump bulunamadi.")
    import select
    end = time.time() + seconds
    log("%s dinleniyor (%d sn). Simdi kartin Ethernet kablosunu cikarip yeniden takin." % (iface, seconds))
    next_poke = time.time() + 1.0
    if poke:
        log("Her 5 sn'de bir SNMP ve BACnet yayın sorusu gönderilecek (sessiz kartı konuşturmak için).")
    try:
        while time.time() < end and not (stop and stop.is_set()):
            if poke and time.time() >= next_poke:
                poke_broadcast(iface)
                next_poke = time.time() + 5.0
            if proc.poll() is not None:
                err = proc.stderr.read()
                if "ermission" in err or "Operation not permitted" in err:
                    raise RuntimeError("tcpdump icin yonetici yetkisi gerekli (sudo).")
                if proc.returncode not in (0, None) and not watcher.devices:
                    raise RuntimeError("tcpdump calismadi: %s" % err.strip()[:300])
                break
            r, _, _ = select.select([proc.stdout], [], [], 0.5)
            if not r:
                continue
            line = proc.stdout.readline()
            if not line:
                continue
            before = len(watcher.devices)
            new_ip = watcher.feed(line)
            if len(watcher.devices) != before:
                mac = list(watcher.devices)[-1]
                v = watcher.devices[mac]["vendor"]
                log("Cihaz goruldu: %s%s" % (mac, " (%s)" % v if v else ""))
            if new_ip:
                log("IP bulundu: %s" % new_ip)
            if on_update:
                on_update(watcher)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    return watcher


def cmd_listen(a):
    ips = own_ips(a.iface)
    try:
        st = subprocess.run(["ifconfig", a.iface], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"status: (\w+)", st)
        if m:
            print("%s durumu: %s, IP: %s" % (a.iface, m.group(1), ", ".join(sorted(ips)) or "yok"))
            if m.group(1) != "active":
                print("  Uyari: arayuzde link yok. Dogru arayuz mu? (networksetup -listallhardwareports)")
    except Exception:
        pass
    try:
        w = listen_link(a.iface, a.seconds, poke=not a.sessiz)
    except RuntimeError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        return
    items = summarize_devices(w)
    if not items:
        print("\nHic cihaz gorulmedi. Kablo dogru porta takili mi, link isigi yaniyor mu?\n"
              "Kart link veriyor ama hic paket gondermiyorsa: SNMP/BACnet kapali ve statik IP'li bir kart olabilir.\n"
              "Carel pCOWeb icin son yol: karttaki dugmeyle fabrika IP'si 172.16.0.1 (kontrolor yeniden baslar).")
        return
    print()
    for d in items:
        print("%s  %s" % (d["mac"], d["vendor"] or ""))
        if d["state"] == "ip":
            print("   Kartin IP'si: %s   ->  bilgisayara verin: %s / %s" % (d["card_ip"], d["pc_ip"], d["pc_mask"]))
        elif d["state"] == "dhcp":
            print("   Kart DHCP bekliyor (kayitli IP yok). 'dhcp' komutuyla gecici IP verin.")
        else:
            print("   IPv4 trafigi gorulmedi. Kabloyu cikarip takarak tekrar dinleyin.")


# ============================================================================
#  Komutlar: find / info / walk
# ============================================================================

def identify(ip, comm, ver, port=161):
    try:
        c = SnmpClient(ip, comm, ver, port, 1.5, 1)
        oid = c.get([SYS_OBJECT_ID]).get(SYS_OBJECT_ID, "")
        c.close()
        return vendor_of(oid)
    except Exception:
        return ""


def cmd_find(a):
    hosts = []
    if a.subnet:
        net = ipaddress.ip_network(a.subnet, strict=False)
        if net.num_addresses > 4096:
            sys.exit("Subnet cok buyuk (en fazla /20).")
        hosts += list(net.hosts())
    hosts += a.ip or []
    if not hosts:
        hosts = list(DEFAULT_CANDIDATES)
        print("IP verilmedi; varsayilan adresler deneniyor: %s" % ", ".join(hosts))
        print("  MGE Galaxy: PC'ye 172.17.16.1/16  |  Vertiv Unity: PC'ye 169.254.24.1/16 verin\n")
    found = {}
    for comm in a.community:
        for ver in ("1", "2c"):
            r = snmp_sweep(hosts, comm, ver, port=a.snmp_port)
            for ip, d in r.items():
                found.setdefault(ip, (comm, ver, d))
        if found:
            break
    if not found:
        print("SNMP cevabi gelmedi.")
        print("- PC IP'si kartla ayni subnet'te mi?  - Community dogru mu? (--community public private ...)")
        print("- Kartta SNMP acik mi?  - Kart DHCP bekliyor olabilir: 'dhcp' komutunu deneyin.")
        return
    for ip, (comm, ver, d) in sorted(found.items()):
        vendor = identify(ip, comm, ver, a.snmp_port)
        print("BULUNDU  %-15s  community=%s  v%s  %s\n         %s" % (ip, comm, ver, vendor, d))


def _client(a):
    return SnmpClient(a.host, a.community, a.version, a.snmp_port, a.timeout)


def cmd_info(a):
    c = _client(a)
    print("--- Sistem (MIB-II) ---")
    sysoids = {"1.3.6.1.2.1.1.1.0": "sysDescr", "1.3.6.1.2.1.1.3.0": "sysUpTime",
               "1.3.6.1.2.1.1.5.0": "sysName", "1.3.6.1.2.1.1.6.0": "sysLocation",
               "1.3.6.1.2.1.1.2.0": "sysObjectID"}
    for o, v in c.get(list(sysoids)).items():
        print("  %-12s %s" % (sysoids[o], v))
    print("\n--- MGE kimlik dali (1.3.6.1.4.1.705.1.1) ---")
    rows = c.walk("1.3.6.1.4.1.705.1.1")
    for o, v in rows:
        print("  %-32s %s" % (o, v))
    if not rows:
        print("  (cevap yok)")
    print("\n--- Standart UPS-MIB kimlik (1.3.6.1.2.1.33.1.1) ---")
    rows = c.walk("1.3.6.1.2.1.33.1.1")
    for o, v in rows:
        print("  %-32s %s" % (o, v))
    if not rows:
        print("  (desteklenmiyor)")


def cmd_walk(a):
    c = _client(a)
    rows = c.walk(a.oid, a.max)
    lines = ["%s = %s" % (o, v) for o, v in rows]
    print("\n".join(lines))
    print("\n%d satir." % len(rows))
    if a.save:
        with open(a.save, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print("Kaydedildi: %s" % a.save)


# ============================================================================
#  Komut: watch
# ============================================================================

RED, GRN, DIM, BOLD, RST = "\033[31m", "\033[32m", "\033[2m", "\033[1m", "\033[0m"


def cmd_watch(a):
    c = _client(a)
    path, why = resolve_profile(c, a.profile)
    prof = load_profile(path)
    if why:
        print("Profil: %s - %s" % (prof.get("name", ""), why))
        time.sleep(1)
    unsupported = set()
    csv_f = None
    csv_keys = None
    try:
        while True:
            t0 = time.time()
            try:
                rows = poll(c, prof, unsupported)
                err = None
            except SnmpError as e:
                rows, err = [], str(e)
            if csv_f is None and a.csv and rows:
                new = not os.path.exists(a.csv)
                csv_f = open(a.csv, "a", encoding="utf-8", newline="")
                csv_keys = [r["key"] for r in rows if isinstance(r["value"], (int, float))]
                if new:
                    csv_f.write("zaman;" + ";".join(csv_keys) + "\n")
            if csv_f and rows:
                d = {r["key"]: r["value"] for r in rows}
                csv_f.write(datetime.now().isoformat(timespec="seconds") + ";" +
                            ";".join("" if d.get(k) is None else str(d.get(k)) for k in csv_keys) + "\n")
                csv_f.flush()
            if not a.once:
                sys.stdout.write("\033[2J\033[H")
            print("%s%s  %s%s   %s   her %ss" % (BOLD, prof.get("name", "UPS"), a.host, RST,
                  datetime.now().strftime("%H:%M:%S"), a.interval))
            if err:
                print(RED + "ILETISIM YOK: " + err + RST)
            group = None
            for r in rows:
                if r["group"] != group:
                    group = r["group"]
                    print("\n%s%s%s" % (BOLD, group, RST))
                color = RED if r["alarm"] else ""
                print("  %-28s %s%s%s" % (r["label"], color, r["text"], RST if color else ""))
            if unsupported and a.verbose:
                print("\n%sDesteklenmeyen OID: %d%s" % (DIM, len(unsupported), RST))
            if a.once:
                break
            time.sleep(max(0.5, a.interval - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        if csv_f:
            csv_f.close()


# ============================================================================
#  Komut: serve (kucuk web paneli)
# ============================================================================

PAGE = r"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>UPS izleme</title>
<style>
:root{--bg:#0f1216;--card:#171c22;--line:#262d36;--txt:#e6e9ee;--dim:#8a94a3;--ok:#3fb950;--bad:#f85149}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.4 system-ui,Segoe UI,sans-serif}
header{display:flex;gap:16px;align-items:center;padding:14px 20px;border-bottom:1px solid var(--line)}
h1{font-size:16px;margin:0}#st{font-size:12px;color:var(--dim)}.dot{width:10px;height:10px;border-radius:50%;background:var(--dim)}
.dot.ok{background:var(--ok)}.dot.bad{background:var(--bad)}
#kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;padding:16px 20px 0}
.k{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.k .l{color:var(--dim);font-size:12px}.k .v{font-size:24px;font-weight:600;margin-top:4px}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;padding:16px 20px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
section h2{font-size:13px;margin:0 0 8px;color:var(--dim);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.r{display:flex;justify-content:space-between;padding:4px 0;border-top:1px solid var(--line)}.r:first-of-type{border:0}
.r span:last-child{font-variant-numeric:tabular-nums}.alarm{color:var(--bad);font-weight:600}
</style></head><body>
<header><div class="dot" id="dot"></div><h1>UPS &middot; __HOST__</h1><div id="st">bekleniyor...</div></header>
<div id="kpi"></div><main id="m"></main>
<script>
const KPI=__KPI__;
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function tick(){
 try{
  const r=await fetch('/api/latest',{cache:'no-store'});const d=await r.json();
  document.getElementById('dot').className='dot '+(d.ok?'ok':'bad');
  document.getElementById('st').textContent=(d.ok?'baglı':'ILETISIM YOK: '+(d.error||''))+' · son okuma '+(d.time||'-');
  const by={};d.rows.forEach(x=>{(by[x.group]=by[x.group]||[]).push(x)});
  document.getElementById('kpi').innerHTML=KPI.map(k=>{const x=d.rows.find(r=>r.key===k);
   return x?`<div class="k"><div class="l">${esc(x.label)}</div><div class="v ${x.alarm?'alarm':''}">${esc(x.text)}</div></div>`:''}).join('');
  document.getElementById('m').innerHTML=Object.keys(by).map(g=>`<section><h2>${esc(g)}</h2>`+
   by[g].map(x=>`<div class="r"><span>${esc(x.label)}</span><span class="${x.alarm?'alarm':''}">${esc(x.text)}</span></div>`).join('')+'</section>').join('');
 }catch(e){document.getElementById('dot').className='dot bad';document.getElementById('st').textContent='panel sunucusuna ulasilamiyor'}
}
tick();setInterval(tick,2000);
</script></body></html>"""


def cmd_serve(a):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    c0 = _client(a)
    path, why = resolve_profile(c0, a.profile)
    c0.close()
    prof = load_profile(path)
    print("Profil: %s%s" % (prof.get("name", ""), " - " + why if why else ""))
    state = {"ok": False, "error": "henuz okunmadi", "time": None, "rows": []}
    lock = threading.Lock()

    def poller():
        c = _client(a)
        unsupported = set()
        while True:
            try:
                rows = poll(c, prof, unsupported)
                with lock:
                    state.update(ok=True, error=None, rows=rows,
                                 time=datetime.now().strftime("%H:%M:%S"))
            except SnmpError as e:
                with lock:
                    state.update(ok=False, error=str(e))
            time.sleep(a.interval)

    threading.Thread(target=poller, daemon=True).start()
    page = (PAGE.replace("__HOST__", a.host)
                .replace("__KPI__", json.dumps(prof.get("kpi", []))))

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/latest"):
                with lock:
                    body = json.dumps(state, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", page.encode("utf-8"))
            else:
                self._send(404, "text/plain", b"not found")

    srv = ThreadingHTTPServer((a.bind, a.http_port), H)
    print("Panel: http://%s:%d   (UPS %s, her %ss)   Cikis: Ctrl+C" %
          ("localhost" if a.bind in ("127.0.0.1", "0.0.0.0") else a.bind, a.http_port, a.host, a.interval))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ============================================================================
#  Arguman ayristirma
# ============================================================================

def main(argv=None):
    p = argparse.ArgumentParser(description="MGE/APC Galaxy 7000 dogrudan baglanti araci")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("pc-ip", help="PC ag kartina statik IP")
    s.add_argument("--ip", default="192.168.10.1")
    s.add_argument("--mask", default="255.255.255.0")
    s.add_argument("--iface", help="Windows: 'Ethernet'; macOS: servis adi, ornek 'USB 10/100/1000 LAN'; Linux: 'eth0'")
    s.add_argument("--apply", action="store_true", help="Komutu calistir (yonetici gerekir)")
    s.set_defaults(fn=cmd_pc_ip)

    s = sub.add_parser("serial", help="RS232 konsoldan IP oku/ayarla")
    s.add_argument("--port", help="Windows: COM3; macOS: /dev/cu.usbserial-XXXX; Linux: /dev/ttyUSB0")
    s.add_argument("--list", action="store_true", help="Seri portlari listele")
    s.add_argument("--ip", help="Verilecek statik IP (verilmezse sadece okur)")
    s.add_argument("--mask", default="255.255.255.0")
    s.add_argument("--gw", default="0.0.0.0")
    s.add_argument("--factory", action="store_true", help="Fabrika ayarlarina don (menu 4)")
    s.add_argument("--terminal", action="store_true", help="Elle kullanmak icin basit terminal")
    s.add_argument("--yes", action="store_true", help="Onay sormadan uygula")
    s.set_defaults(fn=cmd_serial)

    s = sub.add_parser("dhcp", help="Mini DHCP/BOOTP sunucusu")
    s.add_argument("--server-ip", default="192.168.10.1", help="PC'nin IP'si")
    s.add_argument("--offer-ip", default="192.168.10.2", help="Karta verilecek IP")
    s.add_argument("--mask", default="255.255.255.0")
    s.add_argument("--iface", help="macOS/Linux: Ethernet arayuzunun BSD/kernel adi (ornek en7, eth0)")
    s.set_defaults(fn=cmd_dhcp)

    s = sub.add_parser("listen", help="Kablodan gecen paketlerle kartin mevcut IP'sini bul (sudo)")
    s.add_argument("--iface", required=True, help="macOS: en7 gibi, Linux: eth0 gibi")
    s.add_argument("--seconds", type=int, default=120)
    s.add_argument("--sessiz", action="store_true", help="Yayin sorusu gonderme, sadece dinle")
    s.set_defaults(fn=cmd_listen)

    s = sub.add_parser("find", help="Karti SNMP ile bul")
    s.add_argument("--ip", nargs="*", help="Denenecek IP'ler")
    s.add_argument("--subnet", help="Taranacak ag, ornek 192.168.10.0/24")
    s.add_argument("--community", nargs="+", default=["public"])
    s.add_argument("--snmp-port", type=int, default=161)
    s.set_defaults(fn=cmd_find)

    def snmp_args(sp):
        sp.add_argument("host", help="Kartin IP adresi")
        sp.add_argument("--community", default="public")
        sp.add_argument("--version", default="1", choices=["1", "2c"],
                        help="Kart SNMPv1 destekliyor (varsayilan 1)")
        sp.add_argument("--snmp-port", type=int, default=161)
        sp.add_argument("--timeout", type=float, default=2.0)

    s = sub.add_parser("info", help="Kimlik bilgileri")
    snmp_args(s)
    s.set_defaults(fn=cmd_info)

    s = sub.add_parser("alarms", help="UPS'in aktif alarmlarini adlariyla goster")
    snmp_args(s)
    s.set_defaults(fn=cmd_alarms)

    s = sub.add_parser("alarm-dump", help="Alarmla ilgili tum SNMP dallarini v1+v2c ile dok (adlari okunamayan alarmlar icin)")
    s.add_argument("host", nargs="?")
    s.add_argument("--community", default="public")
    s.add_argument("--snmp-port", type=int, default=161)
    s.add_argument("--timeout", type=float, default=2.0)
    s.add_argument("--save", help="JSON dosya yolu (varsayilan kayitlar/alarm_dokum_IP_zaman.json)")
    s.add_argument("--diff", nargs=2, metavar=("ESKI", "YENI"), help="Iki dokumu karsilastir")
    s.set_defaults(fn=cmd_alarm_dump)

    s = sub.add_parser("walk", help="OID dalini oku")
    snmp_args(s)
    s.add_argument("--oid", default="1.3.6.1.4.1.705.1", help="Varsayilan: MGE UPS dali")
    s.add_argument("--max", type=int, default=5000)
    s.add_argument("--save", help="Sonucu dosyaya kaydet")
    s.set_defaults(fn=cmd_walk)

    s = sub.add_parser("watch", help="Canli degerler (terminal)")
    snmp_args(s)
    s.add_argument("--interval", type=float, default=5)
    s.add_argument("--profile", default="auto", help="auto (sysObjectID ile sec) ya da profil dosyasi")
    s.add_argument("--csv", help="Degerleri bu CSV dosyasina ekle")
    s.add_argument("--once", action="store_true", help="Bir kez oku ve cik")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("serve", help="Canli web paneli")
    snmp_args(s)
    s.add_argument("--interval", type=float, default=5)
    s.add_argument("--profile", default="auto", help="auto (sysObjectID ile sec) ya da profil dosyasi")
    s.add_argument("--http-port", type=int, default=8080)
    s.add_argument("--bind", default="127.0.0.1", help="Agdan erisim icin 0.0.0.0")
    s.set_defaults(fn=cmd_serve)

    a = p.parse_args(argv)
    try:
        a.fn(a)
    except SnmpError as e:
        sys.exit("SNMP: %s" % e)


if __name__ == "__main__":
    main()
