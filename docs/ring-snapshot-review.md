# Ring event review

KnownFaces receives a single event when an authorized agent asks. There is no event subscription or capture loop. The Ring receiver, recognition models, original JPEGs, embeddings and gallery run on the home network. The owner may request a scaled, marked preview in the authenticated chat. A review link opens the local UI, where the owner signs in normally.

## Configure once before an approved pilot

1. Register KnownFaces as a Ring media receiver and approve it on the test camera. Supply its own current media-scoped Ring bearer token at `/etc/knownfaces/receiver/ring-receiver-token`, readable by UID 10001. Mount the directory read-only. A credential manager can atomically rotate this file. The receiver reads it for each new handoff. An expired or withdrawn credential fails closed.
2. Serve the local UI on an owner-controlled HTTPS origin reachable on the home network or VPN. Keep port 8093 off the public MCP route. Configure the local process with `KF_REVIEW_POLICY` pointing to the same read-only policy as the remote process. The Hyper-V Compose definition supplies these mounts.
3. In a copy of the existing private policy, set `recognize_enabled` as desired and add the following optional `ring` object. The origins are exact allowlist entries. Supply real source IDs privately. The camera map here is independent of visit-inference roles.
4. After deployment approval, apply the private policy using the home installer’s Policy action. It atomically updates the UI's read-only policy and restarts the remote MCP. The local UI stays available. The initial read-only pilot and existing clients work with `ring` omitted. Remove a camera or permission and reload to revoke access, including with a previously issued token. The UI checks the snapshot owner, camera and expiry on every metadata and preview read.
5. After grant approval, use `python -m scripts.configure_entra --config <private-operator.json> --private-dir <private-connector-dir> --workflow-scopes intake recognize label enroll --apply` to reconcile the one operator's delegated client grant. Omit unwanted scopes from the list. An explicitly empty list restores read-only. The home policy independently enforces those scopes. Reauthorize the private connector for the new scopes. Use the existing private redirect and client credential.

```json
{
  "app_origin": "https://review.example.invalid",
  "bridge_origin": "https://ring.example.invalid",
  "receiver_id": "knownfaces-test",
  "cameras": {"synthetic-camera": "synthetic-location"},
  "permissions": ["intake", "label", "enroll"],
  "network": "home_or_vpn",
  "recognition_wait_seconds": 10,
  "alert_deadline_seconds": 20,
  "retention_days": 7,
  "max_snapshots": 256
}
```

## Agent workflow

- Call `knownfaces_app` for the app link. For an explicit photo request, call `submit_ring_photo(cameraId,eventId)` with the IDs from the Ring event. KnownFaces calls Ring’s `share_event_media` at its configured origin with the mapped location and its own receiver ID. It checks the bridge reply, expiry, exact item path, type, receiver authentication and a 4 MiB limit. A pending response can be retried with the same IDs. An intake-only caller gets a receipt. `recognize=false` requests an immediate saved receipt independently of inference.
- Use `review_ring_photo` for the latest results, `preview_ring_photo` for numbered boxes, and `reviewUrl` for the exact signed-in app view. Mention its network requirement. A face-only detection may supply a face-sized person box. A face with ambiguous body association appears in `faces` with a null person observation ID. Status describes model evidence, including a genuine empty detection, a person without a usable face, an unmatched face, a model match, and pending or failed processing.
- To label an owner-selected person, send the snapshot ID, image revision, observation ID and current observation revision to `label_ring_person`. For a missed person send an explicit integer box `[left,top,width,height]` in the orientation-corrected original pixels and revision zero. Scale from the displayed preview using the returned original width and height. Opening the review link performs only reads. If the target is ambiguous, show the numbered preview and ask which person before editing. Candidate boxes can be previewed as A–H without modifying the snapshot. New labels, corrections and removals require explicit approval. Set the label to null to remove it.
- `enroll_ring_face` requires a labeled observation with an associated usable face, fresh revision, separately attested subject opt-in, explicit operator approval and the enrollment scope. The authorized agent must obtain both attestations. A new gallery identity is created for that reference. `analyze_ring_photo` recomputes similarity against current opted-in references on the saved observations, preserving the original, human label and IDs. The Ring event never enters the legacy auto-enrollment or webhook pipeline.
- Send urgent alerts immediately through the agent's normal urgent channel, including when either MCP is unavailable. For ordinary alerts, pass the original receipt time and any known photo-availability time to `prepare_ring_alert`. Respect an independent overall deadline in the caller covering network transit and tool unavailability. Send the returned image (or the already available Ring photo), review link and status on `send_once`. Report “No match”, “No usable face” or “Recognition pending or unavailable” as appropriate. Treat every model match as a suggestion. No second push for a late result.
- Use the returned delivery key as the notification provider's idempotency key. After success call `ring_alert_delivery(delivered=true)`. If transport fails, recover the saved decision with `delivered=false` using the same event IDs. An uncertain downstream send can only be retried safely if that provider supports idempotent delivery. The home service records the decision and never sends the push.

## Data lifecycle

Rate limiting admits up to 30 Ring tool calls per minute per authenticated operator. Camera-sized JPEGs are limited to 12 megapixels. Photos expire after the configured number of days from capture. The local service periodically deletes expired originals, labels, faces and embeddings, even with remote recognition disabled. An individually consented gallery reference has its own lifecycle. Use `python -m knownfaces.manage delete-ring-snapshot <snapshot-id> --apply` for immediate removal, or `python -m knownfaces.manage forget <person-id> --apply` for gallery withdrawal. Omit `--apply` to preview. A tombstone prevents the same withdrawn event from being re-imported during its retention window. Apply the same retention/deletion policy to backups.

## Private connector acceptance

On a separately approved test deployment, grant only the test camera. Run the unmatched, back-facing, missed-box and two-person cases with consented test data. Check the actual chat preview and signed-in review URL. Check denied calls before adding each mutation grant. Confirm the agent sends exactly one ordinary notification and dispatches an urgent event while the MCP is unavailable. Record connector, receiver, sign-in and notification results separately from local synthetic tests.
