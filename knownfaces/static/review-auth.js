/* Loaded only for the internet-facing projection of the KnownFaces app. */
async function openRemotePhoto() {
  const validPath = /^\/photos(?:\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?$/;
  const path = location.pathname;
  if (window.self !== window.top) return;
  document.querySelector(".brand").href = "/photos";
  const config = await fetch("/photos/config", {cache:"no-store"});
  if (!config.ok) throw Error("Photo review is unavailable.");
  const {clientId, authority, scope} = await config.json();
  const auth = new msal.PublicClientApplication({
    auth: {clientId, authority, redirectUri: location.origin + "/photos/auth", navigateToLoginRequestUrl:false},
    cache: {cacheLocation: "sessionStorage"},
  });
  await auth.initialize();
  const login = await auth.handleRedirectPromise();
  if (login) {
    auth.setActiveAccount(login.account);
    location.replace(validPath.test(login.state) ? login.state : "/photos");
    return;
  }
  if (!validPath.test(path)) { location.replace("/photos"); return; }
  const request = {scopes:[scope], state:path};
  const account = auth.getActiveAccount();
  if (!account) { await auth.loginRedirect(request); return; }
  let access;
  try {
    access = (await auth.acquireTokenSilent({...request,account})).accessToken;
  } catch (error) {
    if (!(error instanceof msal.InteractionRequiredAuthError)) throw Error("Sign-in is unavailable.");
    await auth.acquireTokenRedirect({...request,account}); return;
  }
  el("logout").hidden = false;
  el("logout").onclick = () => auth.logoutRedirect({account,postLogoutRedirectUri:location.origin+"/photos"});
  if (path === "/photos") { message("Open a KnownFaces photo link to review its snapshot."); return; }
  const url = "/v1/photo-review/" + path.split("/")[2];
  const options = {headers:{Authorization:"Bearer "+access},cache:"no-store",redirect:"error",credentials:"omit"};
  const metadata = await fetch(url,options);
  if (!metadata.ok) throw Error("This photo is unavailable for this account.");
  const photo = await metadata.json();
  const image = await fetch(url+"/preview",options);
  if (!image.ok) throw Error("This photo is unavailable for this account.");
  const blob = URL.createObjectURL(await image.blob());
  window.addEventListener("pagehide",()=>{ URL.revokeObjectURL(blob); el("directory").hidden=true; },{once:true});
  window.addEventListener("pageshow",event=>{ if(event.persisted) location.reload(); });
  el("directory").hidden=false;
  showPhoto(photo,blob);
}
