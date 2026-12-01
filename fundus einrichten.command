#!/bin/bash
# Baut «Fund.app» in diesem Ordner (eigenes Fenster, Symbol im Dock) und legt sie ins Dock.
# Der Server selbst läuft weiter als LaunchAgent «ch.fundus.serve» auf Port 8100.
# Nach Änderungen an mac/ oder nach dem Verschieben des Ordners einfach nochmals ausführen.
set -e
cd "$(dirname "$0")"
FUND="$(pwd)"
APP="$FUND/Fund.app"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if ! command -v swiftc >/dev/null; then
  echo "Zum Bauen fehlen die Entwicklerwerkzeuge von Apple."
  echo "Bitte im Terminal «xcode-select --install» ausführen und danach dieses Skript nochmals öffnen."
  exit 1
fi

osascript -e 'tell application id "ch.fundus.app" to quit' >/dev/null 2>&1 || true

echo "Baue Fund.app …"
rm -rf "$FUND/fundus.app" "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$TMP/fund.iconset"
swiftc -O -target "$(uname -m)-apple-macos13.0" mac/main.swift -o "$APP/Contents/MacOS/Fund"

for s in 16 32 128 256 512; do
  swift mac/symbol.swift "$TMP/fund.iconset/icon_${s}x${s}.png" $s
  swift mac/symbol.swift "$TMP/fund.iconset/icon_${s}x${s}@2x.png" $((s * 2))
done
iconutil -c icns "$TMP/fund.iconset" -o "$APP/Contents/Resources/fund.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>ch.fundus.app</string>
  <key>CFBundleName</key><string>Fund</string>
  <key>CFBundleDisplayName</key><string>Fund</string>
  <key>CFBundleExecutable</key><string>Fund</string>
  <key>CFBundleIconFile</key><string>fund</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.6.0</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>FundusPort</key><string>8100</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
PLIST
codesign --force --sign - "$APP"
touch "$APP"

# Ins Dock legen (nur wenn noch nicht drin)
if ! defaults read com.apple.dock persistent-apps 2>/dev/null | grep -q '"bundle-identifier" = "ch.fundus.app"'; then
  defaults write com.apple.dock persistent-apps -array-add \
    "<dict><key>tile-data</key><dict><key>file-data</key><dict><key>_CFURLString</key><string>file://$APP/</string><key>_CFURLStringType</key><integer>15</integer></dict></dict></dict>"
  killall Dock
fi

open "$APP"
echo "Fertig: Fund liegt im Dock und öffnet sich im eigenen Fenster."
