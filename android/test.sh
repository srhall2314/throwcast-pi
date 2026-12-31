#!/bin/bash
# Runs the screen-app tests (test/AppsTest.java: the proxy, the keys and the store) and the feeds' tests
# (test/FeedsTest.java: level, test WAVs, sense) on a desktop JVM; they use no Android code. Needs a JDK; fetches org.json once (Android has its own copy built in).
set -euo pipefail
cd "$(dirname "$0")"
LIB=build/test-lib
JSON=$LIB/json-20240303.jar
mkdir -p $LIB build/test
if [ ! -f "$JSON" ]; then
  curl -fsSL --retry 5 -o "$JSON" https://repo1.maven.org/maven2/org/json/json/20240303/json-20240303.jar
fi
echo "3cf6cd6892e32e2b4c1c39e0f52f5248a2f5b37646fdfbb79a66b46b618414ed  $JSON" | shasum -a 256 -c - >/dev/null
javac -source 8 -target 8 -cp "$JSON" -d build/test $(find src/ai/instantcontext/kyle/frame/apps -name '*.java') test/AppsTest.java 2>&1 | grep -v "bootstrap class path\|^1 warning\|options were not recognized\|source value 8\|target value 8\|To suppress" || true
java -cp "build/test:$JSON" AppsTest
F=src/ai/instantcontext/kyle/frame/feeds
javac -source 8 -target 8 -cp "build/test:$JSON" -d build/test $F/Level.java $F/Wav.java $F/Sense.java $F/Wave.java $F/ModulesMessage.java test/FeedsTest.java 2>&1 | grep -v "bootstrap class path\|^1 warning\|options were not recognized\|source value 8\|target value 8\|To suppress" || true
java -cp "build/test:$JSON" ai.instantcontext.kyle.frame.feeds.FeedsTest
