#!/usr/bin/env python3
"""Vertiv Liebert PCW V1A (iCOM 3) Modbus TCP profili. Sadece okur (FC01/02/04).

Nokta listesi: vertiv_pcw_v1a.json (Vertiv "Liebert PDX and Liebert PCW V1A Application Monitoring
Installer/User Guide", bolum 5). Dokumandaki numaralar 1'den baslar; protokol adresi = numara + offset.
Offset (varsayilan -1) canli cihazda otomatik dogrulanir; cihazlar.json'da "modbus_offset" ile sabitlenebilir.

Dogrulama (web arayuzundeki degerlerle karsilastirin):
  python3 vertiv_profile.py 10.50.12.18
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import modbus  # noqa: E402

with open(os.path.join(HERE, "vertiv_pcw_v1a.json"), encoding="utf-8") as _f:
    MAP = json.load(_f)

NA = (32767, 32768, 0x7FFF, 0x8000)
TYPE_TR = {"Alarm": "alarm", "Warning": "uyarı", "Message": "mesaj"}
BLOCKS = [(1, 62), (63, 48), (247, 6), (261, 1), (272, 15), (419, 3)]   # (ilk numara, adet) FC04


def _read_regs(c, offset):
    regs = {}
    for first, n in BLOCKS:
        vals = c.read(first + offset, n, func=4)
        for i, v in enumerate(vals):
            regs[first + i] = v
    return regs


def _val(raw, scale):
    if raw is None or raw in NA:
        return None
    return modbus.as_signed(raw) / scale


def score_offset(regs):
    """Bu offset'le okunan degerler mantikli mi? (sicaklik 5-45, nem 5-95, durum 0-17)"""
    s = 0
    for num, lo, hi in ((53, 5, 45), (62, 5, 45), (58, 5, 95), (4, 5, 50)):
        v = _val(regs.get(num), 10)
        if v is not None and lo <= v <= hi:
            s += 1
    st = regs.get(280)
    if st is not None and 0 <= st <= 17:
        s += 1
    return s


def detect_offset(c):
    best, best_s = -1, -1
    for off in (-1, 0):
        try:
            s = score_offset(_read_regs(c, off))
        except (OSError, modbus.ModbusError, ValueError):
            c.close()
            continue
        if s > best_s:
            best, best_s = off, s
    return best, best_s


def read_alarm_bits(c, offset):
    """Input Status 1..246 -> {numara: 0/1}. Tek seferde okunamazsa 64'luk parcalar."""
    top = max(int(k) for k in MAP["input_status"])
    try:
        bits = c.read(1 + offset, top, func=2)
        return {i + 1: b for i, b in enumerate(bits)}
    except modbus.ModbusError:
        out = {}
        for first in range(1, top + 1, 64):
            n = min(64, top - first + 1)
            try:
                for i, b in enumerate(c.read(first + offset, n, func=2)):
                    out[first + i] = b
            except modbus.ModbusError:
                pass
        return out


def poll(c, state=None):
    """fleet Worker icin: kpis, detail, alarms, alarm_known, note, profile, info."""
    state = state if state is not None else {}
    note = ""
    if state.get("offset") is None:
        off, sc = detect_offset(c)
        state["offset"] = off
        state["offset_score"] = sc
    off = state["offset"]
    regs = _read_regs(c, off)
    kpis, detail, alarms = [], [], []
    for num, label, group, scale, unit, kpi in MAP["registers"]:
        raw = regs.get(num)
        if num == 280:
            text = MAP["unit_status"].get(str(raw), "Bilinmiyor (%s)" % raw)
            al = str(raw) in MAP["unit_status_alarm"]
        else:
            v = _val(raw, scale)
            text = "—" if v is None else ("%g %s" % (v, unit)).strip()
            al = False
        row = {"group": group, "label": label, "id": "IR %d" % num, "text": text, "alarm": al}
        detail.append(row)
        if kpi:
            kpis.append({"label": label, "text": text, "alarm": al})
    for i, num in enumerate(MAP["fans"], 1):
        raw = regs.get(num)
        if raw is None or str(raw) == "3":
            continue
        txt = MAP["fan_status"].get(str(raw), str(raw))
        bad = str(raw) in MAP["fan_status_alarm"]
        detail.append({"group": "Fanlar", "label": "Fan %d" % i, "id": "IR %d" % num, "text": txt, "alarm": bad})
    # Alarm bitleri (Input Status)
    known = False
    try:
        bits = read_alarm_bits(c, off)
        known = bool(bits)
    except (OSError, modbus.ModbusError, ValueError) as e:
        bits = {}
        note = "Alarm bitleri okunamadı: %s" % e
    for num, b in sorted(bits.items()):
        p = MAP["input_status"].get(str(num))
        if not b or not p:
            continue
        kind = TYPE_TR.get(p["type"], p["type"])
        row = {"group": "Aktif alarmlar", "label": p["name"], "id": "IS %d" % num, "text": kind, "alarm": kind != "mesaj"}
        detail.append(row)
        if kind != "mesaj":
            alarms.append({"name": "%s · %s" % (p["name"], kind), "since": ""})
    # Genel alarm / uyari bayraklari (coil 1029/1030): isimli bit yoksa yine de goster
    try:
        g = c.read(1029 + off, 2, func=1)
        if g[0] and not any("· alarm" in a["name"] for a in alarms):
            alarms.append({"name": "Genel alarm aktif (adı listede yok)", "since": ""})
        if g[1] and not any("· uyarı" in a["name"] for a in alarms):
            alarms.append({"name": "Genel uyarı aktif (adı listede yok)", "since": ""})
    except (OSError, modbus.ModbusError, ValueError):
        pass
    if state.get("offset_score", 5) < 3:
        note = (note + " " if note else "") + "Adres eşleşmesi zayıf (offset %d); değerleri web arayüzüyle karşılaştırın." % off
    return {"profile": "Vertiv Liebert PCW V1A (Vertiv nokta listesi)", "kpis": kpis, "detail": detail,
            "alarms": alarms, "alarm_known": known, "note": note,
            "info": {"model": "Liebert PCW V1A", "modbus_offset": str(off)}}


def _main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    ip = sys.argv[1]
    c = modbus.ModbusTCP(ip, 502, 1, 3.0)
    try:
        print("== %s: iki adresleme biçimi karşılaştırılıyor ==" % ip)
        for off in (-1, 0):
            try:
                regs = _read_regs(c, off)
            except (OSError, modbus.ModbusError, ValueError) as e:
                c.close()
                print("offset %d: okunamadı (%s)" % (off, e))
                continue
            print("\noffset %d  (uyum puanı %d/5)" % (off, score_offset(regs)))
            for num, label, _, scale, unit, _ in MAP["registers"]:
                raw = regs.get(num)
                if num == 280:
                    print("  %-26s %s (ham %s)" % (label, MAP["unit_status"].get(str(raw), "?"), raw))
                else:
                    v = _val(raw, scale)
                    print("  %-26s %s" % (label, "—" if v is None else "%g %s" % (v, unit)))
        st = {}
        r = poll(c, st)
        print("\nSeçilen offset: %s" % st["offset"])
        print("Aktif alarm/uyarılar:")
        for a in r["alarms"] or [{"name": "yok"}]:
            print("  -", a["name"])
        if r["note"]:
            print("Not:", r["note"])
        print("\nWeb arayüzündeki dönüş/besleme sıcaklığı ve alarm listesiyle karşılaştırın.")
    finally:
        c.close()


if __name__ == "__main__":
    _main()
