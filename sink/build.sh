#!/bin/sh
# Сборка AudioSink.jar (dex) для app_process на Станции 1 (Android 6, API 23).
# Нужны: JDK (javac, jar), Android SDK (platforms/android-*/android.jar, build-tools/*/d8).
set -eu
cd "$(dirname "$0")"
SDK=${ANDROID_SDK_ROOT:-$LOCALAPPDATA/Android/Sdk}
ANDROID_JAR=$(ls -d "$SDK"/platforms/android-*/android.jar | tail -1)
D8=$(ls -d "$SDK"/build-tools/*/d8.bat "$SDK"/build-tools/*/d8 2>/dev/null | tail -1)
rm -rf out && mkdir -p out/classes out/dex
javac --release 8 -Xlint:-options -encoding UTF-8 -cp "$ANDROID_JAR" -d out/classes AudioSink.java
"$D8" --release --min-api 23 --lib "$ANDROID_JAR" --output out/dex out/classes/*.class
(cd out/dex && jar cf ../../AudioSink.jar classes.dex)
echo "built: $(pwd)/AudioSink.jar"
