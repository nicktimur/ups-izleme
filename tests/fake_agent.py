import os
"""Sahte SNMPv1 ajani: Galaxy 7000 karti gibi davranir (test icin)."""
import socket, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import galaxy7000 as g

M = "1.3.6.1.4.1.705.1."
DATA = {
    "1.3.6.1.2.1.1.1.0": ("s", "MGE Network Management Card & Modbus/Jbus AB.5.0.7"),
    "1.3.6.1.2.1.1.3.0": ("t", 12345678),
    "1.3.6.1.2.1.1.5.0": ("s", "UPS-04"),
    "1.3.6.1.2.1.1.2.0": ("o", "1.3.6.1.4.1.705.1"),
    M + "1.1.0": ("s", "GALAXY"), M + "1.2.0": ("s", "Galaxy 7000 300kVA"),
    M + "1.4.0": ("s", "AB"), M + "1.7.0": ("s", "SN123456"),
    M + "5.1.0": ("i", 1800), M + "5.2.0": ("i", 98), M + "5.5.0": ("i", 4320),
    M + "5.7.0": ("i", 24), M + "5.14.0": ("i", 2),
    M + "6.3.0": ("i", 2),
    M + "7.3.0": ("i", 1), M + "7.4.0": ("i", 2), M + "7.10.0": ("i", 2),
}
DATA["1.3.6.1.2.1.33.1.6.1.0"] = ("i", 3)
for i, (aid, t) in enumerate([(2, 12000000), (9, 12300000), (18, 3000000)], 1):
    DATA["1.3.6.1.2.1.33.1.6.2.1.1.%d" % i] = ("i", i)
    DATA["1.3.6.1.2.1.33.1.6.2.1.2.%d" % i] = ("o", "1.3.6.1.2.1.33.1.6.3.%d" % aid)
    DATA["1.3.6.1.2.1.33.1.6.2.1.3.%d" % i] = ("t", t)
for p in (1, 2, 3):
    DATA[M + "6.2.1.2.%d" % p] = ("i", 2301 + p)
    DATA[M + "6.2.1.3.%d" % p] = ("i", 500)
    DATA[M + "7.2.1.2.%d" % p] = ("i", 2300)
    DATA[M + "7.2.1.3.%d" % p] = ("i", 500)
    DATA[M + "7.2.1.4.%d" % p] = ("i", 40 + p * 20)   # 60, 80, 100
    DATA[M + "7.2.1.5.%d" % p] = ("i", 4123)

def key(o): return tuple(int(x) for x in o.split("."))
ORDER = sorted(DATA, key=key)

def enc_val(t, v):
    if t == "s": return g._tlv(0x04, v.encode())
    if t == "t": return g._tlv(0x43, v.to_bytes(4, "big"))
    if t == "o": return g._enc_oid(v)
    return g._enc_int(v)

def respond(data, community="public"):
    _, msg, _ = g._dec_tlv(data, 0)
    p = 0
    _, ver, p = g._dec_tlv(msg, p)
    _, comm, p = g._dec_tlv(msg, p)
    if comm.decode() != community: return None
    tag, pdu, p = g._dec_tlv(msg, p)
    q = 0
    _, rid, q = g._dec_tlv(pdu, q); _, _, q = g._dec_tlv(pdu, q); _, _, q = g._dec_tlv(pdu, q)
    _, vbl, q = g._dec_tlv(pdu, q)
    oids = []; r = 0
    while r < len(vbl):
        _, vb, r = g._dec_tlv(vbl, r); _, ob, _ = g._dec_tlv(vb, 0); oids.append(g._dec_oid(ob))
    out = []; err = 0; eix = 0
    for i, o in enumerate(oids):
        if tag == 0xA0:
            if o not in DATA: err, eix = 2, i + 1; break
            out.append((o, DATA[o]))
        else:
            nxt = [x for x in ORDER if key(x) > key(o)]
            if not nxt: err, eix = 2, i + 1; break
            out.append((nxt[0], DATA[nxt[0]]))
    if err:
        vbs = b"".join(g._tlv(0x30, g._enc_oid(o) + b"\x05\x00") for o in oids)
    else:
        vbs = b"".join(g._tlv(0x30, g._enc_oid(o) + enc_val(*tv)) for o, tv in out)
    pdu = g._tlv(0xA2, g._tlv(0x02, rid) + g._enc_int(err) + g._enc_int(eix) + g._tlv(0x30, vbs))
    return g._tlv(0x30, g._tlv(0x02, ver) + g._tlv(0x04, comm) + pdu)

def serve(port=16161, data=None):
    global DATA, ORDER
    if data is not None:
        DATA = data; ORDER = sorted(DATA, key=key)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", port))
    while True:
        d, a = s.recvfrom(65535)
        r = respond(d)
        if r: s.sendto(r, a)

if __name__ == "__main__":
    serve()
