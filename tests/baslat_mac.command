#!/bin/bash
# Galaxy 7000 arayuzu - macOS baslatici (cift tiklayin)
cd "$(dirname "$0")" || exit 1

PY="$(command -v python3)"
if [ -z "$PY" ]; then
  echo "python3 bulunamadi. Terminalde su komutla kurun:  xcode-select --install"
  read -r -p "Kapatmak icin Enter..."
  exit 1
fi

# pyserial yoksa kullanici icin kur (seri konsol icin; internet gerekir)
if ! "$PY" -c "import serial" 2>/dev/null; then
  echo "pyserial kuruluyor..."
  "$PY" -m pip install --user pyserial 2>/dev/null || \
  "$PY" -m pip install --user --break-system-packages pyserial
fi

echo ""
echo "Bilgisayara IP verme ve DHCP icin yonetici yetkisi gerekiyor."
echo "Mac kullanici parolanizi girin (yazarken ekranda gorunmez):"
sudo "$PY" galaxy_gui.py
