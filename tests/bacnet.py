#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bacnet.py - Bagimliliksiz, salt-okunur BACnet/IP istemcisi.

CRAH (Liebert iCOM / Unity kart) ve chiller'lardan veri okumak icin.
Yalnizca okuma yapar: Who-Is (kesif) ve ReadProperty. Hicbir yazma servisi yoktur.

  python3 bacnet.py scan                      # yerel agda Who-Is yayini
  python3 bacnet.py scan 10.50.15.0/24        # alt agi tek tek sor
  python3 bacnet.py points 10.50.15.12        # cihazin noktalarini listele
  python3 bacnet.py points 10.50.15.12 --watch 5

BACnet/IP: UDP 47808 (0xBAC0). Her paket = BVLC (4 bayt) + NPDU + APDU.
"""

import argparse
import ipaddress
import random
import socket
import struct
import sys
import threading
import time

BACNET_PORT = 47808
WILDCARD_DEVICE = 4194303          # "hangi cihazsan sen" ornek numarasi

# ---------------------------------------------------------------------------
#  Sabitler
# ---------------------------------------------------------------------------

OBJ = {"analog-input": 0, "analog-output": 1, "analog-value": 2,
       "binary-input": 3, "binary-output": 4, "binary-value": 5,
       "device": 8, "multi-state-input": 13, "multi-state-output": 14,
       "multi-state-value": 19}
OBJ_SHORT = {0: "AI", 1: "AO", 2: "AV", 3: "BI", 4: "BO", 5: "BV", 8: "DEV",
             13: "MI", 14: "MO", 19: "MV"}
POINT_TYPES = (0, 1, 2, 3, 4, 5, 13, 14, 19)
ANALOG = (0, 1, 2)
BINARY = (3, 4, 5)
MULTI = (13, 14, 19)

PROP = {"description": 28, "model-name": 70, "object-list": 76, "object-name": 77,
        "present-value": 85, "status-flags": 111, "units": 117, "vendor-name": 121,
        "state-text": 110, "firmware-revision": 44, "location": 58,
        "active-text": 4, "inactive-text": 46}

UNITS = {2: "mA", 3: "A", 5: "V", 8: "VA", 9: "kVA", 15: "PF", 19: "kWh", 27: "Hz",
         29: "%RH", 47: "W", 48: "kW", 53: "Pa", 54: "kPa", 55: "bar", 56: "psi",
         62: "°C", 63: "K", 64: "°F", 71: "sa", 72: "dk", 73: "sn", 95: "",
         98: "%", 104: "rpm"}

ERROR_CLASS = {0: "device", 1: "object", 2: "property", 3: "resources", 4: "security",
               5: "services", 7: "communication"}
ERROR_CODE = {31: "unknown-object", 32: "unknown-property", 42: "invalid-array-index",
              50: "property-is-not-an-array", 9: "invalid-data-type"}


class BacnetError(Exception):
    pass


class BacnetTimeout(BacnetError):
    pass


# ---------------------------------------------------------------------------
#  Kodlama
# ---------------------------------------------------------------------------

def _uint_bytes(v):
    if v < 0x100:
        return bytes([v])
    if v < 0x10000:
        return struct.pack(">H", v)
    if v < 0x1000000:
        return struct.pack(">I", v)[1:]
    return struct.pack(">I", v)


def ctx_tag(num, data):
    """Baglam (context) etiketli veri: [num] icerik."""
    n = len(data)
    if n <= 4:
        return bytes([(num << 4) | 0x08 | n]) + data
    return bytes([(num << 4) | 0x08 | 5, n]) + data


def objid(obj_type, inst):
    return struct.pack(">I", ((obj_type & 0x3FF) << 22) | (inst & 0x3FFFFF))


def npdu(expect_reply, dnet=None, dadr=None):
    ctrl = 0x04 if expect_reply else 0x00
    if dnet is None:
        return bytes([0x01, ctrl])
    return bytes([0x01, ctrl | 0x20]) + struct.pack(">H", dnet) + bytes([len(dadr)]) + dadr + b"\xff"


def bvlc(func, payload):
    return bytes([0x81, func]) + struct.pack(">H", len(payload) + 4) + payload


def build_whois(low=None, high=None, broadcast=True):
    apdu = b"\x10\x08"
    if low is not None and high is not None:
        apdu += ctx_tag(0, _uint_bytes(low)) + ctx_tag(1, _uint_bytes(high))
    return bvlc(0x0B if broadcast else 0x0A, npdu(False) + apdu)


def build_read_property(invoke, obj_type, inst, prop, index=None, dnet=None, dadr=None):
    apdu = bytes([0x00, 0x05, invoke & 0xFF, 0x0C])
    apdu += ctx_tag(0, objid(obj_type, inst)) + ctx_tag(1, _uint_bytes(prop))
    if index is not None:
        apdu += ctx_tag(2, _uint_bytes(index))
    return bvlc(0x0A, npdu(True, dnet, dadr) + apdu)


# ---------------------------------------------------------------------------
#  Cozme
# ---------------------------------------------------------------------------

def read_tag(buf, i):
    """(tag_no, is_context, lvt, content_start, content_len, next_i) dondurur.
    Acilis/kapanis etiketlerinde content_len = 0 ve lvt 6/7'dir."""
    b = buf[i]
    tag = b >> 4
    ctx = bool(b & 0x08)
    lvt = b & 0x07
    i += 1
    if tag == 0x0F:
        tag = buf[i]
        i += 1
    if ctx and lvt in (6, 7):
        return tag, ctx, lvt, i, 0, i
    if not ctx and tag == 1:            # boolean: degeri LVT'de
        return tag, ctx, lvt, i, 0, i
    ln = lvt
    if lvt == 5:
        ln = buf[i]
        i += 1
        if ln == 254:
            ln = struct.unpack(">H", buf[i:i + 2])[0]
            i += 2
        elif ln == 255:
            ln = struct.unpack(">I", buf[i:i + 4])[0]
            i += 4
    return tag, ctx, lvt, i, ln, i + ln


def _uint(b):
    v = 0
    for x in b:
        v = (v << 8) | x
    return v


def _sint(b):
    v = _uint(b)
    if b and b[0] & 0x80:
        v -= 1 << (8 * len(b))
    return v


def decode_app(buf, i):
    """Uygulama etiketli tek degeri cozer -> (deger, sonraki_i)."""
    tag, ctx, lvt, s, ln, nxt = read_tag(buf, i)
    if ctx:
        return ("ctx", tag, bytes(buf[s:s + ln])), nxt
    c = bytes(buf[s:s + ln])
    if tag == 0:
        return None, nxt
    if tag == 1:
        return bool(lvt), nxt
    if tag == 2:
        return _uint(c), nxt
    if tag == 3:
        return _sint(c), nxt
    if tag == 4:
        return round(struct.unpack(">f", c)[0], 4), nxt
    if tag == 5:
        return round(struct.unpack(">d", c)[0], 6), nxt
    if tag == 6:
        return c, nxt
    if tag == 7:
        enc, raw = (c[0], c[1:]) if c else (0, b"")
        if enc == 0:
            return raw.decode("utf-8", "replace"), nxt
        if enc == 4:
            return raw.decode("utf-16-be", "replace"), nxt
        if enc == 5:
            return raw.decode("latin-1", "replace"), nxt
        return raw.decode("latin-1", "replace"), nxt
    if tag == 8:
        unused = c[0] if c else 0
        bits = []
        for byte in c[1:]:
            for k in range(7, -1, -1):
                bits.append(bool(byte >> k & 1))
        if unused:
            bits = bits[:-unused]
        return bits, nxt
    if tag == 9:
        return _uint(c), nxt
    if tag == 12:
        v = _uint(c)
        return (v >> 22, v & 0x3FFFFF), nxt
    if tag == 10:
        return "%d-%02d-%02d" % (c[0] + 1900, c[1], c[2]), nxt
    if tag == 11:
        return "%02d:%02d:%02d" % (c[0], c[1], c[2]), nxt
    return c, nxt


def parse_bvlc_npdu(data):
    """BVLC + NPDU'yu atlar. (apdu_bytes, snet, sadr) veya None."""
    if len(data) < 6 or data[0] != 0x81:
        return None
    func = data[1]
    i = 4
    if func == 0x04:                    # Forwarded-NPDU: 6 bayt orijinal adres
        i += 6
    elif func not in (0x0A, 0x0B):
        return None
    if data[i] != 0x01:
        return None
    ctrl = data[i + 1]
    i += 2
    snet = sadr = None
    has_dnet = ctrl & 0x20
    if has_dnet:
        dlen = data[i + 2]
        i += 3 + dlen
    if ctrl & 0x08:
        snet = struct.unpack(">H", data[i:i + 2])[0]
        slen = data[i + 2]
        sadr = bytes(data[i + 3:i + 3 + slen])
        i += 3 + slen
    if has_dnet:
        i += 1                          # hop count
    if ctrl & 0x80:                     # ag katmani mesaji
        return None
    return bytes(data[i:]), snet, sadr


def parse_iam(apdu):
    if len(apdu) < 2 or apdu[0] != 0x10 or apdu[1] != 0x00:
        return None
    i = 2
    (ot, inst), i = decode_app(apdu, i)
    max_apdu, i = decode_app(apdu, i)
    seg, i = decode_app(apdu, i)
    vendor, i = decode_app(apdu, i)
    if ot != 8:
        return None
    return {"instance": inst, "max_apdu": max_apdu, "segmentation": seg, "vendor_id": vendor}


def parse_read_ack(apdu, invoke):
    """ComplexACK / Error / Reject / Abort. Dondurur: deger listesi."""
    t = apdu[0] >> 4
    if t == 3:
        if apdu[0] & 0x08:
            raise BacnetError("segmentli cevap desteklenmiyor")
        if apdu[1] != invoke:
            return "skip"
        i = 3
        values = []
        while i < len(apdu):
            tag, ctx, lvt, s, ln, nxt = read_tag(apdu, i)
            if ctx and tag == 3 and lvt == 6:
                i = nxt
                while i < len(apdu):
                    tg, cx, lv, _, _, nx = read_tag(apdu, i)
                    if cx and tg == 3 and lv == 7:
                        return values
                    v, i = decode_app(apdu, i)
                    values.append(v)
                return values
            i = nxt
        raise BacnetError("cevapta deger yok")
    if t == 5:
        if apdu[1] != invoke:
            return "skip"
        i = 3
        try:
            ec, i = decode_app(apdu, i)
            cc, i = decode_app(apdu, i)
        except Exception:
            ec = cc = None
        raise BacnetError("hata: %s/%s" % (ERROR_CLASS.get(ec, ec), ERROR_CODE.get(cc, cc)))
    if t == 6:
        if apdu[1] != invoke:
            return "skip"
        raise BacnetError("reddedildi (reject %d)" % apdu[2])
    if t == 7:
        if apdu[1] != invoke:
            return "skip"
        raise BacnetError("iptal (abort %d)" % apdu[2])
    return "skip"


# ---------------------------------------------------------------------------
#  Istemci
# ---------------------------------------------------------------------------

class BacnetClient:
    """Tek soket, ayni anda tek istek (kilitli). Her izlenen cihaz icin ayri istemci
    acilirsa cihazlar paralel okunur."""

    def __init__(self, bind_port=0, timeout=1.5, retries=1, bind_ip="0.0.0.0"):
        self.timeout = timeout
        self.retries = retries
        self.lock = threading.Lock()
        self.invoke = random.randint(0, 255)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.bound_port = None
        try:
            self.sock.bind((bind_ip, bind_port))
        except OSError:
            self.sock.bind((bind_ip, 0))
        self.bound_port = self.sock.getsockname()[1]
        self.seen = {}                  # ip -> I-Am bilgisi (arada gelenler)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _note_iam(self, data, addr):
        p = parse_bvlc_npdu(data)
        if not p:
            return None
        apdu, snet, sadr = p
        info = parse_iam(apdu)
        if info:
            info.update({"ip": addr[0], "port": addr[1], "snet": snet,
                         "sadr": sadr.hex() if sadr else None})
            self.seen[(addr[0], addr[1], info["instance"])] = info
        return info

    def who_is(self, targets=None, wait=3.0, low=None, high=None):
        """targets: [(ip, port)] — yoksa 255.255.255.255:47808 yayini."""
        with self.lock:
            self.seen = {}
            if not targets:
                targets = [("255.255.255.255", BACNET_PORT)]
            for ip, port in targets:
                bc = ip.endswith(".255")
                try:
                    self.sock.sendto(build_whois(low, high, bc), (ip, port))
                except OSError:
                    pass
            end = time.time() + wait
            while True:
                left = end - time.time()
                if left <= 0:
                    break
                self.sock.settimeout(left)
                try:
                    data, addr = self.sock.recvfrom(2048)
                except socket.timeout:
                    break
                except OSError:
                    break
                self._note_iam(data, addr)
            return sorted(self.seen.values(), key=lambda d: (tuple(int(x) for x in d["ip"].split(".")), d["instance"]))

    def read(self, ip, obj_type, inst, prop, index=None, port=BACNET_PORT, dnet=None, dadr=None):
        with self.lock:
            last = None
            for _ in range(self.retries + 1):
                self.invoke = (self.invoke + 1) & 0xFF
                inv = self.invoke
                pkt = build_read_property(inv, obj_type, inst, prop, index, dnet, dadr)
                try:
                    self.sock.sendto(pkt, (ip, port))
                except OSError as e:
                    raise BacnetTimeout("%s erişilemiyor (%s)" % (ip, e.strerror or e))
                end = time.time() + self.timeout
                while True:
                    left = end - time.time()
                    if left <= 0:
                        last = BacnetTimeout("%s cevap vermedi" % ip)
                        break
                    self.sock.settimeout(left)
                    try:
                        data, addr = self.sock.recvfrom(2048)
                    except socket.timeout:
                        last = BacnetTimeout("%s cevap vermedi" % ip)
                        break
                    except OSError as e:
                        last = BacnetTimeout("%s erişilemiyor (%s)" % (ip, e.strerror or e))
                        break
                    if addr[0] != ip:
                        self._note_iam(data, addr)
                        continue
                    p = parse_bvlc_npdu(data)
                    if not p or not p[0]:
                        continue
                    if parse_iam(p[0]):
                        self._note_iam(data, addr)
                        continue
                    r = parse_read_ack(p[0], inv)
                    if r == "skip":
                        continue
                    return r[0] if len(r) == 1 else r
            raise last


class BacnetDevice:
    """Tek bir BACnet cihazi: noktalari bir kez tanir, sonra degerleri okur."""

    def __init__(self, ip, instance=None, port=BACNET_PORT, client=None, timeout=1.5,
                 dnet=None, dadr=None):
        self.ip, self.port = ip, port
        self.instance = instance
        self.dnet = dnet
        self.dadr = bytes.fromhex(dadr) if isinstance(dadr, str) else dadr
        self.own = client is None
        self.client = client or BacnetClient(timeout=timeout)
        self.info = {}
        self.points = []

    def close(self):
        if self.own:
            self.client.close()

    def rp(self, ot, inst, prop, index=None):
        return self.client.read(self.ip, ot, inst, prop, index, self.port, self.dnet, self.dadr)

    def _try(self, ot, inst, prop, default=None):
        try:
            return self.rp(ot, inst, prop)
        except BacnetTimeout:
            raise
        except BacnetError:
            return default

    def device_info(self):
        # Ornek numarasi bilinmiyorsa cihazin kendi kimligini sor (joker 4194303)
        if self.instance is None:
            try:
                ident = self.rp(8, WILDCARD_DEVICE, 75)       # object-identifier
                if isinstance(ident, tuple):
                    self.instance = ident[1]
            except BacnetTimeout:
                raise
            except BacnetError:
                found = self.client.who_is([(self.ip, self.port)], wait=1.5)
                if found:
                    self.instance = found[0]["instance"]
            if self.instance is None:
                raise BacnetError("cihaz ornek numarasi bulunamadi")
        inst = self.instance
        self.info = {
            "instance": inst,
            "name": self._try(8, inst, PROP["object-name"], ""),
            "vendor": self._try(8, inst, PROP["vendor-name"], ""),
            "model": self._try(8, inst, PROP["model-name"], ""),
            "firmware": self._try(8, inst, PROP["firmware-revision"], ""),
            "location": self._try(8, inst, PROP["location"], ""),
            "description": self._try(8, inst, PROP["description"], ""),
        }
        return self.info

    def object_list(self, limit=400):
        inst = self.instance
        try:
            n = self.rp(8, inst, PROP["object-list"], 0)
        except BacnetTimeout:
            raise
        except BacnetError:
            n = None
        objs = []
        if isinstance(n, int):
            for k in range(1, min(n, limit) + 1):
                try:
                    v = self.rp(8, inst, PROP["object-list"], k)
                except BacnetTimeout:
                    raise
                except BacnetError:
                    continue
                if isinstance(v, tuple):
                    objs.append(v)
        else:
            v = self.rp(8, inst, PROP["object-list"])          # kucuk cihazlar tum diziyi verir
            objs = [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, tuple)][:limit]
        return objs

    def describe_points(self, limit=300, log=None):
        if not self.info:
            self.device_info()
        objs = [o for o in self.object_list(limit * 2) if o[0] in POINT_TYPES][:limit]
        pts = []
        for n, (ot, oi) in enumerate(objs):
            name = self._try(ot, oi, PROP["object-name"], "%s%d" % (OBJ_SHORT[ot], oi))
            p = {"type": ot, "inst": oi, "id": "%s%d" % (OBJ_SHORT[ot], oi), "name": str(name),
                 "unit": "", "desc": ""}
            if ot in ANALOG:
                u = self._try(ot, oi, PROP["units"])
                p["unit"] = UNITS.get(u, "" if u is None else "u%s" % u)
            elif ot in BINARY:
                p["states"] = [str(self._try(ot, oi, PROP["inactive-text"], "0") or "0"),
                               str(self._try(ot, oi, PROP["active-text"], "1") or "1")]
            elif ot in MULTI:
                st = self._try(ot, oi, PROP["state-text"])
                p["states"] = [str(s) for s in st] if isinstance(st, list) else []
            pts.append(p)
            if log and n % 20 == 19:
                log("%d/%d nokta tanindi" % (n + 1, len(objs)))
        self.points = pts
        return pts

    def read_values(self, points=None):
        out = []
        for p in (points or self.points):
            try:
                v = self.rp(p["type"], p["inst"], PROP["present-value"])
                err = None
            except BacnetTimeout:
                raise
            except BacnetError as e:
                v, err = None, str(e)
            out.append(dict(p, value=v, text=point_text(p, v), error=err))
        return out


# ---------------------------------------------------------------------------
#  Yorumlama: ozet degerler ve alarmlar
# ---------------------------------------------------------------------------

ALARM_WORDS = ("alarm", "fault", "fail", "arıza", "ariza", "hata", "trip", "warning", "uyarı")

KPI_RULES = [   # (anahtar, etiket, birim kumesi, kelime gruplari — her gruptan biri olmali)
    ("return_temp", "Dönüş sıcaklığı", ("°C", "°F"), [("return", "dönüş", "donus", " ret ", " rat ")]),
    ("supply_temp", "Besleme sıcaklığı", ("°C", "°F"), [("supply", "besleme", " sat ", "discharge")]),
    ("humidity", "Nem", ("%RH", "%"), [("humid", " nem ", " rh ")]),
    ("leaving_water", "Çıkış suyu", ("°C", "°F"), [("leaving", "lwt", "outlet", "çıkış", "cikis", "chw out", "supply water")]),
    ("entering_water", "Giriş suyu", ("°C", "°F"), [("entering", "ewt", "inlet", "giriş", "giris", "chw in", "return water")]),
    ("setpoint", "Set değeri", ("°C", "°F"), [("setpoint", "set point", "set değer", " sp ")]),
    ("fan", "Fan", ("%", "rpm"), [("fan",)]),
    ("valve", "Vana", ("%",), [("valve", "vana", " cw ")]),
    ("power", "Güç", ("kW", "W"), [("power", "güç", "guc", "kw")]),
]


def point_text(p, v):
    if v is None:
        return "—"
    if p["type"] in BINARY:
        st = p.get("states") or ["0", "1"]
        on = bool(v)
        return st[1 if on else 0] if len(st) == 2 else ("Açık" if on else "Kapalı")
    if p["type"] in MULTI and isinstance(v, int):
        st = p.get("states") or []
        return st[v - 1] if 1 <= v <= len(st) else str(v)
    if isinstance(v, float):
        s = ("%.1f" % v).rstrip("0").rstrip(".") if abs(v) < 10000 else "%.0f" % v
        return (s + " " + p.get("unit", "")).strip()
    return ("%s %s" % (v, p.get("unit", ""))).strip()


def is_alarm_point(p):
    n = p["name"].lower()
    return p["type"] in BINARY and any(w in n for w in ALARM_WORDS)


def active_alarms(values):
    return [v for v in values if is_alarm_point(v) and v.get("value")]


def pick_kpis(points, max_n=6):
    """Isimlerinden ana degerleri secer. Her kural icin ilk uyan nokta."""
    picked, used = [], set()
    for key, label, units, groups in KPI_RULES:
        for p in points:
            if p["id"] in used or p["type"] not in ANALOG:
                continue
            n = " " + p["name"].lower().replace("_", " ").replace("-", " ") + " "
            if p.get("unit") and p["unit"] not in units:
                continue
            if all(any(w in n for w in g) for g in groups):
                is_sp = any(w in n for w in ("setpoint", "set point", " sp ", "set değer"))
                if key == "setpoint" or not is_sp or key in ("fan", "valve", "power"):
                    picked.append({"key": key, "label": label, "id": p["id"]})
                    used.add(p["id"])
                    break
        if len(picked) >= max_n:
            break
    if not picked:          # hicbiri uymadi: ilk analog noktalar
        for p in points:
            if p["type"] in ANALOG and len(picked) < max_n:
                picked.append({"key": p["id"], "label": p["name"], "id": p["id"]})
    return picked


def guess_type(name="", vendor="", model=""):
    s = ("%s %s %s" % (name, vendor, model)).lower()
    if any(w in s for w in ("chill", "chiller", "soğutma grubu", "aquasnap", "30xa", "rtaf", "yvaa", "ewad")):
        return "chiller"
    if any(w in s for w in ("crah", "crac", "pcw", "icom", "pdx", "liebert", "uniflair", "close control", "hassas")):
        return "crah"
    if "ups" in s:
        return "ups"
    return "diger"


def scan_subnet(subnet, port=BACNET_PORT, wait=3.0, client=None):
    """Alt ag icindeki her adrese tekil Who-Is + alt ag yayini gonderir."""
    net = ipaddress.ip_network(subnet, strict=False)
    targets = [(str(h), port) for h in net.hosts()][:4094]
    targets.append((str(net.broadcast_address), port))
    own = client is None
    c = client or BacnetClient(bind_port=BACNET_PORT)
    try:
        return c.who_is(targets, wait=wait)
    finally:
        if own:
            c.close()


# ---------------------------------------------------------------------------
#  Komut satiri
# ---------------------------------------------------------------------------

def _main():
    ap = argparse.ArgumentParser(description="Salt-okunur BACnet/IP araci")
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("scan", help="Who-Is ile cihaz bul")
    s.add_argument("subnet", nargs="?", help="ornek 10.50.12.0/22 (bos: yerel yayin)")
    s.add_argument("--port", type=int, default=BACNET_PORT)
    s.add_argument("--wait", type=float, default=3.0)
    r = sp.add_parser("points", help="cihaz noktalarini ve degerlerini oku")
    r.add_argument("ip")
    r.add_argument("--instance", type=int)
    r.add_argument("--port", type=int, default=BACNET_PORT)
    r.add_argument("--limit", type=int, default=300)
    r.add_argument("--watch", type=float, help="saniyede bir tekrar oku")
    a = ap.parse_args()

    if a.cmd == "scan":
        if a.subnet:
            found = scan_subnet(a.subnet, a.port, a.wait)
        else:
            c = BacnetClient(bind_port=BACNET_PORT)
            print("Yerel port: %d" % c.bound_port)
            found = c.who_is([("255.255.255.255", a.port)], a.wait)
            c.close()
        if not found:
            print("BACnet cihazi cevap vermedi.")
        for d in found:
            via = " (yonlendirici arkasinda: ag %s adres %s)" % (d["snet"], d["sadr"]) if d["snet"] else ""
            print("%-15s cihaz %-8d uretici-id %s%s" % (d["ip"], d["instance"], d["vendor_id"], via))
        return

    dev = BacnetDevice(a.ip, a.instance, a.port)
    try:
        info = dev.device_info()
        print("Cihaz %s  ad=%r  uretici=%r  model=%r" % (info["instance"], info["name"], info["vendor"], info["model"]))
        pts = dev.describe_points(a.limit, log=lambda m: print("  " + m, file=sys.stderr))
        print("%d nokta. Ozet: %s" % (len(pts), ", ".join(k["label"] for k in pick_kpis(pts))))
        while True:
            vals = dev.read_values()
            print("\n" + time.strftime("%H:%M:%S"))
            for v in vals:
                flag = "  ALARM" if is_alarm_point(v) and v["value"] else ""
                print("  %-6s %-40s %s%s" % (v["id"], v["name"][:40], v["text"] if not v["error"] else "(" + v["error"] + ")", flag))
            if not a.watch:
                break
            time.sleep(a.watch)
    except BacnetError as e:
        print("HATA:", e)
        sys.exit(1)
    finally:
        dev.close()


if __name__ == "__main__":
    _main()
