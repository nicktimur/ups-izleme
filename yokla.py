#!/usr/bin/env python3
"""Verilen IP'lerde hangi protokolun acik oldugunu gosterir (web, SNMP, BACnet, Modbus). Hicbir sey yazmaz.
Ornek: python3 yokla.py 10.50.12.18-21      ya da   python3 yokla.py 10.50.12.18 10.50.12.19
Sonuc ayrica kayitlar/yoklama_ZAMAN.json dosyasina kaydedilir."""
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet  # noqa: E402


def expand(args):
    out = []
    for a in args:
        if "-" in a.split(".")[-1]:
            base, rng = a.rsplit(".", 1)
            lo, hi = rng.split("-")
            out += ["%s.%d" % (base, i) for i in range(int(lo), int(hi) + 1)]
        else:
            out.append(a)
    return out


def main():
    ips = expand(sys.argv[1:])
    if not ips:
        sys.exit(__doc__)
    res = []
    for ip in ips:
        print("== %s ==" % ip)
        r = fleet.probe(ip, ("public",))
        print(fleet.probe_text(r))
        res.append(r)
    d = os.path.join(HERE, "kayitlar")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "yoklama_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    print("\nKaydedildi: %s" % p)


if __name__ == "__main__":
    main()
