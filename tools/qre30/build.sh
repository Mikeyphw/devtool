#!/usr/bin/env bash
# Hosted only, no Gradle or production signing key.
set -euo pipefail
sdk="$ANDROID_HOME"
bt="$sdk/build-tools/36.0.0"
jar="$sdk/platforms/android-36/android.jar"
out="$1"
mkdir -p "$out/classes" "$out/app-dex" "$out/test-dex" "$out/evidence"
javac -source 8 -target 8 -bootclasspath "$jar" -d "$out/classes" tools/qre30/Probe.java tools/qre30/FixtureApp.java tools/qre30/VisualActivity.java
"$bt/d8" --lib "$jar" --min-api 29 --output "$out/test-dex" "$out/classes/devtool/qre29/fixture/test/Probe.class"
"$bt/d8" --lib "$jar" --min-api 29 --output "$out/app-dex" "$out/classes/devtool/qre29/fixture/FixtureApp.class" "$out/classes/devtool/qre29/fixture/VisualActivity.class"
keytool -genkeypair -keystore "$out/fixture.jks" -storepass fixture-only -keypass fixture-only -alias qre29 -keyalg RSA -keysize 2048 -validity 7 -dname 'CN=QRE29 disposable fixture'
for role in app test; do
    mkdir -p "$out/$role-manifest"
    cp "tools/qre30/$role.xml" "$out/$role-manifest/AndroidManifest.xml"
    "$bt/aapt" package -f -M "$out/$role-manifest/AndroidManifest.xml" -I "$jar" -F "$out/$role.unsigned.apk"
    (cd "$out/$role-dex" && "$bt/aapt" add "$out/$role.unsigned.apk" classes.dex)
    "$bt/zipalign" -f 4 "$out/$role.unsigned.apk" "$out/$role.aligned.apk"
    "$bt/apksigner" sign --v4-signing-enabled false --ks "$out/fixture.jks" --ks-pass pass:fixture-only --key-pass pass:fixture-only --out "$out/evidence/$role.apk" "$out/$role.aligned.apk"
    "$bt/apksigner" verify "$out/evidence/$role.apk"
done
