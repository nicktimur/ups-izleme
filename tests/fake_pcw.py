#!/usr/bin/env python3
"""Sahte Vertiv Liebert PCW V1A (Modbus TCP, unit 1). Protokol adresi = dokuman numarasi - 1.
Aktif: IS 4 (High Return Temperature, uyari), IS 63 (Water Alarm), IS 75 (Force FC, mesaj), coil 1029/1030."""
import socket, struct, sys, threading
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 15021
OFF = -1
IR = {53: 245, 58: 452, 62: 182, 4: 240, 18: 500, 96: 72, 97: 121, 278: 65, 419: 40, 280: 12,
      247: 1, 248: 1, 249: 5, 250: 3, 251: 3, 252: 3, 76: 32768}
IS = {4, 63, 75}
COILS = {1029, 1030}
def handle(c):
    try:
        while True:
            h = c.recv(7)
            if len(h) < 7: return
            tid, _, ln, unit = struct.unpack(">HHHB", h)
            body = c.recv(ln - 1); f, start, cnt = struct.unpack(">BHH", body[:5])
            first = start - OFF
            if f in (3, 4):
                pdu = bytes([f, cnt * 2]) + b"".join(struct.pack(">H", IR.get(first + i, 0)) for i in range(cnt))
            elif f in (1, 2):
                src = IS if f == 2 else COILS
                if f == 2 and first + cnt - 1 > 246: pdu = bytes([f | 0x80, 2])
                else:
                    bits = [1 if (first + i) in src else 0 for i in range(cnt)]
                    by = bytearray((cnt + 7) // 8)
                    for i, b in enumerate(bits):
                        if b: by[i // 8] |= 1 << (i % 8)
                    pdu = bytes([f, len(by)]) + bytes(by)
            else:
                pdu = bytes([f | 0x80, 1])
            c.sendall(struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu)
    finally: c.close()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", PORT)); s.listen(5)
print("fake pcw on", PORT, flush=True)
while True:
    c, _ = s.accept(); threading.Thread(target=handle, args=(c,), daemon=True).start()
