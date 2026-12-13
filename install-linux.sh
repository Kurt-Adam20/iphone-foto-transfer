#!/usr/bin/env bash
# Installeert iPhone Foto Transfer voor de huidige gebruiker (Ubuntu/Debian).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
need=()
python3 -c "import gi; gi.require_version('Adw','1')" 2>/dev/null || need+=(python3-gi gir1.2-adw-1 gir1.2-gtk-4.0)
python3 -c "import venv" 2>/dev/null || need+=(python3-venv)
command -v ffmpeg >/dev/null || need+=(ffmpeg)
if [ ${#need[@]} -gt 0 ]; then
  echo "Nodig: ${need[*]}"
  echo "Installeer met: sudo apt install ${need[*]}"
  exit 1
fi
python3 -m venv --system-site-packages .venv
./.venv/bin/pip install -q -r requirements.txt
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/iphone-foto-transfer.desktop <<DESK
[Desktop Entry]
Type=Application
Name=iPhone Foto Transfer
Comment=Foto's en video's van je iPhone naar een USB-stick kopiëren
Exec=$PWD/start.sh
Icon=phone
Terminal=false
Categories=Graphics;Photography;
DESK
echo "Klaar. Start via het appmenu of ./start.sh"
