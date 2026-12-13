#!/usr/bin/env python3
"""Modbus cihazinin butun okunabilir alanlarini doker (FC01, FC02, FC03, FC04). Sadece okur.
Sifir olmayan degerleri ekrana basar, hepsini kayitlar/modbus_dokum_IP_ZAMAN.json'a yazar.
  python3 modbus_dok.py 10.50.12.18
  python3 modbus_dok.py --genis 10.50.12.18          # 0-9999 tum alanlar + diger unit id'ler (birkac dakika)
  python3 modbus_dok.py --diff ESKI.json YENI.json     # iki dokum arasinda degisenler
"""
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import modbus  # noqa: E402

RANGES = {1: (0, 1300, 100), 2: (0, 400, 100), 3: (0, 1000, 50), 4: (0, 1000, 50)}
WIDE = {1: (0, 10000, 500), 2: (0, 10000, 500), 3: (0, 10000, 100), 4: (0, 10000, 100)}
UNITS = (0, 2, 3, 10, 100, 247, 255)


def _timeout(e):
    t = str(e)
    return "cevap vermedi" in t or "timed out" in t or "zaman" in t


def spans(addrs):
    """[3,4,5,9] -> '3-5, 9'"""
    out, a = [], sorted(addrs)
    i = 0
    while i < len(a):
        j = i
        while j + 1 < len(a) and a[j + 1] == a[j] + 1:
            j += 1
        out.append(str(a[i]) if i == j else "%d-%d" % (a[i], a[j]))
        i = j + 1
    return ", ".join(out)


def other_units(ip, port=502, log=print):
    found = []
    for u in UNITS:
        c = modbus.ModbusTCP(ip, port, u, 2.0)
        try:
            v = c.read(0, 10, func=4)
            found.append(u)
            log("unit %d cevap verdi: FC04 0-9 = %s" % (u, v))
        except (OSError, modbus.ModbusError, ValueError) as e:
            if not _timeout(e) and "kapandı" not in str(e):
                log("unit %d hata ile cevap verdi (%s)" % (u, e))
        finally:
            c.close()
    return found


def dump(ip, port=502, unit=1, log=print, ranges=None):
    c = modbus.ModbusTCP(ip, port, unit, 3.0)
    res = {"host": ip, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "fc": {}}
    try:
        for fc, (lo, hi, step) in (ranges or RANGES).items():
            vals, bad = {}, 0
            for a in range(lo, hi, step):
                try:
                    for i, v in enumerate(c.read(a, step, func=fc)):
                        vals[a + i] = v
                except modbus.ModbusError as e:
                    bad += 1
                    if _timeout(e):
                        c.close()
                        continue
                    if "bağlan" in str(e) or "kapandı" in str(e) or "cevap vermedi" in str(e):
                        c.close()
                    for one in range(a, a + step, 10):          # blok reddedildiyse 10'lu dene
                        try:
                            for i, v in enumerate(c.read(one, 10, func=fc)):
                                vals[one + i] = v
                        except modbus.ModbusError:
                            c.close() if "kapandı" in str(e) else None
            res["fc"][str(fc)] = vals
            nz = {a: v for a, v in vals.items() if v}
            log("FC%02d: %d adres okundu, %d tanesi sıfırdan farklı" % (fc, len(vals), len(nz)))
            if vals:
                log("       okunabilen aralıklar: %s" % spans(vals))
    finally:
        c.close()
    return res


def show(res):
    for fc in ("4", "3"):
        nz = {int(a): v for a, v in res["fc"].get(fc, {}).items() if v}
        if nz:
            print("\n== FC%02d register (adres: ham | işaretli/10) ==" % int(fc))
            for a in sorted(nz):
                v = nz[a]
                print("  %4d: %6d | %7.1f" % (a, v, modbus.as_signed(v) / 10))
    for fc in ("2", "1"):
        on = sorted(int(a) for a, v in res["fc"].get(fc, {}).items() if v)
        if on:
            print("\n== FC%02d aktif bitler (adres) ==\n  %s" % (int(fc), " ".join(map(str, on))))


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    if a[0] == "--diff":
        x, y = (json.load(open(p, encoding="utf-8")) for p in a[1:3])
        n = 0
        for fc in ("1", "2", "3", "4"):
            X, Y = x["fc"].get(fc, {}), y["fc"].get(fc, {})
            for k in sorted(set(X) | set(Y), key=int):
                if X.get(k) != Y.get(k):
                    print("FC%02d %5s: %s -> %s" % (int(fc), k, X.get(k), Y.get(k))); n += 1
        print("%d fark." % n)
        return
    wide = a[0] == "--genis"
    if wide:
        a = a[1:]
    res = dump(a[0], ranges=WIDE if wide else None)
    if wide:
        print("\n== Diğer unit id'ler ==")
        res["units"] = other_units(a[0])
    show(res)
    d = os.path.join(HERE, "kayitlar"); os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "modbus_dokum_%s_%s.json" % (a[0], time.strftime("%Y%m%d_%H%M%S")))
    json.dump(res, open(p, "w", encoding="utf-8"), indent=0)
    print("\nKaydedildi: %s" % p)


if __name__ == "__main__":
    main()
