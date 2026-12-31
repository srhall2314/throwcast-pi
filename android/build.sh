#!/bin/bash
# Builds kyle-frame.apk with the plain SDK tools: no Gradle, no AndroidX.
# ./build.sh tv builds kyle-tv.apk: the same app, without asking to be Home (README.md, Android TV).
# Needs a JDK (17) and ANDROID_HOME with platforms;android-23 and build-tools;34.0.0.
set -euo pipefail
cd "$(dirname "$0")"
SDK=${ANDROID_HOME:-/opt/homebrew/share/android-commandlinetools}
BT=$SDK/build-tools/34.0.0
JAR=$SDK/platforms/android-23/android.jar
KEY=${KYLE_FRAME_KEY:-$HOME/.android/kyle-frame.keystore}
OUT=build
APK=kyle-frame.apk MANIFEST=AndroidManifest.xml
case "${1:-}" in
  "") ;;
  tv) APK=kyle-tv.apk OUT=build/tv ;;
  *) echo "Usage: ./build.sh [tv]" >&2; exit 1 ;;
esac
rm -rf $OUT && mkdir -p $OUT/classes $OUT/dex
if [ "${1:-}" = tv ]; then
  # Some TV sticks (TiVo Stream 4K) uninstall any app that can be Home, a second after it's installed.
  MANIFEST=$OUT/AndroidManifest.xml
  grep -v 'android.intent.category.HOME"' AndroidManifest.xml > $MANIFEST
  [ $(($(wc -l < AndroidManifest.xml) - $(wc -l < $MANIFEST))) = 1 ] || { echo "Expected one HOME line in AndroidManifest.xml" >&2; exit 1; }
fi

# javac's errors must stop the build: an APK without its classes would still sign and install.
javac -source 8 -target 8 -bootclasspath "$JAR" -classpath "$JAR" -d $OUT/classes $(find src -name '*.java') 2>&1 | { grep -v "bootstrap class path" || true; }
"$BT/d8" --min-api 23 --lib "$JAR" --output $OUT/dex $(find $OUT/classes -name '*.class')

# The speech engine's Java half (feeds/SpeechEngine.java), assets/kyle-speech.jar: our SherpaEngine with sherpa-onnx's
# Kotlin API (from its .aar), Kotlin's runtime and commons-compress's bzip2, shrunk by R8. Its native half and the
# models aren't in the APK: a screen with a mic downloads them the first time it listens (feeds/SpeechPack.java).
DEPS=.deps
mkdir -p $DEPS $OUT/speech/classes $OUT/speech/dex $OUT/assets
fetch() { # url, file, sha256
  if [ ! -f "$DEPS/$2" ] || ! echo "$3  $DEPS/$2" | shasum -a 256 -c - >/dev/null 2>&1; then
    curl -fsSL --retry 5 -o "$DEPS/$2" "$1"
    echo "$3  $DEPS/$2" | shasum -a 256 -c - >/dev/null
  fi
}
fetch https://github.com/k2-fsa/sherpa-onnx/releases/download/v2.0.4/sherpa-onnx-2.0.4.aar sherpa-onnx-2.0.4.aar 1a0408dd0b315e20c2f7a340476c56e5581e923f44e0dc38e9f7750640905efc
fetch https://repo1.maven.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/2.1.0/kotlin-stdlib-2.1.0.jar kotlin-stdlib-2.1.0.jar d6f91b7b0f306cca299fec74fb7c34e4874d6f5ec5b925a0b4de21901e119c3f
fetch https://repo1.maven.org/maven2/org/apache/commons/commons-compress/1.24.0/commons-compress-1.24.0.jar commons-compress-1.24.0.jar fbf2c5d275e513c08f4e4fb539726dbf3ac2142af956ba93efb983244f0c36bd
[ -f $DEPS/sherpa-onnx-2.0.4-classes.jar ] || (cd $DEPS && unzip -q -o -p sherpa-onnx-2.0.4.aar classes.jar > sherpa-onnx-2.0.4-classes.jar)
SPEECH_CP="$DEPS/sherpa-onnx-2.0.4-classes.jar:$DEPS/kotlin-stdlib-2.1.0.jar:$DEPS/commons-compress-1.24.0.jar"
javac -source 8 -target 8 -bootclasspath "$JAR" -classpath "$JAR:$OUT/classes:$SPEECH_CP" -d $OUT/speech/classes $(find speech -name '*.java') 2>&1 | { grep -v "bootstrap class path" || true; }
(cd $OUT/speech/classes && jar cf ../kyle-speech-classes.jar ai)
# Keep what the native library reaches by name (sherpa-onnx's classes, fields and methods) and our entry point.
cat > $OUT/speech/rules.pro <<'RULES'
-keep class ai.instantcontext.kyle.speech.SherpaEngine { *; }
-keep class com.k2fsa.sherpa.onnx.** { *; }
-dontobfuscate
-dontwarn **
RULES
java -cp "$BT/lib/d8.jar" com.android.tools.r8.R8 --release --min-api 23 --lib "$JAR" --classpath $OUT/classes \
  --pg-conf $OUT/speech/rules.pro --output $OUT/speech/dex \
  $OUT/speech/kyle-speech-classes.jar $DEPS/sherpa-onnx-2.0.4-classes.jar $DEPS/kotlin-stdlib-2.1.0.jar $DEPS/commons-compress-1.24.0.jar
(cd $OUT/speech/dex && zip -q ../../assets/kyle-speech.jar classes.dex)

"$BT/aapt2" compile --dir res -o $OUT/res.zip
"$BT/aapt2" link -o $OUT/base.apk --manifest $MANIFEST -I "$JAR" --min-sdk-version 23 --target-sdk-version 28 -R $OUT/res.zip -A $OUT/assets --auto-add-overlay
(cd $OUT/dex && zip -q ../base.apk classes.dex)
"$BT/zipalign" -f 4 $OUT/base.apk $OUT/aligned.apk

# Signed with the release key where it is (release.sh insists on it: installed copies update in place only from that key).
# Anyone else gets a key of their own, made once.
ALIAS=kyle-frame
if [ -f "$KEY" ]; then
  PASS=${KYLE_FRAME_KEY_PASS:-$(security find-generic-password -a kyle-frame -s "${KYLE_FRAME_KEYCHAIN:?set it, or KYLE_FRAME_KEY_PASS}" -w)}
else
  KEY=$HOME/.android/throwcast-dev.keystore PASS=throwcast ALIAS=dev
  if [ ! -f "$KEY" ]; then
    mkdir -p "$(dirname "$KEY")"
    keytool -genkeypair -keystore "$KEY" -storepass "$PASS" -alias dev -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Own build" 2>/dev/null
  fi
  echo "No release key here: signing with your own, $KEY." >&2
fi
export PASS
"$BT/apksigner" sign --ks "$KEY" --ks-pass env:PASS --ks-key-alias $ALIAS --out $OUT/$APK $OUT/aligned.apk
echo "$OUT/$APK"
