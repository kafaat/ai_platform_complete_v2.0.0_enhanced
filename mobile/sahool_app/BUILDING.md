# Build the mobile app

Use Flutter **3.38.9 / Dart 3.10**, Java 17, and the committed `pubspec.lock`.
Android uses Gradle 8.13 / Android Gradle Plugin 8.12.1 and minSdk 24 (Android 7.0 or later;
Flutter 3.38.9's migrator rewrites a literal minSdk of 16-23 in place during a build). iOS requires
macOS, Xcode, CocoaPods, and iOS 13 or later. Android and iOS projects are generated
from the official Flutter templates and adapted for the actual plugins.

```bash
flutter pub get --enforce-lockfile
flutter analyze
flutter test
flutter build apk --debug --no-pub
```

A clean Android debug build also needs, besides Flutter and the Gradle wrapper:

- network access to `jitpack.io` (a plugin dependency resolves from it), besides the
  repositories `android/settings.gradle` declares (Google Maven, Maven Central and
  the Gradle Plugin Portal);
- Android SDK packages downloaded from `dl.google.com`: the platform for the app's
  compileSdk (36 in the measured build; plugins may compile against older
  platforms, and the measured host had platforms 33 to 36 installed), the NDK
  version Flutter selects (`flutter.ndkVersion`), and CMake 3.22.1.

Gradle does not verify dependency checksums in this project (no
`gradle/verification-metadata.xml`). The `jitpack.io`, SDK and CMake needs were
measured by a debug build of `c7ee2b49` (lab receipt 1825-apk-v1,
unified-local-lab #542), which left the tracked tree unchanged; that build used
JDK 21, while Java 17 above is the version CI pins. A build with platform 36 alone
was not measured.

CI builds an Android debug APK in addition to analysis/tests. A debug build is
not a signed store release. Android release signing is deliberately unconfigured;
set the operator's release keystore through the normal Gradle signing mechanism.
For iOS, select the registered bundle identifier, signing team and provisioning
profile in Xcode before a signed device/archive build.

The generated identifiers are `com.sahool.sahool_app` (Android) and
`com.sahool.sahoolApp` (iOS). Register these exact identifiers in your Firebase
project, or update the native identifiers to the existing provisioned app before
supplying its configuration. Place real files at:

- `android/app/google-services.json`
- `ios/Runner/GoogleService-Info.plist`

These files and signing material are excluded from git. Builds can omit Firebase
configuration; push then remains dormant. Android applies Google Services only
when the real file exists; the iOS build copies its plist when supplied. The iOS
entitlement uses `APS_ENVIRONMENT` from the Debug/Release xcconfig. Enable Push
Notifications for the registered App ID and configure the real APNs credentials
in Firebase. No synthetic provider configuration or signing keys are shipped.

Camera, location, notification, and biometric permissions are declared for the
existing features. Requests remain subject to OS/user permission. Android uses
`FlutterFragmentActivity` and an AppCompat launch theme for `local_auth`.

Endpoint configuration uses the existing `API_URL`, `WS_URL` and `SAHOOL_ENV`
Dart defines; production requires HTTPS/WSS. Local HTTP is only appropriate for
an explicit development build and a corresponding debug network configuration.

The compiled-in defaults (`lib/config/app_config.dart`) are
`https://api.sahool.ye` and `wss://api.sahool.ye` with `SAHOOL_ENV=prod`. That
host does not resolve, so a binary built without overrides cannot reach any
backend and nothing fails at build time. Every non-debug build (release or
profile `apk`, `appbundle`, `ipa`, `web`) must pass both endpoints explicitly:

```bash
flutter build appbundle --release --no-pub \
  --dart-define=API_URL=https://<operator-api-host> \
  --dart-define=WS_URL=wss://<operator-api-host>
```

A git-tracked `--dart-define-from-file` that sets both keys is equivalent.
`tests_v9/test_mobile_release_build_requires_endpoint_defines.py` scans the
workflows, the scripts under `mobile/` and `scripts/`, and this file, and fails
on any non-debug `flutter build` that omits either define or passes the
unresolvable default. Debug builds are exempt. The defaults themselves are an
owner product decision and are not changed here.

The September 13 local validation includes Flutter analysis and all 80 Flutter
tests. Android SDK/Xcode builds, a signed install, background notification delivery
and a real FCM/APNs receipt on a handset still require their respective runners
and provisioned accounts; source analysis does not certify them.

## Optional audio consultation

The field workspace call entry is disabled by default. Native Android/iOS
builds opt in with `--dart-define=SAHOOL_REALTIME_CALL_ENABLED=true`; server voice
admission must also be explicitly enabled. Calls use the current authenticated
field context and require separate audit/voice consent and a microphone action.
Leaving the page or foreground ends the session. Reconnection never re-enables
capture. Video and data messages are not used.

The pinned LiveKit SDK requires Flutter 3.38/Dart 3.10, connectivity_plus7 and
device_info_plus12; intl0.20.2 matches Flutter localization constraints. Kotlin2.2,
AGP8.12.1 and Gradle8.13 satisfy the Android plugin toolchain floor. The Gradle
all-distribution SHA was retrieved from the official distribution checksum URL.

The committed pre-feature pubspec.lock must be replaced only with the actual
Flutter3.38.9 CI solver output; no lock entries have been invented. Until the
solver, analysis, tests and debug APK build pass, this change is a source candidate.
Actual handset microphone/reconnect and TURN/weak-network acceptance remain open.
