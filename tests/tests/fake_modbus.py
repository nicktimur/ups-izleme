#!/usr/bin/env python3
"""Test icin sahte Modbus TCP chiller (fonksiyon 03/04, unit 1)."""
import socket, struct, sys, threading
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 15020
REGS = {0: 71, 1: 123, 2: 1824, 3: 70, 4: 0, 5: 1}      # cikis suyu 7.1, giris 12.3, guc 182.4 ...
def handle(c):
    try:
        while True:
            h = c.recv(7)
            if len(h) < 7: return
            tid, _, ln, unit = struct.unpack(">HHHB", h)
            body = c.recv(ln - 1); f, start, cnt = struct.unpack(">BHH", body[:5])
            if unit != 1: continue
            if f not in (3, 4): pdu = bytes([f | 0x80, 1])
            elif start + cnt > 50: pdu = bytes([f | 0x80, 2])
            else: pdu = bytes([f, cnt * 2]) + b"".join(struct.pack(">H", REGS.get(start + i, 0)) for i in range(cnt))
            c.sendall(struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu)
    finally: c.close()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", PORT)); s.listen(5)
print("fake modbus on", PORT, flush=True)
while True:
    c, _ = s.accept(); threading.Thread(target=handle, args=(c,), daemon=True).start()
