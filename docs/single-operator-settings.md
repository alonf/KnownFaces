# Single-operator environment changes for approval

Review this change separately from the workflow PR. Merging the source leaves single-operator mode disabled. The existing PR rules and Azure RBAC assignments are independent of these GitHub settings.

| GitHub environment | Current | Proposed |
| --- | --- | --- |
| `knownfaces-preview` | Main only, owner reviewer, self-review prevented. Six Azure settings. | Keep main only. Remove the reviewer. Keep the six settings, add the verified production pin and the existing private reader's OIDC client ID in `KF_OPERATOR_READ_CLIENT_ID`. |
| `knownfaces-apply` | Main only, owner reviewer, self-review prevented. No Azure settings. | Keep main only. Remove the reviewer. Set the six KnownFaces apply settings, the same production pin, and the existing private writer's OIDC client ID in `KF_OPERATOR_WRITE_CLIENT_ID`. |
| `knownfaces-publish` | Main only, owner reviewer, self-review prevented. Only `KF_PUBLISH_TARGETS` exists. | Keep main only. Remove the reviewer. Set the six KnownFaces publisher settings. Verify the existing pin by checking the destination at runtime. |
| `knownfaces-production` | Absent | Create the GitHub approval environment. Select only the branch `main`. Require the owner as its sole reviewer, permit self-review and disable administrator bypass. This environment holds no Azure credentials. Its approval authorizes only the downstream jobs bound to the displayed manifest. |

The six environment settings are `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `KF_GROUP`, `KF_LOCATION`, and `KF_SITE`. Use the corresponding existing KnownFaces managed identity for each client ID. The other five values come from the same verified KnownFaces production target. Each Azure federated subject must match its repository and environment. `KF_PUBLISH_TARGETS.production` is the site's full ARM resource ID. Existing GitHub secret values are write-only. Check their names on GitHub and verify their effective values inside the preflight jobs.

## Prerequisites for authorizing these changes

The three existing release identities cover the Azure stages. The private operator also needs a previously authorized OIDC path to inspect the effective site configuration, preview and reconcile the named Entra applications and single-user grants, and update the existing home installation over trusted SSH. Check the writer's existing authorization before enabling. Do not assign new directory roles as part of this cutover.

The private jobs require an existing isolated Linux x64 deployment executor with Git, Azure CLI, GitHub CLI, Python with Pydantic 2, PowerShell 7.2+, and a pinned SSH alias named `knownfaces-release`. `KF_OPERATOR_CONFIG` points to the private operator JSON **outside** the checkout. The guest uses passwordless sudo for the existing installer and on-host backup. Access to this executor and its SSH material must be restricted outside the repository to these protected-main deployment jobs. A publicly selectable runner label alone does not isolate it from PRs or unrelated workflows. Do not register the home gallery machine as a general Actions runner. Leave the feature disabled until an existing trusted execution path has been identified and verified.

## Apply only after owner approval

1. Merge the reviewed workflow through the existing PR process. Keep `KF_PROTECTED_APPLY` unset. While protections are still in place, cancel any pending legacy Azure run, wait for it to complete, and check there are no other queued, waiting or running releases. Never approve an old release to clear the queue.
2. In **Settings → Environments**, create and verify the owner gate first. Set the values from the table at environment scope. In **Settings → Secrets and variables → Actions → Variables**, configure `KF_RELEASE_OWNER_ID` to the owner's numeric GitHub account ID and `KF_OPERATOR_RUNNER` to the verified deployment executor. Leave the access-administration environments and PR rules alone.
3. Disable the legacy **KnownFaces Azure** workflow in Actions before removing its environment reviewers. Restrict each deployment environment to the exact branch `main`, remove its redundant reviewer as listed, and retain the separate owner gate. Check the OIDC subjects, protected main, runner isolation and the target resource ID. Set the repository variable `KF_SINGLE_OPERATOR=enabled` last.
4. Open the [release runbook](single-operator-release.md). To disable the new flow, first stop or finish any active deployment and verify the site's ingress state. Remove the enable variable and restore all three previous reviewer rules before re-enabling the legacy workflow. Leave the separate deployment and access administration identities in their existing scopes.

No environment setting or production permission is changed by the PR checks. Keep the settings change record and actual Azure identifiers in the private operator record.
