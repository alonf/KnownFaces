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

Use `knownfaces_app` for the private app address, `review_photo` for results and `preview_photo` for numbered observations. The remote photo screen requires the configured Entra account and browser client on every data request. Local administration keeps its existing session. Label a selected observation or an explicit box in orientation-corrected original pixels using `label_person`. Confirm ambiguous targets first. Label corrections and removals require the label grant. Enrollment via `enroll_face` separately requires a selected usable face, owner approval, subject opt-in and the enrollment grant. Reanalysis with `analyze_photo` preserves the snapshot and observation IDs. A back-facing observation can supply a body example only for a participant with body matching explicitly enabled.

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

## Save tag and matching consent

In Needs review choose **Review people**, select one numbered person, or draw a missing person. **Adjust person box** changes the selected region. Enter a name or select an existing identity and use **Save tag**. The receipt shows Face and body, Face only, Body only, or Tag only. The same operation is available through `label_person`. The owner must resolve ambiguous people or duplicate names. Each save acts only on that observation.

In the private pilot, use the **MCP client (agent)** for the current photo. Ask it to open the review app for the rest. `knownfaces_app` returns the home URL and `review_photo` returns the exact photo URL. The agent passes the owner's name and selected observation to `label_person`. If two people fit the description, display the numbered preview and ask which person the owner means.

For a new consent record, pass `matchingConsent: true` only when the owner reports that the person agreed to face and body matching. Send a stable `requestId` and the current image and observation revisions. For a consent decision also send the selected person’s `consentRevision` from `review_photo.identityChoices`, or zero for a new person. A decision on any photo or through the home operator command advances that person’s revision. On a conflict, refresh the person and ask the owner before submitting another consent decision. Omit the consent field on ordinary saves. Use `matchingConsent: false` for explicit withdrawal. The same save accepts a body `box` and an optional `faceBox` measured in the orientation-corrected original. A face region alone does not demonstrate that a usable face exists. The result reports the confirmed label, sample types and reasons, with the exact review link.

The browser opens in **Needs review**. **Tagged** shows photos with at least one confirmed name. **Untagged** shows photos with no confirmed names and excludes photos marked bad. A model suggestion alone leaves a photo untagged. **All photos** includes every accessible photo. Filter by confirmed name, local calendar date or camera ID.

Open a thumbnail or choose **Review people**. **Next photo** finds the next older photo in the same collection matching the active filters, even after a refresh. A photo link opened independently starts with all accessible photos. The editor selects the only observation automatically. In a group it selects the sole owner-tagged observation if there is one. Opening a photo saves no edits.

Each **Next photo** click checks up to three pages. If more pages remain and none of the checked photos match, choose **Search older photos** to continue from the next unread page. The editor stays on the current photo until a match is found or the search reaches the end.

Use **Mark reviewed** for a synthetic test photo you have finished checking. It leaves Needs review and stays in Untagged if it has no confirmed name. Use **Mark as bad** for an unusable image. **Return to Needs review** restores a photo without changing retention.

In chat, “skip this photo” or “restore that photo” applies to the whole saved snapshot. The MCP client resolves the exact photo, asks for clarification if “skip” might refer to one person, and reads its `imageRevision` and `queueRevision` with `review_photo`. On an explicit owner instruction it calls `set_photo_review_disposition` with `bad` or `restore` and a fresh UUID `requestId`. Retry the same decision with the same arguments. A stale revision requires a fresh review. The existing label grant authorizes this change. The receipt includes the current queue state and exact review link. Tags, matching settings and access through All photos are preserved.

**Save tag** records one selected person. The consent checkbox reads the same participant record as MCP. Granting or withdrawing consent on a tag requires both existing label and enrollment permissions. Unchecking a recorded agreement and saving removes that identity's review references and preserves its manual tags. Legacy single-modality agreements are shown as partial. A save that leaves the checkbox untouched preserves that agreement.

On the trusted home host, record the participant’s opt-in and the owner’s delegated authorization once for the intended modalities. Run inside the MCP container with its installed policy. Supply its stable ID with `--identity` when names coincide. The trusted operator can still set either modality independently for existing installations.

```sh
docker exec -it knownfaces-home-mcp-1 python -m knownfaces.manage matching-consent --name "Example participant" --enable face body --subject-opted-in --owner-approved
```

Omit a modality to disable it and remove its saved review samples. Use an empty `--enable` to disable both. Full identity withdrawal uses the existing `forget` preview and apply. An explicit legacy face enrollment still requires its enrollment grant. The single-save workflow does not require changing live Entra grants. Labels without a matching authorization remain tags. The home database records analysis decisions and corrections through snapshot retention.

### Private body model

Use the GEFF authors’ LTCC CAL checkpoint from their [trained weights](https://github.com/bar371/GEFF#trained-model-weights). Keep it outside the repository. The converter verifies the original SHA-256, loads tensor weights with restricted deserialization, and compares OpenCV and PyTorch outputs. Use CPU PyTorch 2.7.0, torchvision 0.22.0, NumPy 2.2.6, ONNX 1.18.0, and OpenCV 4.12.0.88. Run `python -m scripts.export_body_model ltcc-checkpoint.pth.tar cal-ltcc.onnx` and run `python -m scripts.install_body_model --model cal-ltcc.onnx --connection <private-guest-connection.json>` from the trusted workstation to install the verified ONNX file at `/data/models/cal-ltcc.onnx` in the existing private volume. The service verifies the published build fingerprint. A missing or unusable model yields a reason and leaves tag and face operations available.

Gu et al. train against clothing cues. CAL inference uses RGB, a resized body crop and its horizontal flip. The score is cosine similarity, not a probability. Close runners-up, overlapping crops, insufficient light and face/body disagreements preclude a body suggestion. The thresholds are conservative operating choices; outdoor night and cross-outfit accuracy remain empirical. Record misses and corrections using separate events. A future clip could yield a sharper face and several consistent views of the same track. Compare best still versus short clip for the same consented events, including unknowns and track switches, before adding video intake. [Paper and video benchmark](https://arxiv.org/abs/2204.06890)

Undo on a region edit restores the selected person’s previous geometry and face association. It does not re-enroll removed samples or revert consent. The home service keeps the undo evidence with the snapshot under the same retention policy. Sparse gallery filters examine up to three pages per action; **Load more photos** continues from the last page.

## Recognition after an alert deadline

The MCP client keeps the current two calls. Save the original with `submit_photo(recognize=false)`. For an ordinary identification alert, call `prepare_photo_alert` with that receipt's snapshot ID, original timezone-aware event receipt time and photo availability time. The save itself starts analysis when the caller has the recognition grant, because the agent usually reaches the second call after the event deadline. The second call then returns the finished result and still requests recognition if none is recorded. Set `photo_review.analyze_on_save` to false in the policy to analyze only on request. Send urgent alarms immediately. To request analysis again, call `analyze_photo` on the saved snapshot.

A zero remaining budget releases the original and review link immediately, with the saved result when analysis already finished. An authorized request creates a durable home-side job even then. Read `review_photo.analysis.state` for waiting, analyzing, not_run, failed or complete, and `status` for the effective result. Detector misses report no_person_detected. Only the original alert claim drives delivery. Preserve its delivery key on retries. The worker retries processing errors up to three total attempts, recovers interrupted requests on startup, and never scans historical pending photos for backfill.

Analysis reads the delivered pixels up to 1920 on the long side and enlarges up to four person regions to find small faces. A weakly detected face counts only inside a person. A face shorter than 24 pixels on a side, or with a detection score below 0.7, stays visible for tagging. It is not compared and cannot become a reference; the tag outcome then reads **Face too small or unclear for a reference**. A still that the source resized to another aspect ratio distorts faces. Request each camera's own ratio and its largest size from the source.

Home MCP container logs under `photo_analysis` record the snapshot UUID and a hash of the caller-supplied event ID. For a new event, compare the submitted, prepare_alert, started, detected and finished records. Times on prepare_alert are ages in seconds from the two supplied timestamps, plus remaining budget. Retry errors record the exception type. Verify one delivery, the saved link and the terminal review result on the same snapshot.
