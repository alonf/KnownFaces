'use strict';
const http = require('node:http');
const fs = require('node:fs');
const crypto = require('node:crypto');
const os = require('node:os');
const path = require('node:path');
const hash = data => crypto.createHash('sha256').update(data).digest('hex');
const host = process.env.WEBSITE_HOSTNAME;
const pending = (req, res) => {
  res.setHeader('cache-control', 'no-store');
  res.writeHead(404).end();
};
const server = http.createServer(pending);
server.listen(Number(process.env.PORT || 8080), '0.0.0.0');
async function load() {
  const endpoint = new URL(process.env.IDENTITY_ENDPOINT);
  endpoint.searchParams.set('api-version', '2019-08-01');
  endpoint.searchParams.set('resource', 'https://storage.azure.com/');
  const token = await fetch(endpoint, {headers:{'X-IDENTITY-HEADER':process.env.IDENTITY_HEADER},redirect:'error',signal:AbortSignal.timeout(12000)});
  if (!token.ok) throw new Error('identity');
  const url = new URL(process.env.KF_PACKAGE_URL);
  if (url.protocol !== 'https:' || !/^kf[a-z0-9]{13}\.blob\.core\.windows\.net$/.test(url.hostname) ||
      url.pathname !== '/gateway/' + process.env.KF_PACKAGE_SHA + '.zip' || url.search || url.hash || url.username || url.password || url.port) throw new Error('location');
  const response = await fetch(url, {headers:{Authorization:'Bearer '+(await token.json()).access_token,'x-ms-version':'2023-11-03'},redirect:'error',signal:AbortSignal.timeout(15000)});
  if (!response.ok) throw new Error('package');
  const buf = Buffer.from(await response.arrayBuffer());
  if (hash(buf) !== process.env.KF_PACKAGE_SHA || buf.readUInt32LE(0) !== 0x04034b50 || buf.readUInt16LE(8) !== 0) throw new Error('archive');
  const nameEnd = 30 + buf.readUInt16LE(26);
  if (buf.subarray(30,nameEnd).toString() !== 'gateway.cjs') throw new Error('entry');
  const offset = nameEnd + buf.readUInt16LE(28);
  const code = buf.subarray(offset,offset+buf.readUInt32LE(18));
  if (hash(code) !== process.env.KF_GATEWAY_SHA) throw new Error('integrity');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'knownfaces-'));
  const file = path.join(dir,'gateway.cjs');
  fs.writeFileSync(file, code, {flag:'wx',mode:0o600});
  const handler = require(file).gateway(host,['synthetic','production'].includes(process.env.KF_EDGE_STATE),http.request,process.env.KF_EDGE_STATE === 'production').listeners('request')[0];
  server.removeListener('request',pending);
  server.on('request',handler);
}
async function start() {
  for (;;) {
    try { await load(); return; }
    catch { await new Promise(done=>setTimeout(done,5000)); }
  }
}
start();
