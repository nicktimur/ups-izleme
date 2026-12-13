#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Test icin sahte BACnet/IP cihazi (CRAH veya chiller gibi davranir).

  python3 tests/fake_bacnet.py --port 47809 --kind crah
  python3 tests/fake_bacnet.py --port 47810 --kind chiller --instance 2001

Who-Is'e I-Am ile, ReadProperty'ye ComplexACK ile cevap verir. Bilinmeyen nesne
veya ozellikte BACnet Error doner.
"""
import argparse
import math
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bacnet as b  # noqa: E402


def app_real(v):
    return b"\x44" + struct.pack(">f", v)


def app_uint(v):
    d = b._uint_bytes(v)
    return bytes([0x20 | len(d)]) + d


def app_enum(v):
    d = b._uint_bytes(v)
    return bytes([0x90 | len(d)]) + d


def app_str(s):
    d = b"\x00" + s.encode("utf-8")
    if len(d) <= 4:
        return bytes([0x70 | len(d)]) + d
    return bytes([0x75, len(d)]) + d


def app_obj(t, i):
    return b"\xC4" + b.objid(t, i)


CRAH = [
    (0, 1, "Return Air Temperature", 62, lambda t: 27.5 + math.sin(t / 20)),
    (0, 2, "Supply Air Temperature", 62, lambda t: 18.2 + math.sin(t / 30) / 2),
    (0, 3, "Return Humidity", 29, lambda t: 44.0),
    (0, 4, "Fan Speed", 98, lambda t: 72.0),
    (0, 5, "Chilled Water Valve Position", 98, lambda t: 38.5),
    (2, 1, "Supply Air Temp Setpoint", 62, lambda t: 18.0),
    (3, 1, "High Return Temp Alarm", None, lambda t: 0),
    (3, 2, "Water Under Floor Alarm", None, lambda t: 1),
    (3, 3, "Unit On", None, lambda t: 1),
    (19, 1, "Operating Mode", None, lambda t: 2),
]
CHILLER = [
    (0, 1, "Chilled Water Leaving Temp", 62, lambda t: 7.1),
    (0, 2, "Chilled Water Entering Temp", 62, lambda t: 12.3),
    (0, 3, "Unit Power", 48, lambda t: 182.4),
    (2, 1, "Chilled Water Setpoint", 62, lambda t: 7.0),
    (3, 1, "Compressor 1 Fault", None, lambda t: 0),
    (3, 2, "Unit Running", None, lambda t: 1),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=47809)
    ap.add_argument("--kind", default="crah", choices=["crah", "chiller"])
    ap.add_argument("--instance", type=int, default=1001)
    a = ap.parse_args()
    pts = CRAH if a.kind == "crah" else CHILLER
    table = {(t, i): (n, u, f) for t, i, n, u, f in pts}
    dev_name = "Liebert PCW iCOM CRAH-01" if a.kind == "crah" else "Chiller-01"
    vendor = "Vertiv" if a.kind == "crah" else "Test Chiller Co"
    model = "PCW / iCOM Unity" if a.kind == "crah" else "Aircooled Screw"
    objlist = [(8, a.instance)] + [(t, i) for t, i, *_ in pts]

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((a.host, a.port))
    print("fake bacnet %s on %s:%d instance %d" % (a.kind, a.host, a.port, a.instance), flush=True)
    t0 = time.time()

    def iam():
        apdu = b"\x10\x00" + app_obj(8, a.instance) + app_uint(1476) + app_enum(3) + app_uint(24)
        return b.bvlc(0x0A, b"\x01\x00" + apdu)

    def error(inv, cls, code):
        apdu = bytes([0x50, inv, 0x0C]) + app_enum(cls) + app_enum(code)
        return b.bvlc(0x0A, b"\x01\x00" + apdu)

    while True:
        data, addr = s.recvfrom(2048)
        p = b.parse_bvlc_npdu(data)
        if not p:
            continue
        apdu = p[0]
        if apdu[:2] == b"\x10\x08":
            s.sendto(iam(), addr)
            continue
        if len(apdu) < 4 or apdu[0] >> 4 != 0 or apdu[3] != 0x0C:
            continue
        inv = apdu[2]
        i = 4
        tag, ctx, lvt, st, ln, i = b.read_tag(apdu, i)
        v = b._uint(apdu[st:st + ln])
        ot, oi = v >> 22, v & 0x3FFFFF
        tag, ctx, lvt, st, ln, i = b.read_tag(apdu, i)
        prop = b._uint(apdu[st:st + ln])
        index = None
        if i < len(apdu):
            tag, ctx, lvt, st, ln, i = b.read_tag(apdu, i)
            index = b._uint(apdu[st:st + ln])
        if ot == 8 and oi == b.WILDCARD_DEVICE:
            oi = a.instance
        val = None
        if ot == 8 and oi == a.instance:
            if prop == 75:
                val = app_obj(8, a.instance)
            elif prop == 77:
                val = app_str(dev_name)
            elif prop == 121:
                val = app_str(vendor)
            elif prop == 70:
                val = app_str(model)
            elif prop == 44:
                val = app_str("1.2.3")
            elif prop == 58:
                val = app_str("Salon A")
            elif prop == 76:
                if index == 0:
                    val = app_uint(len(objlist))
                elif index is None:
                    val = b"".join(app_obj(*o) for o in objlist)
                elif 1 <= index <= len(objlist):
                    val = app_obj(*objlist[index - 1])
                else:
                    s.sendto(error(inv, 2, 42), addr)
                    continue
        elif (ot, oi) in table:
            n, u, f = table[(ot, oi)]
            if prop == 77:
                val = app_str(n)
            elif prop == 85:
                x = f(time.time() - t0)
                if ot in (0, 1, 2):
                    val = app_real(x)
                elif ot in (3, 4, 5):
                    val = app_enum(int(x))
                else:
                    val = app_uint(int(x))
            elif prop == 117 and u is not None:
                val = app_enum(u)
            elif prop == 110 and ot == 19:
                val = app_str("Off") + app_str("Cooling") + app_str("Standby")
            elif prop == 4 and ot in (3, 4, 5):
                val = app_str("Active")
            elif prop == 46 and ot in (3, 4, 5):
                val = app_str("Normal")
        else:
            s.sendto(error(inv, 1, 31), addr)
            continue
        if val is None:
            s.sendto(error(inv, 2, 32), addr)
            continue
        head = bytes([0x30, inv, 0x0C]) + b.ctx_tag(0, b.objid(ot, oi)) + b.ctx_tag(1, b._uint_bytes(prop))
        if index is not None:
            head += b.ctx_tag(2, b._uint_bytes(index))
        s.sendto(b.bvlc(0x0A, b"\x01\x00" + head + b"\x3E" + val + b"\x3F"), addr)


if __name__ == "__main__":
    main()
