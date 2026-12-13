## ADDED Requirements

### Requirement: Exact event photo intake and review
The service SHALL require an authorized caller to upload one bounded original, persist the original once, and return snapshot identity, capture metadata, stable marked people and authenticated review links.

#### Scenario: Source media is unavailable
- **WHEN** the exact event photo is unavailable
- **THEN** the agent reports the source failure or pending state without submitting a substitute image or media URL

#### Scenario: Same event is retried
- **WHEN** the agent retries a saved event
- **THEN** it receives the same snapshot and observations

### Requirement: Owner-approved observation changes
The service SHALL distinguish person detection, face evidence, model matches and owner labels. It SHALL validate orientation-corrected pixel coordinates, image identity, snapshot ownership, explicit approval and reference consent.

#### Scenario: Back-facing visitor
- **WHEN** the owner selects a person without a usable face
- **THEN** an editable observation label can be recorded without creating a reference

#### Scenario: Reanalysis after consented enrollment
- **WHEN** the caller compares the saved observations again
- **THEN** model results are updated separately from labels without duplicating the snapshot or creating another event

### Requirement: One notification per event
The notifying agent SHALL use bounded deadlines, send at most one ordinary push per event and dispatch urgent alerts immediately.

#### Scenario: Slow recognition
- **WHEN** recognition misses the budget
- **THEN** the agent sends one pending alert and does not send a late follow-up


### Requirement: Independent connector permissions
The service SHALL accept image bytes with an intake grant independently of the source, and SHALL leave source access and exact event selection to the agent. It SHALL NOT store a source credential, fetch a submitted URL or require a camera allowlist for uploads.

#### Scenario: Intake without tagging
- **WHEN** an authorized agent saves a synthetic image and attempts to label a region without a label grant
- **THEN** the upload returns the signed-in review link and the edit is denied without changing observations

#### Scenario: Replay conflict
- **WHEN** a caller reuses an event key and source camera with different original bytes or a different capture time
- **THEN** the service rejects the conflicting submission and retains the first snapshot

#### Scenario: Recognition budget expires after intake
- **WHEN** the caller has saved the photo and the recognition budget expires
- **THEN** the caller sends the retained original image and exact saved review link once, even when recognition never started

### Requirement: Internet photo review
The service SHALL provide a stable Azure HTTPS deep link per saved photo and reuse the existing review screen. It SHALL independently authorize metadata and preview reads for the configured browser client, tenant, user, API audience and view scope while leaving administration local.

#### Scenario: Cellular sign-in
- **WHEN** the authorized operator opens a snapshot link on cellular and signs in with Entra
- **THEN** the same snapshot and its selectable marked people are displayed without a VPN

#### Scenario: Withdrawn access
- **WHEN** another user requests the metadata or preview, or the snapshot has expired, been deleted or been revoked
- **THEN** the service withholds the protected content even if the URL is known

#### Scenario: Owner labels a person without recognition
- **WHEN** the signed-in owner with both browser view and label permissions selects a person or draws a region on a saved snapshot and submits a label
- **THEN** the existing photo screen and MCP photo review show the same manual observation and label without recognition or enrollment

#### Scenario: View-only browser
- **WHEN** a browser presents a valid view-only token to the label endpoint
- **THEN** the service denies the edit and leaves the snapshot and gallery unchanged

### Requirement: Effective observation decisions
The service SHALL preserve model evidence and project reversible owner corrections onto browser, MCP, alert and history results. A dismissal SHALL hide only that observation and its linked face. Independent observations SHALL continue to support a sighting.

#### Scenario: Reject or undo a candidate
- **WHEN** the owner rejects a candidate for a person or unlinked face using its current revision
- **THEN** the effective result uses the existing or explicitly supplied owner-confirmed name, or Unknown if neither exists, reanalysis respects the rejection, and undo restores the previous decision

#### Scenario: Rejection after owner confirmation
- **WHEN** an owner-confirmed label already exists and the underlying model candidate is rejected without an explicit replacement
- **THEN** the label, its confirmed identity and every other observation remain intact

#### Scenario: First analysis after a manual correction
- **WHEN** a detection strongly overlaps a manual region and each has just one plausible counterpart
- **THEN** the region keeps its observation ID, original box, label and reversible edits, including dismissal of its linked face
- **AND** when several counterparts are plausible the new detections remain reviewable with independent IDs

#### Scenario: Concurrent writes
- **WHEN** a write is replayed or competes with another edit
- **THEN** the same request ID changes the observation once and conflicting stale edits fail

### Requirement: Owner review home
The existing app SHALL present authorized, paginated Needs review and Recent photos and clean authenticated previews with numbered selectable regions.

#### Scenario: Open a photo on a phone
- **WHEN** the owner signs in from the home or an exact photo link
- **THEN** the original destination opens and keyboard or touch can select and correct an observation with a label grant

#### Scenario: Unfinished analysis
- **WHEN** analysis is pending or failed and every current observation has an owner-confirmed label
- **THEN** the photo remains in Needs review until successful analysis resolves the outstanding review criteria

#### Scenario: Continue after a photo is withdrawn
- **WHEN** the owner loads another page of Recent or Needs review after the last photo on the preceding page expires or is revoked
- **THEN** the collection continues in descending capture time and snapshot ID order and applies current access and retention rules to the returned photos
- **AND** the service rejects an invalid cursor or one issued for another owner or collection, and the browser offers to reload the collection from the beginning

### Requirement: Consented matching from saved observations
The home service SHALL save a selected owner tag independently of matching eligibility. A trusted operator MAY record participant opt-in and owner authorization separately for face and body matching. A subsequent explicit tag save for that identity SHALL add only usable authorized samples. Neither past tags nor automatic suggestions enroll a participant.

#### Scenario: Group with one selected person
- **WHEN** the owner selects or adjusts one region and saves a tag
- **THEN** the service preserves the other observations, reuses the clearly linked face, and reports the sampled modalities or the reason for tag only

#### Scenario: Body-only suggestion
- **WHEN** an independent photo has an unambiguous strong body candidate and no conflicting face evidence
- **THEN** the private review may report a possible body match and the sighting remains unconfirmed until owner confirmation

#### Scenario: Correction and withdrawal
- **WHEN** the owner changes an observation's identity
- **THEN** its previous samples cannot support future matches
- **AND** removing a matching sample alone preserves authorized history while full identity withdrawal covers independent faces

#### Scenario: Correct a body reference used on an earlier photo
- **WHEN** a saved possible match loses a supporting body reference
- **THEN** review and undelivered alert recovery retain the suggested identity only if remaining evidence independently met the score and runner-up margin for that observation
- **AND** when no qualifying evidence survives, the next read removes the suggestion and preserves any owner-confirmed tag
- **AND** a pre-upgrade suggestion without sample evidence requires reanalysis before it can appear again

#### Scenario: Recover an unsent notification after reanalysis
- **WHEN** an unsent notification containing a body suggestion is recovered
- **THEN** recovery reads the receipt, authorized photo, and surviving evidence in one database snapshot
- **AND** only qualifying samples from the original notification may support its suggestion or score
- **AND** a later analysis for the same identity cannot supply replacement evidence, including for older receipts without recorded evidence
- **AND** recovery keeps the original delivery key

### Requirement: Everyday shared review
Both interfaces SHALL use the same authorized observation edits and owner-recorded consent. The owner MAY grant or withdraw face and body matching together on an explicit tag save. Omitting consent SHALL preserve existing authorization. Withdrawal SHALL remove the participant's review references while retaining manual labels. The MCP client SHALL relay only owner-supplied names and consent and clarify ambiguous targets.

#### Scenario: Review remaining people
- **WHEN** the owner tags one person in a group through the agent
- **THEN** the same confirmed name appears in the filtered web gallery and the other unconfirmed people remain in Needs review

#### Scenario: Set aside or restore a photo
- **WHEN** the owner marks a photo empty or bad, or returns it to the queue
- **THEN** its queue membership changes without deleting the photo, edits or original capture

#### Scenario: Continue reviewing a filtered gallery
- **WHEN** the owner opens a thumbnail or selects Review people in a filtered collection
- **THEN** Next photo SHALL open the next older accessible photo matching that collection and its name, camera and date filters, including across page boundaries
- **AND** each click SHALL check at most three pages and offer to continue from the next unread page if more remain without a match
- **AND** the Untagged collection SHALL include photos with zero confirmed names except those marked bad
- **AND** opening the editor SHALL select the single visible observation or the sole owner-tagged observation in a group, without writing an edit

#### Scenario: Skip and restore the exact photo in chat
- **WHEN** the owner explicitly asks to skip a particular whole photo or restore it through MCP
- **THEN** the service SHALL use the web queue operation with the label grant, snapshot ID, image and queue revisions, and a stable request ID
- **AND** return the current disposition, review membership and exact review link while preserving observations, tags, consent and references
- **AND** a replay SHALL apply no additional edit, and an unauthorized caller or a new stale edit SHALL leave the queue unchanged
- **AND** the client SHALL clarify an ambiguous photo or person selection before submitting a whole-photo change

#### Scenario: A delayed decision arrives after withdrawal on another photo
- **WHEN** either client submits a consent change with an outdated person-level consent revision
- **THEN** the entire save is rejected and the later withdrawal remains effective
- **AND** replaying a previously committed request cannot grant consent again

#### Scenario: Undo an edited region after withdrawal
- **WHEN** the owner undoes a change to a selected person's face region
- **THEN** the previous rectangle and face association are restored for that observation
- **AND** undo preserves the current person-level consent and does not restore removed references

### Requirement: Durable requested photo recognition
The home service SHALL persist one job per authorized recognition request on a saved snapshot, independent of the notification time budget. An upload with the recognition grant SHALL request analysis at save unless the operator disables it. The worker SHALL recover interrupted work, bound retries, and use current authorization, observations and consent at commit. Any other upload SHALL NOT schedule work.

#### Scenario: Deadline exhausted before alert preparation
- **WHEN** an authorized client prepares an ordinary alert after the photo or event deadline
- **THEN** it can send the saved original and link once while requested analysis continues
- **AND** reading that same photo reports the completed outcome or a processing failure without another notification

#### Scenario: Result ready for an alert prepared after its deadline
- **WHEN** an authorized client saves an ordinary event photo and prepares its alert after the photo and event deadlines
- **THEN** analysis began at the save and the single alert carries the completed outcome
- **AND** an upload without the recognition grant stays unanalyzed

#### Scenario: Restart without processing historical photos
- **WHEN** the home service restarts with interrupted and save-only photos
- **THEN** only durable requested jobs resume within the attempt limit
- **AND** a missed detection remains distinguishable from a completed no-match and a processing error

#### Scenario: Find people and small faces in the original still
- **WHEN** an authorized analysis runs on a high-resolution still
- **THEN** the home service detects people and faces in the delivered pixels, up to 1920 on the long side, and can search up to four person regions for faces enlarged up to three times
- **AND** a face below the full-frame detection threshold counts only inside a person found or marked in the current image, or inside a searched region
- **AND** current manual and detected regions take precedence over earlier owner-confirmed regions from accessible photos with the same camera and image geometry
- **AND** the search considers the 12 most recent distinct eligible marked boxes within the configured retention window. Intervening unmarked stills do not consume this budget.
- **AND** an unusable or unclear full-frame face leaves the region eligible for a closer search. A better crop detection can replace the corresponding face in original-image coordinates. Otherwise the first detection stays.
- **AND** an earlier box supplies only a search area. A new observation and any match require evidence in the current image and the existing recognition thresholds.

#### Scenario: Small or uncertain face
- **WHEN** a detected face is shorter than 24 pixels on a side or its detection score is below 0.7
- **THEN** the face remains visible for review and tagging
- **AND** it is neither compared with references nor accepted as a new reference, and the tag outcome states the reason
