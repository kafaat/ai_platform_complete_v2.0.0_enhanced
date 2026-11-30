# ADR-0039 — The iOS app's minimum deployment target is iOS 15.5

- **Status:** Accepted (owner decision, 29 November 2026); implemented in source by PR #1689 (merge `ed596d26`), which carried the change first proposed in #1686.
- **Date:** 2026-11-29
- **Scope:** the Flutter mobile app `mobile/sahool_app`, iOS build only (Android is unaffected).
- **Origin:** [#1686](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1686) (closed as superseded) → [#1689](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1689) (merged).

## Context

Until #1689 the iOS project declared a minimum of iOS 13.0. #1686 raised the
CocoaPods platform in `mobile/sahool_app/ios/Podfile` from `13.0` to `15.5` and
added `CLANG_ALLOW_NON_MODULAR_INCLUDES_IN_FRAMEWORK_MODULES = 'YES'` to every
pod target. Its description gives the reason as CocoaPods and Xcode
compatibility of the `mobile_scanner` and `firebase_messaging` plugins
(`mobile/sahool_app/pubspec.yaml` pins `mobile_scanner: ^5.1.1` and
`firebase_messaging: ^15.0.2`). That reason is the PR author's; no iOS build runs
in this repository's CI (no workflow builds iOS), so it is recorded here as
stated, not as measured.

The owner accepted the 13.0 → 15.5 raise when reviewing #1686, on the condition
that the Xcode project and the Flutter framework plist were raised with it:
#1686 had changed only the Podfile, leaving
`Runner.xcodeproj/project.pbxproj` and `Flutter/AppFrameworkInfo.plist` on 13.0.
#1686 was then closed as superseded and its change was carried by #1689, whose
final round aligned all three files. #1689 merged without recording this
decision anywhere under `docs/adr/`; this ADR records it after the fact
(review finding `FRONTEND-1689-MINOR-FOLLOWUPS-01`).

## Decision

The minimum supported iOS version of `mobile/sahool_app` is **iOS 15.5**. The
value is declared in four places, and all of them must state the same version:

| File | Setting | Value |
|---|---|---|
| `mobile/sahool_app/ios/Podfile:2` | `platform :ios` | `'15.5'` |
| `mobile/sahool_app/ios/Podfile` (`post_install`) | `IPHONEOS_DEPLOYMENT_TARGET` for every pod target | `'15.5'` |
| `mobile/sahool_app/ios/Runner.xcodeproj/project.pbxproj` (Debug, Release, Profile) | `IPHONEOS_DEPLOYMENT_TARGET` | `15.5` |
| `mobile/sahool_app/ios/Flutter/AppFrameworkInfo.plist` | `MinimumOSVersion` | `15.5` |

`AppFrameworkInfo.plist` is the `Info.plist` of the `App.framework` that Flutter
builds from the Dart code; it is kept equal to the app's deployment target so the
framework and the app do not declare different minimums. It was checked when this
ADR was written and already reads `15.5` (aligned by #1689), so nothing was
changed there.

A later change to the minimum is a new decision: it updates all four places
together and supersedes this ADR.

## Consequences

- (−) **Devices that cannot run iOS 15.5 can no longer install new builds:**
  every device limited to iOS 13.x, 14.x or 15.0–15.4. Hardware that stops at
  iOS 15 (for example iPhone 6s/6s Plus, iPhone SE (1st generation), iPhone 7
  and iPod touch (7th generation)) is still supported if it updates to 15.5 or
  later; only devices that stay below 15.5 are dropped. Builds already installed
  keep working but receive no further updates through the store.
- (−) No usage data for iOS versions below 15.5 was examined before the
  decision; the size of the dropped population is unmeasured.
- (+) The app can take plugin versions whose iOS pods require 15.5, which is the
  reason #1686 gave for the change.
- (−) `CLANG_ALLOW_NON_MODULAR_INCLUDES_IN_FRAMEWORK_MODULES = 'YES'` on all pod
  targets relaxes a module-hygiene check for every pod, not only the two named
  plugins. It came with the same change and is recorded here so that removing it
  is a deliberate decision.
- (−) Nothing in CI builds iOS, so a later edit that changes one of the four
  places without the others would not fail any check; the table above is the
  reference to compare against.
