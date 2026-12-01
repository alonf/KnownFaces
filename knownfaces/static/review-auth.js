/* Loaded only for the internet-facing projection of the KnownFaces app. */
async function openRemotePhoto() {
  const validPath =
    /^\/photos(?:\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?$/;
  const path = location.pathname;
  if (window.self !== window.top) return;
  document.querySelector(".brand").href = "/photos";
  const config = await fetch("/photos/config", { cache: "no-store" });
  if (!config.ok) throw Error("Photo review is unavailable.");
  const { clientId, authority, scope, labelScope, enrollScope } =
    await config.json();
  const auth = new msal.PublicClientApplication({
    auth: {
      clientId,
      authority,
      redirectUri: location.origin + "/photos/auth",
      navigateToLoginRequestUrl: false,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
  await auth.initialize();
  const login = await auth.handleRedirectPromise();
  if (login) {
    auth.setActiveAccount(login.account);
    location.replace(validPath.test(login.state) ? login.state : "/photos");
    return;
  }
  if (!validPath.test(path)) {
    location.replace("/photos");
    return;
  }
  const request = { scopes: [scope], state: path };
  const account = auth.getActiveAccount();
  if (!account) {
    await auth.loginRedirect(request);
    return;
  }
  let access;
  try {
    access = (await auth.acquireTokenSilent({ ...request, account }))
      .accessToken;
  } catch (error) {
    if (!(error instanceof msal.InteractionRequiredAuthError))
      throw Error("Sign-in is unavailable.");
    await auth.acquireTokenRedirect({ ...request, account });
    return;
  }
  el("logout").hidden = false;
  el("logout").onclick = () =>
    auth.logoutRedirect({
      account,
      postLogoutRedirectUri: location.origin + "/photos",
    });
  if (path === "/photos") {
    await showReviewHome(
      async () => {
        const token = await auth.acquireTokenSilent({ ...request, account });
        return {
          headers: { Authorization: "Bearer " + token.accessToken },
          cache: "no-store",
          redirect: "error",
          credentials: "omit",
        };
      },
      false,
      openSaved,
    );
    return;
  }
  await openSaved(path.split("/")[2]);
  async function openSaved(sid) {
    const url = "/v1/photo-review/" + encodeURIComponent(sid);
    const granted = [scope];
    if (labelScope) {
      try {
        access = (
          await auth.acquireTokenSilent({
            scopes: [scope, labelScope],
            account,
          })
        ).accessToken;
        granted.push(labelScope);
      } catch (error) {
        if (!(error instanceof msal.InteractionRequiredAuthError)) throw error;
        const signin = el("photo-label-signin");
        signin.hidden = false;
        signin.onclick = () =>
          auth.acquireTokenRedirect({
            scopes: [scope, labelScope],
            account,
            state: "/photos/" + sid,
          });
      }
    }
    if (enrollScope) {
      try {
        access = (
          await auth.acquireTokenSilent({
            scopes: [...granted, enrollScope],
            account,
          })
        ).accessToken;
        granted.push(enrollScope);
      } catch (error) {
        if (!(error instanceof msal.InteractionRequiredAuthError)) throw error;
        const signin = el("photo-reference-signin");
        signin.hidden = false;
        signin.onclick = () =>
          auth.acquireTokenRedirect({
            scopes: [...granted, enrollScope],
            account,
            state: "/photos/" + sid,
          });
      }
    }
    const options = {
      headers: { Authorization: "Bearer " + access },
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
    };
    const metadata = await fetch(url, options);
    if (!metadata.ok)
      throw Error("This photo is unavailable for this account.");
    const photo = await metadata.json();
    nextFromPhoto(photo, false, async () => {
      const token = await auth.acquireTokenSilent({ scopes: granted, account });
      return {
        ...options,
        headers: { Authorization: "Bearer " + token.accessToken },
      };
    });
    let blob;
    async function display(record) {
      const image = await fetch(url + "/preview", options);
      if (!image.ok) throw Error("This photo is unavailable for this account.");
      if (blob) URL.revokeObjectURL(blob);
      blob = URL.createObjectURL(await image.blob());
      showPhoto(record, blob, saveLabel);
    }
    async function saveLabel(selection) {
      const token = await auth.acquireTokenSilent({
        scopes: granted,
        account,
      });
      options.headers.Authorization = "Bearer " + token.accessToken;
      const response = await fetch(url + reviewWritePath(selection), {
        ...options,
        method: "POST",
        headers: { ...options.headers, "Content-Type": "application/json" },
        body: JSON.stringify(selection),
      });
      if (response.status === 409)
        throw Error(
          (await response.json().catch(() => ({}))).detail ||
            "The selection changed. Reload the photo before editing.",
        );
      if (response.status === 403)
        throw Error("This account does not have permission for that action.");
      if (!response.ok)
        throw Error(
          "Could not save the label. Reload the photo to check its current label.",
        );
      const updated = await response.json();
      await display(updated);
      return updated;
    }
    window.addEventListener(
      "pagehide",
      () => {
        if (blob) URL.revokeObjectURL(blob);
        el("directory").hidden = true;
      },
      { once: true },
    );
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) location.reload();
    });
    el("directory").hidden = false;
    await display(photo);
  }
}
