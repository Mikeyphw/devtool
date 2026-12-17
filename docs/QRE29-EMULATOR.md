# QRE29 reviewed Android environment (fresh only)

The hosted acceptance workflow provisions API 29 and 36 Google APIs x86_64
images and builds tiny signed Devtool-owned APKs without Gradle. Each job
runs in a fresh loopback-only Linux network namespace with KVM; it never
uses an attached physical device. The review binds the exact checkout,
SDK components, signed APKs, configuration and explicit single-case roster.
A private AVD is created, booted, inspected, installed, exercised and cleaned
up under the existing local qualification reservation. An interrupted
private directory is refused rather than adopted or deleted automatically.

After the workflow completes, independently observe the exact commit,
run and attempt from a checkout containing that commit:

```sh
python -m devtool.qualification_emulator_hosted observe --repository Mikeyphw/devtool --commit COMMIT --run RUN_ID --attempt ATTEMPT --sdk "$ANDROID_HOME"
```

The observer requires both successful matrix jobs, the named successful
steps, provider artifact ID/digest and exact upload-job identity, an
unexpired downloadable archive, matching embedded source/attempt/job and
APK manifest/signature/byte identities. A rerun supersedes the previous
attempt. The verification SDK must contain build-tools 36.0.0.

The reviewed descriptor records measured runtime components, not a claim
that an arbitrary runner or image is equivalent to an independently
qualified earlier environment. This first adapter deliberately refuses
historical reuse and never grants physical-device or release qualification.
Actual hosted execution must pass before QRE29 can be called qualified.
