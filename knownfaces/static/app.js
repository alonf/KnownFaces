const el = (id) => document.getElementById(id);
const forms = document.forms;
let current,
  cursor,
  nameFilter = "";
const text = (tag, value) =>
  Object.assign(document.createElement(tag), { textContent: value });
function message(value) {
  const dialog = document.querySelector("dialog[open]");
  if (!dialog) {
    el("status").textContent = value;
    return;
  }
  let notice = dialog.querySelector(".notice");
  if (!notice) {
    notice = text("p", "");
    notice.className = "notice";
    notice.setAttribute("role", "status");
    dialog.append(notice);
  }
  notice.textContent = value;
}
async function api(path, options = {}) {
  options.headers = { ...options.headers, "X-KnownFaces-UI": "1" };
  const response = await fetch(path, options);
  if (!response.ok) {
    if (response.status === 401) {
      document.querySelector("dialog[open]")?.close();
      signed(false);
    }
    const reason = await response.json().catch(() => ({}));
    throw Error(
      typeof reason.detail === "string" ? reason.detail : "Request failed",
    );
  }
  return response.status === 204 ? null : response.json();
}
const json = (method, body) => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});
function signed(yes) {
  el("signin").hidden = yes;
  el("directory").hidden = !yes;
  el("logout").hidden = !yes;
}
function run(fn) {
  return async (event) => {
    event?.preventDefault();
    try {
      await fn(event);
    } catch (e) {
      message(e.message);
    }
  };
}
function portrait(sample) {
  const img = new Image();
  img.alt = "Face crop";
  if (sample) img.src = "/v1/samples/" + sample + "/crop";
  return img;
}
function date(time) {
  return time ? new Date(time).toLocaleString() : "No camera sightings";
}
const resultNames = {
  match: "Suggested face match",
  possible_body: "Possible match · body",
  confirmed: "Confirmed by you",
  no_match: "Unknown",
  no_usable_face: "No usable face",
  no_person_detected: "No person detected",
  pending: "Recognition pending",
  failed: "Recognition unavailable",
};
function analysisTitle(photo) {
  const job = photo.analysis;
  if (job?.state === "not_run") {
    return {disabled: "Recognition disabled", unauthorized: "Recognition permission required"}[job.reason] || "Saved · analysis not requested";
  }
  return {waiting: "Waiting for analysis", analyzing: "Analyzing", failed: "Analysis failed"}[job?.state] || resultNames[photo.status];
}
function reviewWritePath(selection) {
  if (selection.referenceAction) return "/reference";
  return selection.action || selection.disposition ? "/correct" : "/label";
}
function showPhoto(review, previewUrl, saveLabel) {
  const items = [
    ...review.people,
    ...(review.faces || []).filter((f) => !f.personObservationId),
  ];
  el("photo-title").textContent = review.cameraId || "Snapshot review";
  el("observations-title").textContent = "Observations · " + items.length;
  el("photo-review").hidden = false;
  el("photo-preview").src = previewUrl;
  el("photo-event").textContent = [
    date(review.capturedAt),
    { bad: "Marked bad", empty: "Marked empty", reviewed: "Reviewed" }[
      review.disposition
    ],
    analysisTitle(review),
    items.length > 1 && review.needsReview ? "Needs review" : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const selection = el("photo-selection");
  const form = el("photo-label");
  const overlay = el("photo-overlay");
  const viewport = el("photo-viewport");
  const frame = overlay.parentElement;
  const samePhoto = viewport.dataset.snapshot === review.snapshotId;
  viewport.dataset.snapshot = review.snapshotId;
  viewport.style.aspectRatio = frame.style.aspectRatio =
    review.width + " / " + review.height;
  let zoom = samePhoto ? Number(viewport.dataset.zoom) : 1;
  let selectionBox = null;
  function guides(show) {
    viewport.classList.toggle("hide-boxes", !show);
    el("photo-guides").textContent = show ? "Hide boxes" : "Show boxes";
  }
  function scale(value) {
    zoom = Math.max(1, Math.min(8, value));
    viewport.dataset.zoom = zoom;
    frame.style.width = 100 * zoom + "%";
    el("zoom-level").textContent = Math.round(100 * zoom) + "%";
    el("zoom-in").disabled = zoom === 8;
    el("zoom-out").disabled = el("zoom-fit").disabled = zoom === 1;
  }
  function zoomTo(value, box) {
    const cx = box
      ? (box[0] + box[2] / 2) / review.width
      : (viewport.scrollLeft + viewport.clientWidth / 2) / frame.offsetWidth;
    const cy = box
      ? (box[1] + box[3] / 2) / review.height
      : (viewport.scrollTop + viewport.clientHeight / 2) / frame.offsetHeight;
    scale(value);
    viewport.scrollTo(
      cx * frame.offsetWidth - viewport.clientWidth / 2,
      cy * frame.offsetHeight - viewport.clientHeight / 2,
    );
  }
  scale(zoom);
  guides(samePhoto ? !viewport.classList.contains("hide-boxes") : true);
  el("photo-guides").onclick = () =>
    guides(viewport.classList.contains("hide-boxes"));
  el("zoom-in").onclick = () => zoomTo(zoom * 2, selectionBox);
  el("zoom-out").onclick = () => zoomTo(zoom / 2, selectionBox);
  el("zoom-fit").onclick = () => zoomTo(1);
  el("zoom-person").disabled = true;
  el("zoom-person").onclick = () => {
    if (!selectionBox) return;
    zoomTo(
      0.68 * Math.min(review.width / selectionBox[2], review.height / selectionBox[3]),
      selectionBox,
    );
  };
  const draw = el("photo-draw");
  const faceMark = el("photo-face-selection");
  faceMark.setAttribute("width", 0);
  el("adjust-face").hidden = true;
  const hint = el("photo-hint");
  const input = form.elements.ownerLabel;
  const submit = form.querySelector('[type="submit"]');
  const editable = review.canLabel === true && typeof saveLabel === "function";
  let target = null,
    start = null,
    pointer = null;
  form.hidden = !editable;
  input.value = "";
  input.disabled = submit.disabled = true;
  function drawing(enabled) {
    if (enabled) guides(true);
    overlay.classList.toggle("drawing", enabled);
    draw.setAttribute("aria-pressed", String(enabled));
  }
  function mark(box) {
    selectionBox = box[2] && box[3] ? box : null;
    el("zoom-person").disabled = !selectionBox;
    ["x", "y", "width", "height"].forEach((attr, i) =>
      selection.setAttribute(attr, box[i]),
    );
  }
  let selected = null;
  const actions = el("photo-actions");
  actions.hidden = true;
  const reference = el("reference-controls");
  const remove = el("remove-reference");
  const canEnroll = review.canEnroll && typeof saveLabel === "function";
  reference.hidden = true;
  const choices = el("tag-identity");
  choices.replaceChildren(
    new Option("Enter a name", ""),
    ...(review.identityChoices || [])
      .filter((p) => p.personId)
      .map((p) => new Option(p.name, p.personId)),
  );
  const consent = el("matching-consent");
  const profiles = review.identityChoices || [];
  el("known-names").replaceChildren(
    ...[...new Set(profiles.map((p) => p.name))].map(
      (name) => new Option(name),
    ),
  );
  let consentChanged = false,
    consentRevision = 0;
  function consentState() {
    const sameName = profiles.filter((p) => p.name === input.value.trim());
    const profile = choices.value
      ? profiles.find((p) => p.personId === choices.value)
      : sameName.length === 1
        ? sameName[0]
        : null;
    consentRevision = profile?.consentRevision ?? 0;
    consent.checked = Boolean(profile?.matchingConsent);
    consent.indeterminate = Boolean(profile?.partialConsent);
    consentChanged = false;
    consent.disabled = !canEnroll || !target;
    el("consent-note").textContent = profile?.partialConsent
      ? "Existing consent covers one matching type."
      : "";
  }
  consent.onchange = () => {
    consentChanged = true;
    el("consent-note").textContent = consent.checked
      ? "Save records consent for both matching types."
      : "Save withdraws consent and removes this person's matching references.";
  };
  consentState();
  el("queue-actions").hidden = !editable;
  for (const button of el("queue-actions").querySelectorAll("button")) {
    const disposition = button.dataset.state;
    button.hidden =
      disposition === "restore"
        ? review.needsReview
        : review.disposition === disposition;
    button.onclick = run(async () => {
      const updated = await saveLabel({
        disposition,
        revision: review.queueRevision,
        imageRevision: review.imageRevision,
        requestId: crypto.randomUUID(),
      });
      message(
        updated.needsReview
          ? "Returned to Needs review."
          : "Saved in All photos.",
      );
    });
  }
  choices.onchange = () => {
    if (choices.value) input.value = choices.selectedOptions[0].text;
    consentState();
  };
  input.oninput = () => {
    choices.value = "";
    consentState();
  };
  let adjusting = null;
  function referenceState() {
    const outcome = selected?.tagOutcome;
    reference.hidden = !target;
    el("reference-state").textContent = outcome
      ? [outcome.samples, ...outcome.reasons].join(" · ")
      : "";
    remove.hidden = !canEnroll || !selected?.reference;
  }
  async function saveReference(operation, item) {
    await saveLabel({
      referenceAction: operation,
      faceId: item.faceId,
      revision: item.revision,
      imageRevision: review.imageRevision,
      ownerApproved: true,
      requestId: crypto.randomUUID(),
    });
    message("Face reference removed. The photo and tag are retained.");
  }
  remove.onclick = run(() => saveReference("remove", selected));
  el("adjust-box").onclick = () => {
    if (!selected) return;
    adjusting = { key: target, item: selected };
    drawing(true);
    hint.textContent = "Draw the new bounds for this person.";
  };
  el("adjust-face").onclick = () => {
    adjusting = { key: target, item: selected, face: true };
    drawing(true);
    hint.textContent = "Draw the face region for this person.";
  };
  function choose(key, box, label, item = null) {
    adjusting = null;
    selected = item;
    el("adjust-box").hidden = !item;
    actions.hidden = !editable || !item;
    el("wrong-match").hidden =
      !["match", "possible_body"].includes(item?.result) || !item.modelMatch;
    el("undo-target").hidden = !item?.canUndo;
    drawing(false);
    el("photo-coordinates").open = false;
    for (const name of ["left", "top", "width", "height"])
      form.elements[name].value = "";
    target = key;
    mark(key.box || item?.box || box);
    const faceRegion =
      key.faceBox ||
      item?.faceBox ||
      review.faces?.find((f) => f.faceId === item?.faceId)?.box;
    faceMark.setAttribute("width", 0);
    if (faceRegion)
      ["x", "y", "width", "height"].forEach((attr, i) =>
        faceMark.setAttribute(attr, faceRegion[i]),
      );
    el("adjust-face").hidden = !editable;
    input.value = label || item?.modelMatch?.name || "";
    choices.value = "";
    if (item?.ownerLabel && item.identity?.personId)
      choices.value = item.identity.personId;
    consentState();
    referenceState();
    input.disabled = submit.disabled = !editable;
    hint.textContent =
      "Enter a name to confirm it. For a wrong match, a replacement name is optional.";
  }
  drawing(false);
  hint.textContent = review.people.length
    ? "Select a person below the photo or draw a box."
    : "Draw a box around the person you want to label.";
  selection.setAttribute("width", 0);
  el("photo-overlay").setAttribute(
    "viewBox",
    [0, 0, review.width, review.height].join(" "),
  );
  const layer = el("photo-frame-buttons") || document.createElement("div");
  layer.id = "photo-frame-buttons";
  overlay.before(layer);
  layer.replaceChildren();
  el("photo-people").replaceChildren(
    ...items.map((p, index) => {
      const n = index + 1;
      const row = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.setAttribute("aria-pressed", "false");
      const badge = text("span", String(n));
      badge.className = "obs-number";
      const words = document.createElement("span");
      const title = text(
        "strong",
        p.identity?.name || (p.personObservationId ? "Person " : "Face ") + n,
      );
      title.dir = "auto";
      words.append(
        title,
        text("small", resultNames[p.result || p.modelResult]),
      );
      button.append(badge, words);
      const marker = text("button", String(n));
      marker.type = "button";
      marker.className = "box-marker";
      marker.setAttribute("aria-label", "Select " + title.textContent);
      marker.tabIndex = -1; // The list provides the equivalent keyboard control.
      const [x, y, w, h] = p.box;
      Object.assign(marker.style, {
        left: (100 * x) / review.width + "%",
        top: (100 * y) / review.height + "%",
        width: (100 * w) / review.width + "%",
        height: (100 * h) / review.height + "%",
      });
      marker.onclick = () => button.click();
      button.onclick = () => {
        for (const other of el("photo-people").querySelectorAll("button"))
          other.setAttribute("aria-pressed", String(other === button));
        const key = p.personObservationId
          ? { personObservationId: p.personObservationId }
          : { faceId: p.faceId };
        choose({ ...key, revision: p.revision }, p.box, p.ownerLabel, p);
      };
      layer.append(marker);
      row.append(button);
      return row;
    }),
  );
  const tagged = items.filter((item) => item.ownerLabel);
  const initial =
    items.length === 1 ? items[0] : tagged.length === 1 ? tagged[0] : null;
  if (initial)
    el("photo-people")
      .children[items.indexOf(initial)].querySelector("button")
      .click();
  const hidden = el("dismissed-targets");
  hidden.replaceChildren();
  async function correct(action, id, revision, extra = {}) {
    await saveLabel({
      action,
      targetId: id,
      revision,
      imageRevision: review.imageRevision,
      requestId: crypto.randomUUID(),
      ...extra,
    });
    el("photo-hint").textContent =
      action === "undo" ? "Correction undone." : "Correction saved.";
  }
  if ((editable || canEnroll) && review.dismissed?.length) {
    const details = document.createElement("details");
    details.append(
      text("summary", "Dismissed observations · " + review.dismissed.length),
    );
    review.dismissed.forEach((p) => {
      const undo = text(
        "button",
        "Restore box at " + p.box.slice(0, 2).join(", "),
      );
      undo.type = "button";
      undo.onclick = run(() => correct("undo", p.targetId, p.revision));
      if (editable) details.append(undo);
      if (canEnroll && p.reference) {
        const drop = text(
          "button",
          "Remove reference for " +
            p.reference.name +
            " at " +
            p.box.slice(0, 2).join(", "),
        );
        drop.type = "button";
        drop.onclick = run(() => saveReference("remove", p));
        details.append(drop);
      }
    });
    hidden.append(details);
  }
  if (editable) {
    for (const [id, action] of [
      ["wrong-match", "reject"],
      ["dismiss-target", "dismiss"],
      ["undo-target", "undo"],
    ]) {
      el(id).onclick = run(async () => {
        if (
          !selected ||
          (action === "reject" &&
            !["match", "possible_body"].includes(selected.result))
        )
          return;
        const extra =
          action === "reject"
            ? { candidateId: selected.modelMatch.personId }
            : {};
        if (
          action === "reject" &&
          input.value.trim() &&
          input.value.trim() !== selected.ownerLabel &&
          input.value.trim() !== selected.modelMatch?.name
        )
          extra.replacementName = input.value.trim();
        await correct(
          action,
          selected.personObservationId || selected.faceId,
          selected.revision,
          extra,
        );
      });
    }
  }
  if (!editable) return;
  el("photo-dimensions").textContent =
    `Original image: ${review.width} × ${review.height} pixels. Measure from the top left.`;
  el("photo-use-box").onclick = () => {
    const box = ["left", "top", "width", "height"].map(
      (name) => form.elements[name].valueAsNumber,
    );
    const [x, y, w, h] = box;
    if (
      !box.every(Number.isSafeInteger) ||
      x < 0 ||
      y < 0 ||
      w < 1 ||
      h < 1 ||
      x + w > review.width ||
      y + h > review.height
    ) {
      hint.textContent =
        "Enter four whole numbers that place the box inside the image.";
      return;
    }
    for (const button of el("photo-people").querySelectorAll("button"))
      button.setAttribute("aria-pressed", "false");
    choose({ box, revision: 0 }, box, "");
    input.focus();
  };
  draw.onclick = () => {
    const enable = !overlay.classList.contains("drawing");
    drawing(enable);
    start = pointer = target = selected = adjusting = null;
    el("adjust-face").hidden = true;
    faceMark.setAttribute("width", 0);
    choices.value = "";
    consentState();
    reference.hidden = true;
    actions.hidden = true;
    mark([0, 0, 0, 0]);
    input.value = "";
    input.disabled = submit.disabled = true;
    for (const button of el("photo-people").querySelectorAll("button"))
      button.setAttribute("aria-pressed", "false");
    hint.textContent = enable
      ? "Drag from one corner of the person to the opposite corner."
      : "Select a person or draw a box.";
  };
  function point(event) {
    const r = overlay.getBoundingClientRect();
    return [
      Math.round(
        review.width *
          Math.max(0, Math.min(1, (event.clientX - r.left) / r.width)),
      ),
      Math.round(
        review.height *
          Math.max(0, Math.min(1, (event.clientY - r.top) / r.height)),
      ),
    ];
  }
  function rectangle(event) {
    const [x, y] = point(event);
    return [
      Math.min(start[0], x),
      Math.min(start[1], y),
      Math.abs(start[0] - x),
      Math.abs(start[1] - y),
    ];
  }
  overlay.onpointerdown = (event) => {
    if (
      !event.isPrimary ||
      event.button !== 0 ||
      !overlay.classList.contains("drawing")
    )
      return;
    pointer = event.pointerId;
    overlay.setPointerCapture(pointer);
    start = point(event);
    mark([start[0], start[1], 0, 0]);
  };
  overlay.onpointermove = (event) => {
    if (start && pointer === event.pointerId) mark(rectangle(event));
  };
  overlay.onpointerup = (event) => {
    if (!start || pointer !== event.pointerId) return;
    const box = rectangle(event);
    start = pointer = null;
    if (box[2] && box[3]) {
      if (adjusting) {
        const name = input.value,
          checked = consent.checked,
          changed = consentChanged,
          originalConsentRevision = consentRevision,
          identity = choices.value;
        choose(
          { ...adjusting.key, [adjusting.face ? "faceBox" : "box"]: box },
          box,
          name,
          adjusting.item,
        );
        choices.value = identity;
        consent.checked = checked;
        consentChanged = changed;
        consentRevision = originalConsentRevision;
      } else choose({ box, revision: 0 }, box, "");
    }
  };
  overlay.onpointercancel = () => {
    start = pointer = null;
    mark([0, 0, 0, 0]);
  };
  let pendingSave;
  form.onsubmit = run(async () => {
    if (!target || submit.disabled || !input.value.trim()) return;
    submit.disabled = true;
    try {
      const edit = {
        ...target,
        ...(choices.value ? { identityId: choices.value } : {}),
        ...(canEnroll && consentChanged
          ? { matchingConsent: consent.checked, consentRevision }
          : {}),
        imageRevision: review.imageRevision,
        ownerLabel: input.value.trim(),
      };
      const intent = JSON.stringify(edit);
      if (pendingSave?.intent !== intent)
        pendingSave = { intent, requestId: crypto.randomUUID() };
      const updated = await saveLabel({
        ...edit,
        requestId: pendingSave.requestId,
      });
      const key = target.personObservationId || target.faceId;
      const saved = [
        ...(updated?.people || []),
        ...(updated?.faces || []),
      ].find((p) =>
        key
          ? (p.personObservationId || p.faceId) === key
          : JSON.stringify(p.box) === JSON.stringify(target.box),
      );
      message(
        [
          "Tag saved",
          updated?.disposition === "reviewed" && "Photo reviewed",
          saved?.tagOutcome?.samples,
          ...(saved?.tagOutcome?.reasons || []),
        ]
          .filter(Boolean)
          .join(" · "),
      );
    } finally {
      submit.disabled = input.disabled;
    }
  });
}
function photoHref(local, sid) {
  return (local ? "/?snapshot=" : "/photos/") + encodeURIComponent(sid);
}
const reviewPagesPerClick = 3;
function matchesReview(item, section, filter) {
  const names = item.confirmedNames || [];
  if (section === "needs-review" && !item.needsReview) return false;
  if (section === "tagged" && !names.length) return false;
  if (section === "untagged" && (names.length || item.disposition === "bad"))
    return false;
  if (
    filter.person &&
    !names.some((n) =>
      n.toLocaleLowerCase().includes(filter.person.toLocaleLowerCase()),
    )
  )
    return false;
  if (
    filter.camera &&
    !item.cameraId
      .toLocaleLowerCase()
      .includes(filter.camera.toLocaleLowerCase())
  )
    return false;
  if (!filter.day) return true;
  const captured = new Date(item.capturedAt);
  return (
    filter.day ===
    [
      captured.getFullYear(),
      String(captured.getMonth() + 1).padStart(2, "0"),
      String(captured.getDate()).padStart(2, "0"),
    ].join("-")
  );
}
function visitReviewPage(href, view) {
  // Keep the collection with this history entry. The shareable photo URL stays canonical.
  history.pushState({ reviewView: view }, "", href);
  location.reload();
}
function reviewLinkClick(open) {
  return (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    open();
  };
}
function nextFromPhoto(review, local, getOptions) {
  const view = history.state?.reviewView;
  const back = document.querySelector(".review-back");
  if (view) {
    back.textContent = "← Back to photo list";
    back.onclick = reviewLinkClick(() => visitReviewPage("/photos", view));
  }
  const button = el("next-photo");
  let cursor = review.nextPhotosCursor;
  button.onclick = run(async () => {
    button.disabled = true;
    try {
      for (
        let pagesRead = 0;
        cursor && pagesRead < reviewPagesPerClick;
        pagesRead++
      ) {
        const res = await fetch(
          "/v1/photo-review/pages/recent/" + cursor,
          await getOptions(),
        );
        if (!res.ok)
          throw Error(
            "Could not load the next photo. Reload this photo to try again.",
          );
        const page = await res.json();
        const next = page.items.find(
          (item) => !view || matchesReview(item, view.section, view.filter),
        );
        if (next)
          return visitReviewPage(photoHref(local, next.snapshotId), view);
        cursor = page.next;
      }
      if (cursor) {
        button.textContent = "Search older photos";
        message(
          "No match on these pages. Select Search older photos to continue.",
        );
      } else {
        message("You have reached the last photo in this view.");
      }
    } finally {
      button.disabled = !cursor;
    }
  });
}
async function showReviewHome(fetchOptions, local) {
  document.title = "Photo review · KnownFaces";
  el("directory").hidden = false;
  el("review-home").hidden = false;
  let section,
    cursor,
    reloadRequired = false,
    loading = false;
  const urls = [];
  const filters = el("review-filters");
  let filter = history.state?.reviewView?.filter || {},
    pendingFilter = null;
  for (const name of ["person", "camera", "day"])
    filters.elements[name].value = filter[name] || "";
  window.addEventListener(
    "pagehide",
    () => {
      urls.forEach((u) => URL.revokeObjectURL(u));
      el("directory").hidden = true;
    },
    { once: true },
  );
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) location.reload();
  });
  async function page(next, more = false) {
    if (loading) return;
    loading = true;
    const buttons = el("review-tabs").querySelectorAll("button");
    const grid = el("review-grid"),
      loadMore = el("review-more");
    loadMore.disabled = true;
    try {
      if (!more) {
        section = next;
        cursor = null;
        reloadRequired = false;
        el("review-empty").textContent = "";
        history.replaceState({ reviewView: { section, filter } }, "");
        grid.replaceChildren();
        urls.splice(0).forEach((u) => URL.revokeObjectURL(u));
      }
      buttons.forEach((b) => {
        b.disabled = true;
        b.setAttribute("aria-pressed", String(b.dataset.section === section));
      });
      const filtered =
        section === "tagged" ||
        section === "untagged" ||
        filter.day ||
        filter.person ||
        filter.camera;
      const before = grid.childElementCount;
      let pagesRead = 0;
      do {
        const options = await fetchOptions();
        const res = await fetch(
          "/v1/photo-review/pages/" +
            (section === "needs-review" ? section : "recent") +
            (cursor ? "/" + cursor : ""),
          options,
        );
        if (local && res.status === 401) {
          signed(false);
          throw Error("Sign in");
        }
        if ((more || cursor) && [400, 404, 422].includes(res.status)) {
          cursor = null;
          reloadRequired = true;
          el("review-empty").textContent =
            "This page link is no longer valid. Reload the photo list to continue.";
          return;
        }
        if (!res.ok) throw Error("Photo list is unavailable for this account.");
        const collection = await res.json();
        cursor = collection.next;
        await Promise.all(
          collection.items
            .filter((item) => matchesReview(item, section, filter))
            .map(async (item) => {
              const a = document.createElement("a"),
                img = new Image();
              a.className = "review-card";
              a.href = photoHref(local, item.snapshotId);
              img.alt = "";
              a.append(
                img,
                text("strong", item.cameraId || "Saved photo"),
                text(
                  "small",
                  date(item.capturedAt) +
                    " · " +
                    analysisTitle(item),
                ),
              );
              if (item.confirmedNames?.length)
                a.append(text("small", item.confirmedNames.join(" · ")));
              if (["bad", "empty", "reviewed"].includes(item.disposition))
                a.append(
                  text(
                    "small",
                    {
                      bad: "Marked bad",
                      empty: "Marked empty",
                      reviewed: "Reviewed",
                    }[item.disposition],
                  ),
                );
              const card = document.createElement("article");
              const select = text("button", "Review people");
              select.type = "button";
              const open = () => visitReviewPage(a.href, { section, filter });
              select.onclick = run(open);
              a.onclick = reviewLinkClick(open);
              card.append(a, select);
              grid.append(card);
              const image = await fetch(
                "/v1/photo-review/" + item.snapshotId + "/preview",
                options,
              );
              if (image.ok) {
                const u = URL.createObjectURL(await image.blob());
                urls.push(u);
                img.src = u;
              }
            }),
        );
        pagesRead++;
      } while (
        filtered &&
        cursor &&
        pagesRead < reviewPagesPerClick &&
        grid.childElementCount - before < 12
      );
      el("review-empty").textContent = grid.children.length
        ? ""
        : filtered || section === "recent"
          ? cursor
            ? "No matches on these pages. Load more photos to continue."
            : "No photos match this view."
          : "No photos need review.";
    } finally {
      buttons.forEach((b) => (b.disabled = false));
      loadMore.hidden = !cursor && !reloadRequired;
      loadMore.textContent = reloadRequired
        ? "Reload photos"
        : "Load more photos";
      loadMore.disabled = false;
      loading = false;
      if (pendingFilter) {
        filter = pendingFilter;
        pendingFilter = null;
        await page(section);
      }
    }
  }
  el("review-tabs")
    .querySelectorAll("button")
    .forEach((b) => (b.onclick = run(() => page(b.dataset.section))));
  async function applyFilter(value) {
    if (loading) {
      pendingFilter = value;
      return;
    }
    filter = value;
    await page(section);
  }
  filters.onsubmit = run(() =>
    applyFilter(
      Object.fromEntries(
        [...new FormData(filters)].map(([k, v]) => [k, v.trim()]),
      ),
    ),
  );
  filters.onreset = () => run(() => applyFilter({}))();
  el("review-more").onclick = run(() => page(section, Boolean(cursor)));
  await page(history.state?.reviewView?.section || "needs-review");
}
async function openLocalSaved(snapshot) {
  const url = "/v1/photo-review/" + encodeURIComponent(snapshot);
  const review = await api(url);
  nextFromPhoto(review, true, async () => ({
    credentials: "same-origin",
    cache: "no-store",
  }));
  signed(true);
  document.body.classList.add("local-review");
  function display(record) {
    showPhoto(record, url + "/preview", async (selection) => {
      const updated = await api(
        url + reviewWritePath(selection),
        json("POST", selection),
      );
      display(updated);
      return updated;
    });
  }
  display(review);
}
async function list(more = false) {
  if (location.pathname === "/photos") {
    document.body.classList.add("local-review");
    signed(true);
    return showReviewHome(
      async () => ({ cache: "no-store", credentials: "same-origin" }),
      true,
    );
  }
  const snapshot = new URLSearchParams(location.search).get("snapshot");
  if (snapshot && !more) {
    await openLocalSaved(snapshot);
    return;
  }
  const query = new URLSearchParams({ cursor: more ? cursor : "" });
  if (nameFilter) query.set("name", nameFilter);
  const data = await api("/v1/people?" + query);
  signed(true);
  if (!more) el("cards").replaceChildren();
  for (const p of data.people) {
    const b = document.createElement("button");
    b.className = "card";
    b.append(
      portrait(p.sample_id),
      text("strong", p.full_name || "Unnamed visitor"),
      text("small", date(p.last_seen_at)),
    );
    b.onclick = run(() => details(p));
    el("cards").append(b);
  }
  cursor = data.next_cursor;
  el("more").hidden = !cursor;
  el("empty").hidden = !!el("cards").children.length;
}
async function details(p) {
  current = p.person_id;
  const [history, group] = await Promise.all([
    api("/v1/sightings?limit=10&person_id=" + current),
    api("/v1/people/" + current + "/co-occurrences"),
  ]);
  el("portrait").src = portrait(p.sample_id).src;
  el("identity").textContent = current;
  forms.tag.elements.name.value = p.full_name || "";
  el("history").replaceChildren();
  el("together").replaceChildren();
  for (const s of history.sightings) {
    const row = text("div", "");
    row.className = "entry";
    const a = text("a", s.camera_id + " · " + date(s.captured_at));
    a.href = "/v1/snapshots/" + s.snapshot_id + "/image";
    a.target = "_blank";
    a.rel = "noopener";
    const obs = s.faces.find((f) => f.person_id === current);
    row.append(a);
    if (obs) {
      const b = text("button", "Reassign");
      b.onclick = run(async () => {
        const target = prompt("Correct identity ID");
        if (target) {
          await api(
            "/v1/observations/" + obs.observation_id + "/person",
            json("PUT", { person_id: target }),
          );
          await details(p);
          await list();
        }
      });
      row.append(" ", b);
    }
    el("history").append(row);
  }
  if (!history.sightings.length)
    el("history").textContent = "No camera sightings.";
  for (const g of group.cooccurrences)
    el("together").append(
      text(
        "p",
        (g.full_name || g.person_id) + " · " + g.count + " shared images",
      ),
    );
  if (!group.cooccurrences.length)
    el("together").textContent = "No shared images.";
  if (!el("detail").open) el("detail").showModal();
}
forms.login.onsubmit = run(async () => {
  await api(
    "/login",
    json("POST", { token: forms.login.elements.token.value }),
  );
  forms.login.reset();
  message("");
  await list();
});
el("logout").onclick = run(async () => {
  await api("/v1/logout", { method: "POST" });
  signed(false);
  el("cards").replaceChildren();
});
forms.search.onsubmit = run(() => {
  nameFilter = forms.search.elements.name.value.trim();
  return list();
});
forms.search.onreset = () => {
  nameFilter = "";
  run(() => list())();
};
el("more").onclick = run(() => list(true));
async function finishName(options) {
  await api("/v1/people/" + current + "/name", options);
  el("detail").close();
  await list();
}
forms.tag.onsubmit = run(() =>
  finishName(json("PUT", { full_name: forms.tag.elements.name.value })),
);
el("clearName").onclick = run(() => finishName({ method: "DELETE" }));
for (const b of document.querySelectorAll(".close"))
  b.onclick = () => b.closest("dialog").close();
const enroll = forms.enroll;
el("upload").onclick = run(async () => {
  enroll.reset();
  el("choices").replaceChildren(text("legend", "Select a face"));
  el("saveRef").disabled = true;
  const select = enroll.elements.person_id;
  select.replaceChildren(new Option("New identity", ""));
  el("newName").hidden = false;
  let next = "";
  do {
    const data = await api("/v1/people?limit=200&cursor=" + next);
    for (const p of data.people)
      select.add(
        new Option(
          (p.full_name || "Unnamed") + " · " + p.person_id,
          p.person_id,
        ),
      );
    next = data.next_cursor;
  } while (next);
  el("reference").showModal();
});
enroll.elements.person_id.onchange = () => {
  el("newName").hidden = !!enroll.elements.person_id.value;
};
enroll.elements.image.onchange = run(async () => {
  el("saveRef").disabled = true;
  el("choices").replaceChildren(text("legend", "Select a face"));
  const file = enroll.elements.image.files[0];
  if (!file) return;
  const data = new FormData();
  data.set("image", file);
  const res = await api("/v1/references/preview", {
    method: "POST",
    body: data,
  });
  if (file !== enroll.elements.image.files[0]) return;
  for (const f of res.faces) {
    const l = document.createElement("label"),
      r = document.createElement("input"),
      img = new Image();
    r.type = "radio";
    r.name = "index";
    r.value = f.index;
    r.required = true;
    r.checked = res.faces.length === 1;
    img.src = "data:image/jpeg;base64," + f.crop_base64;
    img.alt = "Detected face " + (f.index + 1);
    l.append(r, img);
    el("choices").append(l);
  }
  el("saveRef").disabled = !res.faces.length;
  message(res.faces.length ? "" : "No face detected. Try a clearer photo.");
});
enroll.onsubmit = run(async () => {
  const data = new FormData(enroll);
  if (data.get("person_id")) data.delete("full_name");
  else data.delete("person_id");
  await api("/v1/references", { method: "POST", body: data });
  el("reference").close();
  await list();
  message("Reference saved.");
});
(document.body.classList.contains("remote-review")
  ? openRemotePhoto()
  : list()
).catch((e) => {
  if (e.message !== "Sign in") message(e.message);
});
