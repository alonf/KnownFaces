'use strict';
const http = require('node:http');
const fs = require('node:fs');
const crypto = require('node:crypto');
const os = require('node:os');
const path = require('node:path');
const hash = data => crypto.createHash('sha256').update(data).digest('hex');
const hex = /^[a-f0-9]{64}$/;
const stamp = /^\/\/ KnownFaces release [a-f0-9]{40}\n/;
const timeout = /upstream\.setTimeout\(([1-9][0-9]{3,5}),/;

function boundary(bytes) {
  const code = bytes.toString('utf8').replace(stamp, '');
  const match = timeout.exec(code);
  if (!match || Number(match[1]) > 120000) throw Error('transport timeout');
  return code.replace(timeout, 'upstream.setTimeout(TIMEOUT,');
}
function extract(buf, ref) {
  if (!hex.test(ref.zip) || !hex.test(ref.code) || hash(buf) !== ref.zip ||
      buf.readUInt32LE(0) !== 0x04034b50 || buf.readUInt16LE(8) !== 0) throw Error('archive');
  const end = 30 + buf.readUInt16LE(26);
  if (buf.subarray(30,end).toString() !== 'gateway.cjs') throw Error('entry');
  const offset = end + buf.readUInt16LE(28);
  const code = buf.subarray(offset,offset+buf.readUInt32LE(18));
  if (hash(code) !== ref.code) throw Error('integrity');
  return code;
}
function choose(state, now) {
  return state.candidate && Number.isSafeInteger(state.expires) && now < state.expires ?
    state.candidate : state.good;
}
async function start() {
  const env = process.env;
  const root = {zip:env.KF_PACKAGE_SHA,code:env.KF_GATEWAY_SHA};
  const url = new URL(env.KF_PACKAGE_URL);
  if (url.protocol !== 'https:' || !/^kf[a-z0-9]{13}\.blob\.core\.windows\.net$/.test(url.hostname) ||
      url.pathname !== '/gateway/'+root.zip+'.zip' || url.search || url.hash || url.username || url.password || url.port) throw Error('location');
  const pending = (_,res) => res.writeHead(404,{'cache-control':'no-store'}).end();
  let serve = pending, fallback = pending, expiry = 0, pinned, token, renew = 0;
  const handlers = new Map();
  http.createServer((req,res) => (expiry && Date.now() >= expiry ? fallback : serve)(req,res))
    .listen(Number(env.PORT || 8080),'0.0.0.0');
  async function blob(name) {
    if (!token || renew <= Date.now()) {
      const ep = new URL(env.IDENTITY_ENDPOINT);
      ep.searchParams.set('api-version','2019-08-01');
      ep.searchParams.set('resource','https://storage.azure.com/');
      const reply = await fetch(ep,{headers:{'X-IDENTITY-HEADER':env.IDENTITY_HEADER},redirect:'error',signal:AbortSignal.timeout(12000)});
      if (!reply.ok) throw Error('identity');
      token = (await reply.json()).access_token;
      renew = Date.now()+300000;
    }
    return fetch(new URL(name,url.origin),{headers:{Authorization:'Bearer '+token,'x-ms-version':'2023-11-03'},redirect:'error',signal:AbortSignal.timeout(10000)});
  }
  async function handler(ref, bootstrap) {
    if (!hex.test(ref.zip) || !hex.test(ref.code)) throw Error('descriptor');
    const key = ref.zip + ref.code;
    if (handlers.has(key)) return handlers.get(key);
    const response = await blob('/'+(bootstrap ? 'gateway' : 'routine')+'/'+ref.zip+'.zip');
    if (!response.ok || Number(response.headers.get('content-length')) > 262144) throw Error('package');
    const code = extract(Buffer.from(await response.arrayBuffer()),ref);
    if (bootstrap) pinned = boundary(code);
    else if (boundary(code) !== pinned) throw Error('requires exceptional release');
    const dir = fs.mkdtempSync(path.join(os.tmpdir(),'knownfaces-'));
    const file = path.join(dir,'gateway.cjs');
    try {
      fs.writeFileSync(file,code,{flag:'wx',mode:0o600});
      const active = ['synthetic','production'].includes(env.KF_EDGE_STATE);
      const fn = require(file).gateway(env.WEBSITE_HOSTNAME,active,http.request,env.KF_EDGE_STATE==='production').listeners('request')[0];
      if (handlers.size >= 4) handlers.delete(handlers.keys().next().value);
      handlers.set(key,fn);
      return fn;
    } finally { delete require.cache[file]; fs.rmSync(dir,{recursive:true,force:true}); }
  }
  for (;;) {
    try {
      if (!pinned || serve === pending) serve = fallback = await handler(root,true);
      if (env.KF_EDGE_STATE !== 'production') return;
      const response = await blob('/routine/'+root.zip+'.json');
      if (response.ok) {
        const state = await response.json();
        if (state.site !== env.WEBSITE_HOSTNAME || state.root !== root.zip) throw Error('target');
        const good = await handler(state.good,state.good.zip===root.zip);
        const ref = choose(state,Date.now());
        const next = await handler(ref,ref.zip===root.zip);
        fallback = good; serve = next; expiry = ref===state.good ? 0 : state.expires;
      }
    } catch { /* Retain the verified handler. A trial expires even during a storage outage. */ }
    await new Promise(done=>setTimeout(done,10000));
  }
}
module.exports = {boundary,choose,extract};
if (!module.parent) start().catch(()=>{process.exitCode=1;});
