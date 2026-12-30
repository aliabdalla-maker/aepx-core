# Monetisation: trial, subscription and ads

The owner set these requirements on 18 Nov 2026:

- **Trial:** 30 days free, with AdMob in the apps and AdSense on the web, at a 100% ad rate.
- **Price:** £4.99 per month, per user or per device. Each tenant chooses which (`PUT /v1/licence/settings`).
- **After payment:** 95% fewer adverts (ad rate 0.05). Pacing is deterministic, at exactly 1 in 20 opportunities. It is implemented the same way on the server (`AdGate`), the web (`AdPacer`), Android (`AdPacer.kt`) and iOS (`AdPolicy.Pacer`).
- **After the trial without payment:** one of three tenant-chosen policies:
  - `paywall_console_keep_protection` (default)
  - `free_with_full_ads`
  - `lock_all`, which stops endpoint protection and needs explicit acknowledgement

**Never show ads** on approval, containment, threat-warning, quarantine-review, sign-in, payment or audit screens.

## Identifiers in `ads-config.json`

The JSON configuration is the source of truth for configured identifiers, not proof of ownership or store association.

- The configured Android AAV app is `ca-app-pub-2980680946304710~7542745688`, package `com.equalitysoftware.agenticantivirus`, with eight mapped units.
- The legacy app ending `2617421798` is documented in the JSON as associated with MariaTV. Do not use it for AAV or the IDE companion without verified ownership and correct app association.
- No verified iOS mapping is recorded. Do not reuse Android identifiers for iOS.
- AdSense has a publisher client but no configured slots.

## Release gates before turning ads on

Both networks remain disabled. Do not enable live serving until all applicable gates pass:

1. Verify each app ID, store package, platform and ad unit format in the AdMob console.
2. Verify consent, privacy disclosures, applicable tracking permissions and store review requirements.
3. Test using official test IDs; never request live ads in automated tests.
4. Verify eligible AdSense site approval and actual slot IDs; never reuse AdMob units as web slots.
5. Verify app-ads.txt and ads.txt on the appropriate public domains.
6. Test that advertising failure, consent denial and ad display cannot interrupt security operations. Review app-open, incident-list and interstitial placements before approval.
7. Review the documented lock_all policy for endpoint protection continuity; any commercial policy change requires owner approval.
8. Obtain independent release audit and explicit owner approval before enabling live serving.

Do not commit credentials or signing keys. Record evidence without secrets.
