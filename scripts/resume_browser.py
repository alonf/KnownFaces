"""Check a synthetic snapshot in isolated browser sessions. Tokens stay in the browser."""

from uuid import UUID

PROBE = """async ({sid, expectedOwner, owner, gateway}) => {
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
    const request={scopes:[config.scope],account};
    const {accessToken}=await app.acquireTokenSilent(request);
    for (const suffix of ['', '/preview']) {
        const response=await fetch('/v1/photo-review/'+sid+suffix,{
            cache:'no-store', redirect:'error', credentials:'omit',
            headers:{Authorization:'Bearer '+accessToken}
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
                page = ctx.new_page()
                page.goto(origin + "/photos/" + sid, wait_until="domcontentloaded")
                # Only proceed once the real app's authenticated metadata GET has returned.
                # A redirect, sign-in failure or blank page cannot pass the check.
                page.wait_for_function(
                    """({origin,path}) => location.origin===origin &&
                    location.pathname===path && performance.getEntriesByType('resource').some(
                    e => new URL(e.name).pathname==='/v1/photo-review/'+path.split('/').pop())""",
                    arg={"origin": origin, "path": "/photos/" + sid},
                    timeout=240000,
                )
                page.evaluate(
                    PROBE,
                    dict(
                        sid=sid,
                        owner=owner,
                        expectedOwner=cfg["authorizedUser"].lower(),
                        gateway=gateway,
                    ),
                )
            print("Both photo reads verified for " + label, flush=True)
        browser.close()
