#!/bin/zsh
# Baut fundus.apk (Android-Hülle) ohne Gradle, nur mit JDK und Android SDK im Benutzerordner.
# Adresse: web.public_url aus config.yaml (Tailscale Serve, nur im eigenen Tailnet erreichbar).
# Danach auf dem Handy (Tailscale an) laden: <public_url>/app.apk (oder per In-App-Updater).
set -e
cd "${0:A:h}"

# JDK suchen (~/.local/jdk-17 wie bei Pot, dann ~/Library/Android/jdk, dann java_home)
if [[ -z "${JAVA_HOME:-}" || ! -x "$JAVA_HOME/bin/javac" ]]; then
  for cand in "$HOME/.local/jdk-17/Contents/Home" "$HOME/Library/Android/jdk/Contents/Home"; do
    if [[ -x "$cand/bin/javac" ]]; then
      export JAVA_HOME="$cand"
      break
    fi
  done
  if [[ -z "${JAVA_HOME:-}" ]] && /usr/libexec/java_home >/dev/null 2>&1; then
    export JAVA_HOME="$(/usr/libexec/java_home)"
  fi
fi
[[ -n "${JAVA_HOME:-}" && -x "$JAVA_HOME/bin/javac" ]] || { echo "Kein JDK gefunden (javac fehlt)."; exit 1; }

SDK="$HOME/Library/Android/sdk"
if [[ -d "$SDK/build-tools/35.0.0" ]]; then
  BT="$SDK/build-tools/35.0.0"
else
  BT=$(ls -d "$SDK"/build-tools/* 2>/dev/null | sort -V | tail -n 1)
fi
if [[ -f "$SDK/platforms/android-35/android.jar" ]]; then
  JAR="$SDK/platforms/android-35/android.jar"
else
  JAR=$(ls "$SDK"/platforms/android-*/android.jar 2>/dev/null | sort -V | tail -n 1)
fi
[[ -x "$BT/aapt2" && -f "$JAR" ]] || { echo "Android SDK (build-tools / platform) fehlt unter $SDK."; exit 1; }

ABLAGE="$HOME/Library/Application Support/fundus"
OUT=build
rm -rf $OUT && mkdir -p $OUT/res $OUT/classes $OUT/assets "$ABLAGE"

# Adresse & App-Version aus config.yaml bzw. fundus/__init__.py
ADRESSE=$(cd .. && .venv/bin/python -c "from fundus.config import get_config; print(get_config()['web'].get('public_url') or '')" 2>/dev/null)
[[ "$ADRESSE" == https://*.ts.net* ]] || { echo "web.public_url in config.yaml fehlt (Tailscale-Adresse, https://….ts.net)"; exit 1; }
ADRESSE=${ADRESSE%/}
print -r -- "$ADRESSE" > $OUT/assets/adresse.txt

VER_CODE=$(cd .. && .venv/bin/python -c "from fundus import APP_VERSION_CODE; print(APP_VERSION_CODE)")
VER_NAME=$(cd .. && .venv/bin/python -c "from fundus import APP_VERSION_NAME; print(APP_VERSION_NAME)")

ADRESSE="$ADRESSE" VER_CODE="$VER_CODE" VER_NAME="$VER_NAME" ../.venv/bin/python - <<'PY'
import os
from pathlib import Path
from urllib.parse import urlparse

u = urlparse(os.environ["ADRESSE"])
host = u.hostname or ""
port_attr = f'android:port="{u.port}"' if u.port else ""
manifest = Path("AndroidManifest.xml").read_text(encoding="utf-8")
manifest = (
    manifest.replace("FUNDUS_HOST", host)
    .replace("FUNDUS_PORT_ATTR", port_attr)
    .replace("FUNDUS_VERSION_CODE", os.environ["VER_CODE"])
    .replace("FUNDUS_VERSION_NAME", os.environ["VER_NAME"])
)
Path("build/AndroidManifest.xml").write_text(manifest, encoding="utf-8")
PY

# Symbole aus mac/symbol.swift (gleiches Zeichen wie die Mac-App)
cp -R res $OUT/res-quelle
for dichte groesse in mdpi 48 hdpi 72 xhdpi 96 xxhdpi 144 xxxhdpi 192; do
  mkdir -p $OUT/res-quelle/mipmap-$dichte
  swift ../mac/symbol.swift $OUT/res-quelle/mipmap-$dichte/ic_launcher.png $groesse
  swift ../mac/symbol.swift $OUT/res-quelle/mipmap-$dichte/ic_launcher_vordergrund.png $(( groesse * 9 / 4 )) vordergrund
done

# Ressourcen, Code, dex
$BT/aapt2 compile --dir $OUT/res-quelle -o $OUT/res.zip
$BT/aapt2 link -o $OUT/fundus-roh.apk -I "$JAR" --manifest $OUT/AndroidManifest.xml -A $OUT/assets $OUT/res.zip
"$JAVA_HOME/bin/javac" -source 8 -target 8 -Xlint:-options -classpath "$JAR" -d $OUT/classes src/ch/fundus/app/*.java
$BT/d8 --min-api 26 --lib "$JAR" --output $OUT $(find $OUT/classes -name '*.class')
(cd $OUT && zip -q fundus-roh.apk classes.dex)
$BT/zipalign -f 4 $OUT/fundus-roh.apk $OUT/fundus-ausgerichtet.apk

# Signieren: Schlüssel einmalig erzeugen und behalten (sonst lassen sich Updates nicht installieren)
KS="$ABLAGE/android.keystore"
PW="$ABLAGE/android.passwort"
if [[ ! -f "$KS" ]]; then
  openssl rand -base64 24 > "$PW" && chmod 600 "$PW"
  "$JAVA_HOME/bin/keytool" -genkeypair -keystore "$KS" -storepass "$(cat $PW)" -keypass "$(cat $PW)" \
    -alias fundus -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=fundus" >/dev/null 2>&1
  chmod 600 "$KS"
fi
$BT/apksigner sign --ks "$KS" --ks-pass file:"$PW" --ks-key-alias fundus --out fundus.apk $OUT/fundus-ausgerichtet.apk
$BT/apksigner verify fundus.apk
rm -rf $OUT
echo "Fertig: $PWD/fundus.apk (v$VER_NAME / code $VER_CODE, $ADRESSE)"
echo "Auf dem Handy (Tailscale an) öffnen: $ADRESSE/app.apk"
