## ADDED Requirements

### Requirement: Exact event photo intake and review
The service SHALL authorize the exact camera and event, persist the original once, and return snapshot identity, capture metadata, stable marked people and authenticated review links.

#### Scenario: Source reports pending
- **WHEN** the exact event photo is unavailable
- **THEN** the result distinguishes pending or failure from an unmatched face

#### Scenario: Same event is retried
- **WHEN** the agent retries a saved event
- **THEN** it receives the same snapshot and observations

### Requirement: Owner-approved observation changes
The service SHALL distinguish person detection, face evidence, model matches and owner labels. It SHALL validate orientation-corrected pixel coordinates, image identity, approval, camera permissions and reference consent.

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
