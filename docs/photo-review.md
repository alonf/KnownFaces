# Private photo submission

The AI agent obtains the original using its source connector and uploads it through the KnownFaces connector. For a Ring event the agent must use its Ring camera permissions and match the still to the requested event. Camera and event metadata in KnownFaces are caller assertions. KnownFaces never contacts a camera or media URL. Continuous capture is off.

## Setup

The production review address is the same Azure HTTPS origin as the MCP endpoint. A link has the form `https://<site>/photos/<snapshot UUID>`. The same KnownFaces screen displays the clean preview with selectable numbered regions and owner labels after the authorized operator signs in with Entra. A stable link can outlive its data. Expiry, deletion, or local revocation removes access to metadata and image bytes. [Production setup, review gates and rollback](production-photo-release.md)

The browser uses `knownfaces.photo.view` for reads and requests `knownfaces.label` separately for owner edits. The agent uses its own OAuth client and independently gated read, intake, recognition, label and enrollment tools. Initial production configuration grants labeling explicitly and leaves enrollment disabled. Use an intake token without the label scope for the denied-edit test. The existing local management interface and historical visit roles continue on the home host.

For a standalone installation using `compose.yaml`, set `KF_REMOTE_POLICY_FILE` to the absolute path of the private policy and use the same Compose project name as the existing gallery. The remote override mounts that file read-only into the local app and the MCP service. After replacing the file atomically, recreate both containers to pick up the new file binding. This command preserves the named gallery volume. The managed home VM uses the installer and rollback procedure in the production runbook.

```sh
docker compose -f compose.yaml -f deploy/remote.compose.yaml --profile remote-mcp up -d --force-recreate knownfaces remote-mcp
```

## Upload contract

Call `submit_photo(imageBase64, eventId, capturedAt, cameraId?, recognize?)` over the existing OAuth-authenticated HTTPS MCP endpoint. Transfer the exact bytes programmatically as standard base64. Use a stable event key, the timezone-qualified capture time and optional source camera ID. Namespace event keys when one agent handles multiple producers. Preserve all three metadata values and the bytes for retries. A conflicting image or timestamp fails. Supply one JPEG or PNG, up to 4 MiB and 12 megapixels. URLs, attachment identifiers and data URI prefixes are invalid image inputs. Only consented references participate in matching. Intake alone returns a receipt. Intake plus recognition returns the observations and model results. No credential or image data is embedded in review links.

Use `knownfaces_app` for the private app address, `review_photo` for results and `preview_photo` for numbered observations. The remote photo screen requires the configured Entra account and browser client on every data request. Local administration keeps its existing session. Label a selected observation or an explicit box in orientation-corrected original pixels using `label_person`. Confirm ambiguous targets first. Label corrections and removals require the label grant. Enrollment via `enroll_face` separately requires a selected usable face, owner approval, subject opt-in and the enrollment grant. Reanalysis with `analyze_photo` preserves the snapshot and observation IDs. A label on a back-facing person creates no biometric reference.

The agent sends urgent alerts immediately. For ordinary events first call `submit_photo(recognize=false)`. Keep the original image and saved receipt. Pass the receipt snapshot ID and original event-received and photo-available timestamps to `prepare_photo_alert`. Send with the returned delivery key. Acknowledge the send with `photo_alert_delivery` using the receipt’s camera and event IDs. Keep an independent overall deadline in the caller. The default recognition budget is 10 seconds and the overall budget is 20 seconds. On timeout send the retained original and saved review link once, using the same delivery key. If recognition or the alert service is unavailable, use the agent’s own durable event deduplication and remaining deadline. Never send a second push solely for a late result.

Photos and derived observations expire on the home host. The local maintenance loop also runs when remote review is disabled. For immediate deletion use `python -m knownfaces.manage delete-ring-snapshot <snapshot-id> --apply` (historical CLI name). Consented references have independent withdrawal via `python -m knownfaces.manage forget <person-id> --apply`. Keep equivalent retention on backups.

## Actual ChatGPT acceptance

On the saved photo screen, select an existing person or choose **Draw a person box** and drag around the person. Keyboard users can choose **Enter box coordinates** and specify the region in original image pixels. Enter the label and choose **Save label**. This also works when recognition was off. The owner label appears on that observation in the app and in the MCP `review_photo` response. Selecting that observation again lets the owner correct the label.

The browser needs both delegated scopes `knownfaces.photo.view` and `knownfaces.label` for this edit. Grant labeling only to the configured owner's browser client using the production Entra preview with `--browser-label`, then apply its reviewed digest from the trusted workstation. Verify that only the single-user KnownFaces consent gains `knownfaces.label`. A view-only token can retrieve the photo and receives HTTP 403 on label submission. Labeling preserves biometric references. Correcting an observation to an existing authorized identity can change the supported sighting for that photo.

1. In the private connector, submit the synthetic 32 by 32 blue PNG below with a fresh event ID and the current UTC time. Keep the exact arguments for the retry. Save the snapshot ID and image revision. Open the returned review URL on the indicated network, sign in, and verify the blue image at that snapshot. The image has no people.
2. With only read, intake and recognition, attempt `label_person` with that snapshot ID and image revision, box `[1,1,8,8]`, revision zero, ownerApproved true and label `Synthetic test`. Verify a scope denial and zero manual observations. Repeat the original upload and compare IDs and counts.
3. After separate approval, ask the agent to retrieve exactly one consented Ring event photo via its own Ring connection. The caller needs access to the original bytes or a private attachment that it can read and encode. A rendered preview or a receiver-bound item URL alone cannot be submitted. Compare a locally computed source digest with the stored original if available. Repeat and check snapshot and observation IDs. Never reconstruct the pixels or ask for a public media link.

The Ring bridge implementation can include an inline JPEG up to 1 MiB when the requesting Ring client selects its own service identity. That identity and any camera check belong entirely to the agent's Ring connection. Its protected item URL alone is insufficient. The transfer requires the actual agent runtime to preserve the returned image bytes across the two tool calls. Seeing an image in chat does not establish byte-preserving transfer.

Synthetic PNG (base64):

```text
iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAMklEQVR4nO3NMQEAIBCAQLR/5zcCLr9xAeDAsOmu1mnwoYFqoBqoBqqBaqAaqAaqAeYBocYBP5Hq2DUAAAAASUVORK5CYII=
```

## Reviewing and correcting observations

Pending and failed photos stay in Needs review even when every current region has a confirmed name. Once analysis succeeds, unresolved observations determine queue membership. The screen offers **Wrong match** only for a displayed model suggestion. Rejecting a candidate through MCP preserves any confirmed owner name unless the owner supplies a replacement.

Before the home service updates, the workstation backup step restores the release's standalone gallery backup into a private temporary directory on the guest. It compares the restored bytes, checks SQLite integrity and foreign keys, and exercises a rolled-back sighting-index write on the scratch database. A failed restore stops the release before the backup receipt. To repeat the rehearsal, run `python3 scripts/verify_gallery_restore.py /path/to/closed/gallery.db` on the backup host with access to the private backup directory.

Open the app URL from `knownfaces_app` for the owner's Needs review and Recent collections. Follow the individual `reviewUrl` to return to the saved photo after sign-in. Each numbered region has an equivalent keyboard-selectable row. A face without a linked body has its own row.

- **Name or correct** saves an owner-provided label using `label_person`. A unique exact name in the authorized gallery may attribute the sighting to that identity. A new or ambiguous name stays an observation label.
- **Wrong match** uses `correct_photo_observation` with `reject` and the displayed candidate ID. Leave the replacement name empty for Unknown, or enter the owner's correction. **Not a person** uses `dismiss` for just the selected region and its linked face.
- **Undo correction** reverses the latest active edit on that target. Open **Dismissed observations** to restore a hidden region. MCP callers use the dismissed target ID and its current revision.
- Refresh the exact snapshot after a conflict. Supply the same request ID on network retries. Read the effective `result` and `identity` for each person and each unlinked face. The raw model evidence and edit journal stay on the home host. The service reconciles the distinct supported identities for that snapshot in the same transaction as the edit.

The release adds two home SQLite tables and indexes for correction lookup and review pagination. On first access it reconciles prior photo sightings from saved observations. Back up the gallery before an approved future rollout. Older service versions do not apply the decision journal. If rollback is necessary after live corrections, keep remote review closed until the journal-aware service and its sighting index are verified. Browser viewing still requires the dedicated view scope, and correcting also requires the owner's label scope. The gateway permits only the exact owner page-list reads and per-snapshot correction POST in addition to the existing review routes.

The PR workflow publishes the desktop, mobile and home screenshots and the actual MCP input schemas in the `synthetic-photo-review` artifact. The rendered test substitutes the external Entra client and uses signed fixture tokens against the real application routes.

### Releasing the photo pagination change

Use the reviewed **exceptional release** for the cursor route and home SQLite changes. Select the reviewed release on protected main and follow the existing backup, blocked-ingress publication, home verification and activation steps. [Single-operator release runbook](single-operator-release.md)

The gateway from `de2ab93` accepts UUIDs in collection GET paths. The updated gateway accepts both path formats and advertises signed-cursor support to the home service. With an older gateway, the updated home service returns a UUID handle for the same signed position. Handles live in the home database for 24 hours from last issuance and work across service restarts. Each lookup checks the owner, collection and current access to returned photos. With both components updated, new pages return signed cursors directly.

During rollback, a page already open can hold a cursor from the previous pairing. If it is rejected, reload the collection once to get a cursor for the running pair. As a smoke check, load the second page of both **Recent** and **Needs review**. The old home service retains its original requirement that a legacy anchor still be accessible.

### References from a reviewed photo

In **Needs review**, choose **Review people**, or open the exact photo link. Select the numbered person or face. A linked face and body share one row. A manual or partial-body region can carry a tag. If analysis is pending, an authorized agent can call `analyze_photo` on the saved snapshot before selecting a face.

**Save tag only** records the selected name. To enroll, select the exact usable face, enter the name, attest that the person opted in to using it for future recognition, then choose **Save tag and use face as reference**. For a confirmed tag, choose **Use as reference**. That click records the owner's approval of the selected face. Both decisions must come from people. A model match cannot supply either decision.

The MCP equivalent is `enroll_face` with exactly one saved person or face ID, the image and observation revisions, owner approval, subject opt-in and a stable request ID. Include an explicit owner label for the combined operation. A unique authorized library identity with that name can receive additional samples. Ambiguous names require resolution. To stop using a face, choose **Remove reference** or call `remove_face_reference`. The tag and original stay available under the snapshot retention policy. **Wrong match** and **Undo correction** affect the observation journal only.

The home policy and delegated token must both allow `knownfaces.enroll`. A combined tag and enrollment also requires `knownfaces.label`. Remote browser operations additionally require the owner-bound browser view grant. The existing production release profile keeps enrollment disabled. Enabling the feature for that installation requires a separately reviewed owner-specific browser/connector grant and home policy change. Use the exceptional release path for the review route and database changes.
