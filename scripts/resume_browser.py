"""Check a synthetic snapshot in isolated browser sessions. Tokens stay in the browser."""

from uuid import UUID

NEGATIVE_SIGN_IN = """async function openRemotePhoto() {
    const config = await (await fetch('/photos/config', {cache:'no-store'})).json();
    const app = new msal.PublicClientApplication({
        auth:{clientId:config.clientId,authority:config.authority,redirectUri:location.origin+'/photos/auth',
              navigateToLoginRequestUrl:false},
        cache:{cacheLocation:'sessionStorage'}
    });
    await app.initialize();
    const login = await app.handleRedirectPromise();
    if (!login) {
        await app.loginRedirect({scopes:['openid','profile'],prompt:'select_account'});
        return;
    }
    app.setActiveAccount(login.account);
    document.documentElement.dataset.testSignedIn='true';
}"""

PROBE = r"""async ({sid, origin, expectedOwner, owner, gateway}) => {
    if (location.origin!==origin) throw Error('Unexpected probe origin');
    const config = await (await fetch('/photos/config', {cache:'no-store'})).json();
    const app = new msal.PublicClientApplication({
        auth:{clientId:config.clientId,authority:config.authority,redirectUri:location.origin+'/photos/auth'},
        cache:{cacheLocation:'sessionStorage'}
    });
    await app.initialize();
    const account=app.getActiveAccount();
    if (!account || !account.localAccountId ||
        (account.localAccountId.toLowerCase()===expectedOwner)!==owner)
        throw Error('Wrong signed-in test account');
    let bearer, credential;
    if (owner) {
        bearer=(await app.acquireTokenSilent({scopes:[config.scope],account})).accessToken;
        credential='delegated photo access token';
    } else {
        // Prompt-free resource request can detect an accidental grant. Never request consent.
        try {
            bearer=(await app.acquireTokenSilent({scopes:[config.scope],account})).accessToken;
            credential='non-owner delegated access token';
        } catch (e) {
            if (e.errorCode!=='consent_required' && !/AADSTS(65001|90094)\b/.test(e.errorMessage||'')) throw e;
            const login=await app.acquireTokenSilent({scopes:['openid','profile'],account});
            if (login.idTokenClaims?.aud!==config.clientId ||
                login.idTokenClaims?.oid?.toLowerCase()!==account.localAccountId.toLowerCase())
                throw Error('Missing signed-in non-owner identity');
            bearer=login.idToken;
            credential='non-owner sign-in token after resource consent denial';
        }
    }
    if (!bearer) throw Error('Missing test credential');
    for (const suffix of ['', '/preview']) {
        const response=await fetch('/v1/photo-review/'+sid+suffix,{
            cache:'no-store', redirect:'error', credentials:'omit',
            headers:{Authorization:'Bearer '+bearer}
        });
        if (response.headers.get('X-KnownFaces-Gateway-SHA256')!==gateway)
            throw Error('Incorrect gateway fingerprint');
        if (!owner) {
            if (![401,403].includes(response.status)) throw Error('Unauthorized access check failed');
        } else {
            if (response.status!==200) throw Error('Authorized photo access failed');
            if (suffix==='') {
                if ((await response.json()).snapshotId!==sid) throw Error('Wrong snapshot');
            } else if (response.headers.get('content-type')!=='image/jpeg' || !(await response.blob()).size)
                throw Error('Missing marked preview');
        }
    }
    return credential;
}"""


def verify_access(cfg, snapshot, gateway):
    from playwright.sync_api import sync_playwright

    origin = "https://" + cfg["siteName"] + ".azurewebsites.net"
    sid = str(UUID(snapshot))
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge", headless=False)
        for owner in (True, False):
            label = "authorized owner" if owner else "unauthorized account"
            print(
                "Sign in as the " + label + " in the new private browser window.",
                flush=True,
            )
            with browser.new_context(accept_downloads=False) as ctx:
                if not owner:
                    # Only replace the workstation's sign-in bootstrap. Azure, Entra and both
                    # protected resource requests continue to use their real HTTPS endpoints.
                    ctx.route(
                        origin + "/static/review-auth.js",
                        lambda r: r.fulfill(
                            content_type="application/javascript", body=NEGATIVE_SIGN_IN
                        ),
                    )
                page = ctx.new_page()
                page.goto(origin + "/photos/" + sid, wait_until="domcontentloaded")
                # Only proceed once the real app's authenticated metadata GET has returned.
                # A redirect, sign-in failure or blank page cannot pass the check.
                ready = """({origin,path}) => location.origin===origin &&
                    location.pathname===path && performance.getEntriesByType('resource').some(
                    e => new URL(e.name).pathname==='/v1/photo-review/'+path.split('/').pop())"""
                if not owner:
                    ready = """({origin}) => location.origin===origin && location.pathname==='/photos/auth'
                        && document.documentElement.dataset.testSignedIn==='true'"""
                page.wait_for_function(
                    ready,
                    arg={"origin": origin, "path": "/photos/" + sid},
                    timeout=240000,
                )
                credential = page.evaluate(
                    PROBE,
                    dict(
                        sid=sid,
                        origin=origin,
                        owner=owner,
                        expectedOwner=cfg["authorizedUser"].lower(),
                        gateway=gateway,
                    ),
                )
            print(
                f"Both photo reads verified for {label} using {credential}", flush=True
            )
        browser.close()
