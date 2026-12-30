# AAV Apple release candidates

Team Equality Software LTD (N27RZ948MY). Both apps use com.equalitysoftware.agenticantivirus.
Use only the aav-apple-signing environment. Keep all repository-level Apple secrets absent.
Restrict this environment to the master branch, require a reviewer, and disable administrator bypass.
Before approval inspect the full dispatch SHA, workflow, dependencies and any other workflow referencing this environment.
Signing jobs execute code on the same machine as the temporary identities. Review code changes before granting access.

## Account holder setup

1. On Windows with Git for Windows, review and run scripts/aav/New-AppleSigningRequests.ps1 once.
   Save both local passphrases in your password manager. Back up the encrypted keys securely.
   Files are under %LOCALAPPDATA%\AAV-Apple-N27RZ948MY. Never commit this directory.
2. In Apple Developer Certificates, use the Apple-Distribution request for Apple Distribution
   and the Developer-ID-Application request for Developer ID Application. Upload only the matching
   .certSigningRequest. Download the issued certificates to the same private folder as
   Apple-Distribution.cer and Developer-ID-Application.cer respectively.
3. In Profiles, generate an App Store Connect distribution profile for the explicit AAV ID and
   the new Apple Distribution certificate. Save as AAV.mobileprovision in that private folder.
4. In Git Bash in that folder, export each identity. Enter passphrases only at the prompts.
   Use distinct high-entropy export passwords. The legacy P12 format here is for macOS import compatibility.
   
   ~~~bash
   set -eo pipefail
   umask 077
   for label in Apple-Distribution Developer-ID-Application; do
     openssl x509 -inform DER -in "$label.cer" -out "$label.pem"
     openssl x509 -in "$label.pem" -noout -subject -enddate
     openssl pkcs12 -export -legacy -inkey "$label.key" -in "$label.pem" -out "$label.p12"
   done
   ~~~

5. Only after verifying environment protection, configure these GitHub environment values.
   Use gh secret set with standard input for files, e.g. base64 -w0 Apple-Distribution.p12 | gh secret set AAV_IOS_P12_BASE64 --repo aliabdalla-maker/aepx-core --env aav-apple-signing
   Use the hidden interactive prompt for text secrets. Never send private material in a PR or chat.

| Environment secret | Source |
|---|---|
| AAV_IOS_P12_BASE64 | Base64 Apple-Distribution.p12 |
| AAV_IOS_P12_PASSWORD | iOS export password |
| AAV_IOS_PROFILE_BASE64 | Base64 AAV.mobileprovision |
| AAV_MAC_P12_BASE64 | Base64 Developer-ID-Application.p12 |
| AAV_MAC_P12_PASSWORD | macOS export password |
| AAV_NOTARY_APPLE_ID | Apple account email |
| AAV_NOTARY_PASSWORD | Dedicated Apple app-specific password |

Set the environment variable AAV_IOS_ADMOB_APP_ID to the verified iOS AdMob application ID.
Do not use the simulator sample ID. Do not reuse the account password for notarization.

## Verification

After review and merge, manually select one platform per run at the reviewed master SHA.
Check that the sign job actually ran. A skipped job is not proof of signing.
The macOS artifact is an Apple Silicon ZIP, not an Intel package or an Endpoint Security extension.
The iOS artifact is an exported IPA. Neither artifact is uploaded to an app store.
Apple notarization sends the macOS application to Apple. GitHub retains the candidate for three days.
Download only authorized artifacts. Check the signatures and test on a compatible device before distribution.
For a compromised credential, disable the workflow, revoke affected credentials in Apple and remove them from GitHub.
