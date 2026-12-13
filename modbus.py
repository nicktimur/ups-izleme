#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
modbus.py - Bagimliliksiz, salt-okunur Modbus TCP okuyucu (chiller ve gateway'ler icin).

Sadece okuma fonksiyonlarini kullanir: 01 (coil), 02 (input status), 03 (holding register), 04 (input register).
Yazma fonksiyonu (05, 06, 15, 16) yoktur.

  python3 modbus.py 10.50.15.20                    # 0-19 holding register, unit 1
  python3 modbus.py 10.50.15.20 --start 100 --count 30 --unit 1 --input
  python3 modbus.py 10.50.15.20 --find-unit        # hangi unit id cevap veriyor

Register adresleri cihazin Modbus listesinden alinir. Listede 40001 gibi yaziyorsa
(--start 0) demektir; 30001 ise --input --start 0.
"""
import argparse
import random
import socket
import struct
import sys

EXC = {1: "fonksiyon desteklenmiyor", 2: "geçersiz register adresi", 3: "geçersiz değer",
       4: "cihaz hatası", 6: "cihaz meşgul", 10: "gateway yolu yok", 11: "gateway arkasındaki cihaz cevap vermedi"}


class ModbusError(Exception):
    pass


class ModbusTCP:
    def __init__(self, host, port=502, unit=1, timeout=2.0):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        self.sock = None

    def _conn(self):
        if self.sock is None:
            try:
                self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            except OSError as e:
                raise ModbusError("%s:%d bağlanılamadı (%s)" % (self.host, self.port, e))
            self.sock.settimeout(self.timeout)

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                raise ModbusError("%s cevap vermedi" % self.host)
            if not chunk:
                raise ModbusError("bağlantı kapandı")
            buf += chunk
        return buf

    def read(self, start, count, func=3, unit=None):
        if func not in (1, 2, 3, 4):
            raise ValueError("sadece okuma (1, 2, 3 veya 4)")
        if not 1 <= count <= (2000 if func in (1, 2) else 125):
            raise ValueError("count 1..125")
        self._conn()
        tid = random.randint(0, 0xFFFF)
        u = self.unit if unit is None else unit
        pdu = struct.pack(">BHH", func, start, count)
        self.sock.sendall(struct.pack(">HHHB", tid, 0, len(pdu) + 1, u) + pdu)
        head = self._recv(7)
        rtid, proto, ln, ru = struct.unpack(">HHHB", head)
        if proto != 0 or ru != u or not 2 <= ln <= 254:
            raise ModbusError("geçersiz başlık")
        body = self._recv(ln - 1)
        if rtid != tid:
            raise ModbusError("yanlış cevap")
        if body[0] & 0x80:
            raise ModbusError("istisna %d: %s" % (body[1], EXC.get(body[1], "?")))
        n = body[1]
        expected = (count + 7)//8 if func in (1, 2) else count*2
        if body[0] != func or n != expected or len(body) != n+2:
            raise ModbusError("geçersiz veri")
        if func in (1, 2):
            return [(body[2+i//8] >> (i%8)) & 1 for i in range(count)]
        return list(struct.unpack(">%dH" % (n // 2), body[2:2 + n]))


def as_signed(v):
    return v - 0x10000 if v & 0x8000 else v


def _main():
    ap = argparse.ArgumentParser(description="Salt-okunur Modbus TCP okuyucu")
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=502)
    ap.add_argument("--unit", type=int, default=1)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--input", action="store_true", help="input register (fonksiyon 04)")
    ap.add_argument("--find-unit", action="store_true", help="1-247 arasi cevap veren unit id'leri bul")
    a = ap.parse_args()
    c = ModbusTCP(a.host, a.port, a.unit, 1.0 if a.find_unit else 2.0)
    try:
        if a.find_unit:
            for u in list(range(0, 11)) + [247, 255]:
                try:
                    c.read(a.start, 1, 4 if a.input else 3, u)
                    print("unit %d cevap verdi" % u)
                except ModbusError as e:
                    if "istisna" in str(e):
                        print("unit %d cevap verdi (%s)" % (u, e))
                    if "kapandı" in str(e) or "cevap vermedi" in str(e):
                        c.close()
            return
        vals = c.read(a.start, a.count, 4 if a.input else 3)
        base = 30001 if a.input else 40001
        for i, v in enumerate(vals):
            print("%5d (%d)  %6d  işaretli %6d  /10=%.1f" % (a.start + i, base + a.start + i, v, as_signed(v), as_signed(v) / 10))
    except ModbusError as e:
        sys.exit("HATA: %s" % e)
    finally:
        c.close()


if __name__ == "__main__":
    _main()
