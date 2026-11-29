# GitHub changes for owner approval

These settings apply to the existing KnownFaces installation after the reviewed PR reaches protected main. The production target is the App Service ARM resource ID in `KF_PUBLISH_TARGETS.production`. The release summary and artifact show that identifier. The repository and its Actions records are public. Private policy, addresses on the home network, image content and credentials stay out of both.

| Environment | Current configuration | Requested change |
| --- | --- | --- |
| `knownfaces-preview` | Branch `main` only, owner review required, self-review prevented, six Azure settings | Keep the branch restriction and the six values. Add `KF_PUBLISH_TARGETS`. Remove the reviewer so the read-only what-if can run immediately. |
| `knownfaces-production` | Absent | Create this GitHub environment for the one approval. Allow exactly the branch `main`. Require the owner as sole reviewer, permit self-review and disable administrator bypass. Add no environment secrets or Azure federation. |
| `knownfaces-apply` | Branch `main` only, owner review required, self-review prevented, no Azure settings | Keep the branch restriction, set the six apply values and `KF_PUBLISH_TARGETS`, and remove the duplicate reviewer. The workflow requests this environment only after it verifies the owner’s approval. |
| `knownfaces-publish` | Branch `main` only, owner review required, self-review prevented, only the target pin exists | Keep the branch restriction and target pin, set the six publisher values and remove the duplicate reviewer. Publisher login also follows approval. |

The six environment secrets are `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `KF_GROUP`, `KF_SITE` and `KF_LOCATION`. Set each client ID to the distinct, already federated KnownFaces identity for that environment. The other five values identify the same existing deployment. These OIDC logins require no password. Use the privately staged KnownFaces values.

## Cutover order

1. After owner authorization, check the existing access inventory. The preview identity must have only the read and provider what-if actions defined in `infra/bootstrap/permissions.bicep`. Check its direct, inherited and group assignments, data-plane assignments, directory roles and Graph application permissions. Confirm the preview GitHub subject can exchange tokens only for that read-only identity. The apply and publish identities retain their existing resource scopes and distinct environment subjects. A shared writer, extra write grant or additional federated trust blocks cutover. Verify this during setup and revisit it after any identity change.
2. Through the existing PR process, merge the reviewed workflow. Leave `KF_PROTECTED_APPLY` unset. Cancel stale or waiting Azure release runs while their current reviewer gates are intact, wait for termination, and disable **KnownFaces Azure** in Actions. Check for other workflows targeting the three environments before removing duplicate reviewer rules.
3. Under **Settings → Environments**, create the owner gate first and apply the table above. Set repository variable `KF_RELEASE_OWNER_ID` to the owner’s numeric GitHub account ID. Keep the existing `KF_OPERATOR_CHECK` for the initial settings fingerprint. The workflow rechecks effective settings after approval. Set repository variable `KF_SINGLE_OPERATOR=enabled` last.
4. Use the [release runbook](single-operator-release.md). GitHub-hosted runners handle CI and Azure. The authorized workstation already owns its private SSH and tenant access. The public repo receives neither a private runner nor an operator credential. PR merge rules, access administration and Azure roles are outside this change.

To disable the new flow, finish or cancel any active release, confirm ingress and remove the enable variable. Restore the three original main-only reviewer gates before re-enabling the legacy workflow.
