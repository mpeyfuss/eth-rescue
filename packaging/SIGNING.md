# Signing setup

`desktop.yml` signs version tags, and manual runs with **sign** ticked. It reads every secret below from a GitHub environment named `release`.

## GitHub environment

Settings → Environments → New environment → `release`. Add yourself as a required reviewer and turn off "Allow administrators to bypass", so nothing is signed without your approval. Under deployment branches and tags, allow `v*` tags, plus any branch you want to try signing from.

Set each secret with `gh secret set NAME --env release`.

## Update key

```sh
uv run --extra desktop python packaging/release.py keygen
```

Commit the changed `update-config.json`, then run the two `gh secret set` commands it prints. Back up the key file and its passphrase: installed apps trust no other key.

| Secret | Value |
| --- | --- |
| `UPDATE_KEY` | The whole key file |
| `UPDATE_KEY_PASSPHRASE` | Its passphrase |

## macOS

1. Join the [Apple Developer Program](https://developer.apple.com/programs/enroll/).
2. Create a **Developer ID Application** certificate (not "Apple Distribution"). Xcode → Settings → Accounts → Manage Certificates is the easiest way.
3. In Keychain Access, export that certificate with its private key as a password-protected `.p12`.
4. In App Store Connect → Users and Access → Integrations, create a **team** API key with the Developer role. The `.p8` file downloads only once.

| Secret | Value |
| --- | --- |
| `APPLE_CERTIFICATE` | `base64 -i certificate.p12` |
| `APPLE_CERTIFICATE_PASSWORD` | The `.p12` password |
| `APPLE_API_KEY` | The whole `.p8` file |
| `APPLE_API_KEY_ID` | The key's ID |
| `APPLE_API_ISSUER_ID` | The issuer ID above the list of keys |

## Windows

Uses [Azure Artifact Signing](https://learn.microsoft.com/azure/artifact-signing/quickstart), where Microsoft holds the certificate. Individuals must be in the US or Canada.

1. Create a pay-as-you-go Azure subscription. The billing account's type must be Individual, with the name and address on your ID. (To sign as a company, use a company account.)
2. Create an Artifact Signing account, give yourself the Artifact Signing Identity Verifier role, and complete a Public Trust identity validation in the portal.
3. Create a **Public Trust** certificate profile.
4. In Microsoft Entra ID, register an app. Under Certificates & secrets → Federated credentials, add one for GitHub Actions: organization `mpeyfuss`, repository `eth-rescue`, entity type Environment, name `release`. No password is stored anywhere.
5. On the signing account, give that app the Artifact Signing Certificate Profile Signer role.

| Secret | Value |
| --- | --- |
| `AZURE_CLIENT_ID` | The registered app's client ID |
| `AZURE_TENANT_ID` | The directory ID |
| `AZURE_SUBSCRIPTION_ID` | The subscription ID |
| `AZURE_SIGNING_ENDPOINT` | The account's endpoint, such as `https://eus.codesigning.azure.net/` |
| `AZURE_SIGNING_ACCOUNT` | The signing account's name |
| `AZURE_SIGNING_PROFILE` | The certificate profile's name |

Linux AppImages have no OS-level signing. `SHA256SUMS` and the signed `update.json` cover them.
