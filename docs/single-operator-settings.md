# Single-owner trust cutover for approval

The owner approves one main-only GitHub deployment environment. Both existing Azure writer identities accept only that environment’s OIDC subject. The release workflow uses one job in that environment for all write stages and verifies the approval comment against the reviewed manifest before its first Azure login. Another workflow on main would also need the owner to release a job into that environment to obtain either writer identity. [GitHub deployment reviews](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/review-deployments)

| GitHub environment | Current | Proposed |
| --- | --- | --- |
| `knownfaces-preview` | Main only, owner review, self-review prevented, six Azure settings | Keep the existing read-only client and main restriction. Add `KF_PUBLISH_TARGETS`. Remove the preview reviewer only after verifying the identity’s effective rights and the writer cutover. |
| `knownfaces-production` | Absent | Create with the sole owner reviewer, self-review allowed, administrator bypass disabled, and exactly one deployment branch rule for `main`. Set `KF_APPLY_CLIENT_ID` and `KF_PUBLISH_CLIENT_ID` to the respective existing KnownFaces client IDs. Set `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `KF_GROUP`, `KF_LOCATION`, `KF_SITE` and `KF_PUBLISH_TARGETS` from the verified private target record. |
| `knownfaces-apply` and `knownfaces-publish` | Main only, owner review, self-review prevented | Retain their existing reviewer rules. The revised workflow does not request either environment. Their old subjects cease to grant Azure access at cutover. |

For the deployed repository, the exact writer subject for **each** identity is `repo:alonf@554150/KnownFaces@1474745925:environment:knownfaces-production`. The preview identity uses the same immutable repository prefix with `:environment:knownfaces-preview`. A read-only inventory showed all three existing Azure credentials have name-only repository prefixes. The cutover therefore also corrects the preview prefix to match GitHub. [GitHub OIDC subject formats](https://docs.github.com/en/actions/reference/security/oidc#immutable-subject-claims) The issuer is `https://token.actions.githubusercontent.com` and the sole audience is `api://AzureADTokenExchange`. The two client IDs and their existing RBAC roles remain distinct. The trust Bicep updates the existing credential named `github-environment` on each of the three identities in place. [Azure federated credential update](https://learn.microsoft.com/en-us/cli/azure/identity/federated-credential#az-identity-federated-credential-update)

## Cutover from the trusted workstation

1. Review and merge the source through the existing PR process. Obtain separate authorization for the GitHub settings and Azure trust changes. Keep `KF_SINGLE_OPERATOR` disabled and `KF_PROTECTED_APPLY` unset. Stop and drain the legacy **KnownFaces Azure** workflow and disable it before changing trust. Previously issued Azure tokens can remain valid until expiry. Account for outstanding writer sessions before enabling the new flow.
2. In **Settings → Environments**, create and verify `knownfaces-production` exactly as above, including the administrator bypass setting. Recheck the protected main branch, preview identity’s effective inherited/direct permissions, data-plane and directory assignments, and any other assignments of the writer identities. The preview subject must only lead to read-only access. Keep private operator credentials and home SSH on the workstation.
3. Set `"productionWriterGate": true` in the existing private operator JSON and retain it for future trust reconciliation. From the clean reviewed checkout, obtain the trust what-if. This read-only preview can also run before the new GitHub environment exists. Apply verifies the owner gate before changing Azure trust. Inspect the record’s `subjects` table. Expect three in-place subject updates on the current target. Preview keeps its environment and both writers move to the owner gate. The command checks for alternate credentials before migration. Stop on an unexpected issuer, subject, audience, extra credential or resource change.

```powershell
$cfg = Join-Path $env:LOCALAPPDATA 'KnownFaces-Operator/operator.json'
$record = Join-Path (Split-Path $cfg) 'production-writer-trust.json'
python -m scripts.bootstrap_infra trust --config $cfg --record $record
if ($LASTEXITCODE -ne 0) { throw 'Trust preview failed' }
(Get-Content -Raw $record | ConvertFrom-Json).subjects | ConvertTo-Json
```

4. After reviewing and approving that **one-time IAM change**, substitute its printed digest. Apply updates the existing credentials and checks their effective trust. A partial update leaves the release disabled. Reinspect all three identities and obtain a fresh trust preview before retrying.

```powershell
$digest = Read-Host 'Reviewed trust digest'
python -m scripts.bootstrap_infra trust --config $cfg --approved $record --digest $digest
if ($LASTEXITCODE -ne 0) { throw 'Writer trust not verified. Keep releases disabled.' }
python -m scripts.bootstrap_infra trust --config $cfg --verify-only
if ($LASTEXITCODE -ne 0) { throw 'Gate or federated subjects differ. Keep releases disabled.' }
```

5. Apply the preview settings change, set repository variable `KF_RELEASE_OWNER_ID` to the owner's numeric GitHub account ID, and retain the initial settings fingerprint in `KF_OPERATOR_CHECK`. Enable `KF_SINGLE_OPERATOR=enabled` last. The resource ID and hashes in the Actions summary are publicly visible. Use the [release runbook](single-operator-release.md) for the single approval on each release.

To suspend releases, remove the enable variable, drain any active run, verify ingress and retain the protected writer trust. Returning to the legacy writer subjects requires a separately reviewed IAM rollback after restoring and verifying both legacy approval gates. Disabling a workflow or removing its secrets alone does not revoke Azure trust.
