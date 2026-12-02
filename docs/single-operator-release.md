# Release from protected main

One owner dispatches and approves the release. GitHub-hosted jobs handle Azure. An outbound command on the trusted workstation handles the private steps. Allow a maintenance window from the ingress block through activation. The local gallery service continues to use its existing Docker volume.

## What to click

For a reviewed update that preserves separately approved owner-only browser enrollment, set `ownerEnrollmentPolicySha256` in the private workstation operator configuration to the SHA-256 of the policy file saved during that approval. The operator compares the installed bytes with that pin, verifies the owner-specific browser and connector consents before backup and after the home update, and stops on drift. The migration and default configuration continue to require enrollment disabled. The update performs no directory writes.

1. Complete the separately reviewed [GitHub settings change](single-operator-settings.md). Open **Actions → KnownFaces production release → Run workflow**. Select **main**. For the first upgrade from `42f7523`, select **migration**. For ordinary releases after cutover use [Release KnownFaces](routine-release.md). Leave **baseline** blank in normal use. Click **Run workflow**.
2. Open the run **Summary**. Check the full SHA against the reviewed main commit and compare the ARM resource ID with your private `KF_PUBLISH_TARGETS.production`. Check both the ZIP package hash and the expected running gateway SHA-256, existing-settings fingerprint, sanitized blocked-stage Azure what-if and exact activation switches. Migration also displays the proposed directory diff. The reviewed transition adds labeling to the owner’s existing read, intake and recognition grant. It adds the browser photo-view scope and dedicated SPA. The migration compares both the diff and its full Graph-state fingerprint with the previously reviewed live preview. [Reviewed Entra migration](https://github.com/alonf/KnownFaces/pull/3) Enrollment stays disabled.
3. Copy the run ID, release SHA and manifest digest. Click **Review deployments → knownfaces-production**, paste the full `approve <digest>` line into the comment, and select **Approve and deploy**. You may approve your own dispatch. An edited digest, different owner, moved main or rerun attempt fails the gate. The single **Deploy approved production release** job runs in this environment. Its approved OIDC subject is the sole GitHub subject Azure accepts for either writer. The apply identity repeats the what-if with ARM permission validation. The publisher proves it can reach the pinned package destination.
4. Run the workstation command below while this run is active. Watch **backup → block → publish → home → activate**. A failed or absent workstation receipt stops the next stage. Each receipt wait is bounded to one hour. The same job checks a fresh activation what-if, reapplies its digest check, opens the site, then probes public discovery, MCP authentication, the browser entry, anonymous image and metadata denial, and closed admin routes. Each successful discovery, sign-in entry and authentication-denial probe must report the approved gateway code SHA-256 in `X-KnownFaces-Gateway-SHA256`. The gateway calculates it at startup from the loaded module. The package hash separately identifies the uploaded ZIP.

## What to run on the trusted workstation

Use PowerShell 7 and the existing operator sessions for GitHub and Azure. The workspace needs Git, OpenSSH, the Azure and GitHub CLIs, and a Python environment with the KnownFaces requirements. The Hyper-V connection record must come from the trusted host. The command builds a private SSH configuration from its address and pinned host key. The guest SSH key remains on the workstation or in its local SSH agent.

From the public source checkout, after approval, run the following. Enter the three values copied from the **same** run.

```powershell
$run = Read-Host 'Approved Actions run ID'
$sha = Read-Host 'Approved full main commit SHA'
$digest = Read-Host 'Approved manifest digest'
$cfg = Join-Path $env:LOCALAPPDATA 'KnownFaces-Operator/operator.json'
$conn = 'C:\Temp\knownfaces-connection.json'
git fetch origin main
if ($LASTEXITCODE -ne 0 -or (git rev-parse origin/main) -ne $sha) { throw 'Reviewed main SHA differs' }
git switch --detach $sha
if ($LASTEXITCODE -ne 0) { throw 'Cannot select the reviewed checkout' }
python -m scripts.production_operator --config $cfg --connection $conn --run $run --digest $digest
if ($LASTEXITCODE -ne 0) { throw 'Check the run and the private recovery record before continuing' }
```

The command verifies your account, the exact checkout, run, owner approval, target and both completed identity checks. It checks the publisher’s container-scoped grant through the existing operator account. Migration compares fresh Graph reads with the displayed diff and checks the installed home baseline. Effective App Service settings and diagnostics are inspected privately and compared with the approved fingerprint and revision. A mismatch stops before backup.

It then saves the installed policy, home SHA and gateway baseline privately and takes an integrity-checked SQLite backup on the guest. Only after this succeeds does GitHub block ingress and publish and verify the immutable package. During migration the workstation checks the blocked site, revalidates the original Graph digest, applies the reviewed access changes, updates the container and installs the compatible policy. During a routine release it updates the home image with the existing policy and makes zero Graph calls.

Before reporting success, the workstation checks the running images and health, the exact installed SHA, the original volume and the policy mounted by both services. It repeats the blocked-site check. The two receipts are commit statuses attributed to the operator and bound to the run, SHA, stage and approval digest. Only the sanitized settings/revision hashes go to GitHub. The public workflow can read receipts. It has no path to initiate a workstation command. [GitHub commit statuses](https://docs.github.com/en/rest/commits/statuses)

Save the successful run URL and its `effective-baseline` artifact privately. The next release normally obtains the previous successful release’s fingerprint automatically. If the artifact has expired or the site was deliberately rolled back, use the fingerprint from the independently verified recovery record in the **baseline** dispatch field. It appears in the plan and is checked again against the live site.

## If a release stops

- **Before backup or blocking:** inspect the first failed job. For OIDC failures check the named environment subject, client and target values. For permission validation failures inspect that identity’s existing assignments. For a directory mismatch, compare the private `graph-before.json` against the displayed migration diff. Correct and review the expected migration if necessary. Dispatch a new run with the corrected plan. An approval never transfers between runs.
- **After blocking:** leave the site closed. The workstation record is next to `operator.json` in `release-<run-id>`. The guest backup is in `/var/backups/knownfaces/<run-id>/`. For a failed or partial directory change, use a fresh Graph preview against `policy-before.json` and compare the remaining changes with `graph-before.json`. Recover through a newly reviewed plan. Do not retry a stale Graph digest.
- **If activation, its public checks, or the later phone access checks fail:** check the live public-access setting. A missing or different running fingerprint fails the release even when the routes respond correctly. The workflow disables public ingress on a failed smoke check. Compare the run’s approved package and code hashes with the deployed package configuration before starting a fresh reviewed run. When the workflow cannot confirm closure, including after a hard cancellation, run the following from the authorized workstation. Verify the resource ID against the approved target before running the update.

```powershell
$c = Get-Content -Raw -LiteralPath $cfg | ConvertFrom-Json
$siteId = "/subscriptions/$($c.subscription)/resourceGroups/$($c.resourceGroup)/providers/Microsoft.Web/sites/$($c.siteName)"
az resource update --ids $siteId --set properties.publicNetworkAccess=Disabled --only-show-errors -o none
if ($LASTEXITCODE -ne 0 -or (az resource show --ids $siteId --query properties.publicNetworkAccess -o tsv) -ne 'Disabled') { throw 'Public ingress closure unconfirmed' }
```

If publication fails after ingress closes and before the directory or home changes, start a fresh migration from the blocked site. On the trusted workstation, run `python -m scripts.azure_release operator-check --target production-blocked` with the production target variables. Use its `settings_sha` as the new dispatch’s **baseline**. After approval, add `--recover-from <most-recent-blocking-run-id>` to the workstation command. The workstation saves the approved manifest as `release-<run-id>/release.json`. Keep that directory for every blocking attempt. For older runs, place a privately saved `release.json` from the reviewed artifact there. Recovery verifies its digest against the owner’s GitHub approval even after the artifact expires. Each recovery records its predecessor and verifies each transition back to the original active gateway. The command verifies the original owner approval, matches the blocked package to that run and verifies the saved active gateway against its approved settings digest. It then takes a fresh guest backup. If a comparison fails, keep ingress closed and inspect the private recovery records.

For a home rollback with the new image installed, restore the old policy **first**, then its compatible image. Inspect the installed commit on the guest and use that SHA for the Policy action.

```powershell
$record = Join-Path (Split-Path $cfg) "release-$run"
$sshConfig = Join-Path $record 'ssh_config'
$oldSha = (Get-Content -Raw (Join-Path $record 'home-before.json') | ConvertFrom-Json).commit
$user = (Get-Content -Raw $conn | ConvertFrom-Json).user
$current = (ssh -F $sshConfig knownfaces-release 'sudo -n cat /opt/knownfaces-home/current/commit').Trim()
if ($LASTEXITCODE -ne 0 -or $current -notmatch '^[0-9a-f]{40}$') { throw 'Unknown installed commit' }
$guest = @{Mode='Existing'; SshHost='knownfaces-release'; SshConfigFile=$sshConfig; SshUser=$user; Apply=$true}
if ($current -eq $sha) {
    & ./infra/home/Deploy-KnownFaces.ps1 @guest -Action Policy -Release $current -PolicyPath (Join-Path $record 'policy-before.json')
    & ./infra/home/Deploy-KnownFaces.ps1 @guest -Action Update -Release $oldSha
} elseif ($current -ne $oldSha) { throw 'Unexpected guest release. Leave ingress blocked.' }
```

Use `gateway-before.json` for the [reviewed gateway and grant rollback](production-photo-release.md#rollback-without-deleting-gallery-data). Keep the gallery volume attached. Restore the database only for separately verified corruption. Apply the gallery retention policy to private backups.

## Production acceptance

### Resume a migration that stopped at the activation preview

If a previous activation reclosed ingress after a failed public smoke check, an unanswered access check or a verified sign-in interruption, keep the original production run in `$prior`. Add `--reclosed-run <failed-activation-run-id>` to the workstation **preview** command below. The dispatch inputs bind the recovery to that run’s approved plan and successful closure. Use the new run and approval digest for the home and access commands.

Use the most recent reclosed activation of this release. An unanswered timeout requires the timeout message and a complete history with no access receipt for that run. A browser interruption requires exactly one owner-issued failure receipt reporting that the private window closed during sign-in before the access probe. Run 46399415037 predates that distinction. Its owner sign-in traceback and the exact historical failure status were reviewed together. Recovery recognizes only that specific legacy status on the timed-out run. A failed protected read, conflicting receipts or an unexplained failure requires investigation with ingress blocked.

Set `$sid` to the existing unexpired synthetic snapshot UUID and have both accounts available **before approval**. The 20-minute access window starts when the public smoke check passes. Start the access command immediately. Keep each private Edge window open until PowerShell reports that both reads completed. If Edge closes while waiting for sign-in the verifier opens one fresh window for the same account. If it closes again the activation fails and ingress recloses. The next activation requires a fresh preview and owner approval and repeats both account checks.

In this state public access is Disabled, the web default is Allow, SCM is Deny and the production settings digest must match the previously approved active settings. Azure what-if can display generated .NET/MySQL defaults, a synthesized access rule, and redacted-before app settings. Both previews compare these with the expected configuration. After a fresh home check, package verification and what-if comparison, the workflow sends one PATCH to the pinned site to set `properties.publicNetworkAccess` to `Enabled`. It leaves the package, web configuration, home and directory intact.

OAuth discovery and the anonymous `POST /mcp` share one 180-second activation deadline. Either request can retry a 403 when the gateway fingerprint is absent and App Service supplies its `x-ms-forbidden-ip` header. Discovery can also retry a 404 with no fingerprint. Logs record only the presence of the Azure header. Discovery must return 200 with the canonical resource, and MCP must return 401 with a Bearer challenge. Both responses must carry the approved gateway fingerprint. A wrong fingerprint fails immediately. If the Azure denial persists through the deadline, activation fails and ingress recloses.

Use **Resume verified KnownFaces activation** only when the original production run passed publication and home verification, failed its activation comparison, and skipped opening ingress. The workstation needs the original private recovery directory. GitHub needs that run's reviewed artifact and original owner approval. Both checkouts must be clean, with reviewed release tooling on protected main. The package, home revision and compiled Bicep must match the installed release.

On the trusted Windows workstation, set `$cfg` and `$conn` as above and `$prior` to the interrupted run ID. Install Playwright in the workstation Python environment (`python -m pip install playwright`) and have Microsoft Edge available. Prepare a synthetic snapshot for the access checks, or submit it through the actual connector once discovery opens. Have the owner and an unauthorized test account available for sign-in. No tokens or snapshot IDs go into the dispatch.

```powershell
$inputs = python -m scripts.resume_operator preview --config $cfg --connection $conn --prior-run $prior
if ($LASTEXITCODE -ne 0) { throw 'Home verification or Azure what-if failed' }
$inputs | gh workflow run resume-activation.yml --ref main --json
```

Open the resulting run and inspect the target, installed release, package and activation what-if. Approve **knownfaces-production** using the exact comment in its summary. On the same checkout set `$run` to the new run ID and `$digest` to the new approval digest. After approval:

```powershell
python -m scripts.resume_operator home --config $cfg --connection $conn --prior-run $prior --run $run --digest $digest
```

The workstation checks the current home image, gallery volume and mounted policy while ingress is blocked. It requests the sign-in page and all four browser assets through the running home MCP service, and checks that anonymous metadata and preview requests return 401. If the page returns 500, check that UID 10001 can traverse `/app/knownfaces/static` and read its packaged files. Correct the home image and repeat the loopback check before dispatching activation.

The workflow verifies the existing blob, rechecks the exact plan, and opens ingress. When **Verify running fingerprint and anonymous denial** passes, set `$sid` to the synthetic snapshot UUID. Run the following command and sign in to the two isolated Edge sessions when prompted:

```powershell
python -m scripts.resume_operator access --config $cfg --prior-run $prior --run $run --digest $digest --snapshot $sid
```

The owner must receive the exact snapshot metadata and a JPEG preview. The other signed-in account must receive 401 or 403 on both reads. The negative session signs in with OpenID Connect and tries the resource scope silently. If Entra refuses consent, the probe checks that both routes reject the sign-in token and reports this separately from rejection of a delegated access token. A failed sign-in or network error cannot pass. The workstation sends only a run-bound status. A failed check or a missing access result after 20 minutes triggers ingress closure. For a cancelled runner, use the explicit Azure closure check above. Preserve the prior gateway and gallery backup.

After a successful approved deployment, refresh the actual ChatGPT connector. Submit a synthetic photo twice and compare snapshot and observation IDs. Open its exact link on the owner’s phone with Wi-Fi and VPN off. Verify signed-out and signed-in unauthorized requests for **both metadata and image** are denied. Only after these pass, submit one separately approved Ring still through the agent. An approved label must leave enrollment unchanged. Record these results separately from CI and the automated HTTPS probes.
