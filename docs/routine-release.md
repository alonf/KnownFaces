# Release KnownFaces

## Ordinary release

1. Open **Actions → KnownFaces CI** and check that the push to protected main is green. A green PR check alone is insufficient.
2. Open **Actions → Release KnownFaces → Run workflow**, select **main** and **deploy**, and click **Run workflow**. This dispatch is the owner's approval. The run reports the site, commit and live gateway fingerprint.
3. For an Azure-only change, that completes the release. For a change to the home app too, install the same SHA after the edge succeeds. Run this from a clean trusted workstation checkout containing the release tools:

   ```powershell
   python -m scripts.routine_home <full-main-SHA>
   ```

The workstation uses the pinned SSH host key in `C:\Temp\knownfaces-connection.json`, the existing private operator configuration and its GitHub session. It downloads the Linux/amd64 app image from that SHA's successful CI run, checks the archive hash, Docker image ID and revision, and replaces the local and MCP containers under the guest deployment lock. It preserves the named volume, policy and listener. CI exports the tested app image. The Microsoft relay binary remains on the existing guest.

The edge identity can read and write blobs in one private package container. It has no App Service configuration, ingress, deployment, Graph or SSH permissions. The loader checks package bytes against the expected hash and compares the new gateway's security-sensitive code against the pinned migration gateway before loading it. Routine gateway differences are limited to the release stamp and bounded relay timeout. Routine home differences cover recognition, alert formatting and CSS. Changes to browser JavaScript, authentication, public routes, storage, schema, dependencies, pipeline code and unknown paths require exceptional review. CI exercises the previous home with the new edge and the previous edge with the new home using an actual synthetic saved photo.

Azure releases have no dependency on a workstation action or a home rollout. The HTTP smoke still checks the existing service via Relay, including discovery, the MCP challenge, photo access denials and the running fingerprint. An offline upstream fails verification. The workflow never waits for an operator to update it.

## Rollback

Select **Release KnownFaces → Run workflow → main → rollback** to restore and probe the preceding verified package. Each deployment first verifies the current package, stages a candidate using the blob's ETag and probes it before recording it as good. A failed probe restores and verifies the prior package and fails the run. A lost runner leaves an eight-minute trial that expires on the edge. If verification of the restored package also fails, inspect the site and relay and use the [exceptional recovery procedure](single-operator-release.md#if-a-release-stops). For a home rollback, run the same workstation command with the last healthy compatible SHA. CI artifacts are retained for 30 days. Preserve a private copy of the currently installed image and verified recovery records for longer recovery windows. The old image is retained on the guest.

## Activate the installed photo-review release

The migration published the gateway and installed the home app and policy. From a clean trusted checkout at the current green protected main, run:

```powershell
$d = Join-Path $env:LOCALAPPDATA KnownFaces-Operator
python -m scripts.installed_operator --config "$d/operator.json" --connection C:/Temp/knownfaces-connection.json
```

This command dispatches **Release KnownFaces → activate-installed** as the configured owner. It checks the guest containers over pinned SSH, effective policy, gallery volume, Azure settings and live Entra consent and reports the result to that run automatically. Add `--run <id>` to attach to an activation already dispatched in Actions. The workstation only reads production. The hosted preview verifies protected main CI, the historical release and latest closure, immutable target and package, and a fresh Azure what-if. The writer verifies the blob and Relay, repeats the what-if, opens ingress and probes the running fingerprint, OAuth discovery, MCP challenge, signed-out metadata and preview, admin and original media. If the open or smoke step fails the workflow closes ingress and verifies the closed state.

Installed activation requires two owner-specific browser consents on their respective resources: exactly `openid profile` on Microsoft Graph and `knownfaces.photo.view` on KnownFaces. Tenant-wide consent fails this check. If fresh sign-in requests additional consent such as `offline_access`, stop at the consent screen and review that permission separately.

For an Entra preflight failure, inspect both dedicated clients for an additional consent, including tenant-wide consent or consent for another resource. Preserve live grants until the operator authorizes the specific correction. After reconciliation dispatch again. Diagnose security failures before retrying. Keep the existing gallery, package, synthetic snapshot and recovery records.

### One-time activation identity binding

Use `infra/bootstrap/installed-activation.bicep` in the existing identity resource group. Supply the existing apply identity name, repository name, numeric repository and owner IDs, and the immutable subject prefix from `gh api repos/OWNER/REPO/actions/oidc/customization/sub`. Review that the what-if adds only the named federated credential. It matches the exact reusable writer workflow on main, the immutable repository and owner, and the environment subject. Set the `KF_ACTIVATION_CLIENT_ID` variable in `knownfaces-preview` to the existing apply identity client ID. The reusable writer checks the caller, manual event, owner and protected branch before login. The exceptional workflow keeps its original protected environment. Remove the temporary `installed-activation` credential and variable after cutover. Existing Azure roles and directory permissions suffice.

### Acceptance

Retry the existing synthetic event through the actual connector with the original event key, capture time and identical image bytes. Compare snapshot and observation IDs. Open its exact HTTPS link on the owner's phone over cellular with VPN off. CI exercises signed tokens for the wrong owner, client and scope and checks both routes for revoked and expired snapshots. The interactive second-account session is optional. Use one real event only after synthetic acceptance and specific owner authorization.

## One-time settings for separate cutover approval

- Keep the existing preview, apply and publish identities and protected migration environment. Keep all routine switches off through migration. Create a separate main-only GitHub environment named `knownfaces-routine`, without a reviewer gate. Keep `KF_RELEASE_OWNER_ID` pinned to the operator. Existing repository main protections apply.
- On the trusted workstation, review `infra/routine-access.bicep` against the existing production resource group. Its only additions are a private `routine` container, a dedicated user-assigned identity with the environment's immutable OIDC subject, the existing package read/write role on that container and container read access for the existing site identity. Azure what-if and apply are separate operator actions. Use the existing approved site and verify the exact subject prefix from GitHub:

  ```powershell
  $c = Get-Content -Raw (Join-Path $env:LOCALAPPDATA 'KnownFaces-Operator/operator.json') | ConvertFrom-Json
  $prefix = gh api "repos/$($c.repository)/actions/oidc/customization/sub" --jq .sub_claim_prefix
  $argsForArm = @('--subscription',$c.subscription,'-g',$c.resourceGroup,'--template-file','infra/routine-access.bicep','--parameters',"siteName=$($c.siteName)","repositorySubject=$prefix")
  az deployment group what-if @argsForArm
  # Only after comparing the target and approving these changes
  az deployment group create @argsForArm --query properties.outputs
  ```

- Set environment secrets `KF_ROUTINE_CLIENT_ID` and `KF_ROUTINE_STORAGE_ID` from the reviewed Bicep outputs; set `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `KF_GROUP`, `KF_SITE` and `KF_PUBLISH_TARGETS` to the same verified destination as the production environment. Check that this identity has exactly the container-scoped package role and no additional IAM or directory access.
- Set environment variables `KF_ROUTINE_BASE` to the full **installed exceptional release SHA** and `KF_ROUTINE_ROOT` to its **approved ZIP SHA-256**. Set `KF_ROUTINE_POLICY_BASE` to the reviewed protected-main workflow revision after reconciling all intervening changes against that installed baseline. This pin controls eligibility for future changes. Set repository `KF_COMPAT_BASE` to that same commit for future mixed-version CI. Set repository `KF_ROUTINE_ENABLED=enabled` last. On first use the workflow verifies the live baseline before creating its release record. A new exceptional baseline requires fresh pins. Keep the old container/package data for recovery.
- To suspend routine delivery, disable the routine workflow, drain active runs and revoke the routine federated credential. Keep the verified blobs and site read grant so restarts can recover the last good package.
