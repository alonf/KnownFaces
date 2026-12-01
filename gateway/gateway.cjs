'use strict';
const http = require('node:http');

const gatewaySha = require('node:crypto').createHash('sha256')
  .update(require('node:fs').readFileSync(__filename)).digest('hex');

const methods = new Map([
  ['/mcp', new Set(['GET', 'POST', 'DELETE'])],
  ['/.well-known/oauth-protected-resource', new Set(['GET'])],
  ['/.well-known/oauth-protected-resource/mcp', new Set(['GET'])],
]);
const requestHeaders = new Set(['accept', 'authorization', 'content-type', 'last-event-id', 'origin']);
const responseHeaders = new Set(['www-authenticate', 'content-type', 'retry-after', 'allow']);

function headersFor(message, allowed) {
  const hop = new Set((message.headers.connection || '').toLowerCase().split(',').map(s => s.trim()));
  return Object.fromEntries(Object.entries(message.headers).filter(([key]) =>
    !hop.has(key) && (allowed.has(key) || key.startsWith('mcp-'))));
}

const uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
const reviewCursor = 'v1_[A-Za-z0-9_-]{107}';
const browserPath = new RegExp('^(?:/photos(?:/(?:auth|config|'+uuid+'))?|/static/(?:app\\.js|review-auth\\.js|msal-browser\\.min\\.js|style\\.css)|/v1/photo-review/(?:'+uuid+'(?:/preview)?|pages/(?:recent|needs-review)(?:/(?:'+uuid+'|'+reviewCursor+'))?))$');
const reviewWritePath = new RegExp('^/v1/photo-review/'+uuid+'/(?:label|correct|reference)$');
function gateway(host, active, connect = http.request, reviewEnabled = false) {
  return http.createServer((req, res) => {
    res.setHeader('cache-control', 'no-store');
    const reviewWrite = reviewEnabled && req.method === 'POST' && reviewWritePath.test(req.url);
    const browser = reviewWrite || (reviewEnabled && req.method === 'GET' && browserPath.test(req.url));
    if (browser) {
      res.setHeader('referrer-policy','no-referrer');
      res.setHeader('x-content-type-options','nosniff');
      res.setHeader('x-frame-options','DENY');
    }
    if (!active || !host || req.headers.host !== host || (!browser && !methods.get(req.url)?.has(req.method))) {
      res.writeHead(404).end();
      return;
    }
    if (reviewEnabled) res.setHeader('x-knownfaces-gateway-sha256', gatewaySha);
    // Use a DNS name so App Service can select the Hybrid Connection. No input selects the target.
    const forwarded = browser ? {} : headersFor(req, requestHeaders);
    if (browser && req.url.startsWith('/v1/photo-review/')) {
      for (const key of reviewWrite ? ['authorization','content-type','origin'] : ['authorization']) {
        if (req.headers[key]) forwarded[key] = req.headers[key];
      }
    }
    if (browser && req.url.startsWith('/v1/photo-review/pages/')) {
      forwarded['x-knownfaces-cursor-format'] = 'v1';
    }
    const upstream = connect({
      hostname: 'knownfaces-mcp.invalid', port: 8094, method: req.method, path: req.url,
      headers: { ...forwarded, host }, agent: false,
    }, reply => {
      const headers = browser ? Object.fromEntries(['content-type','content-security-policy','www-authenticate']
        .filter(k => reply.headers[k]).map(k => [k,reply.headers[k]])) : headersFor(reply, responseHeaders);
      res.writeHead(reply.statusCode, headers);
      res.flushHeaders();
      reply.on('error', () => res.destroy());
      reply.pipe(res);
    });
    upstream.on('error', () => {
      if (res.headersSent) res.destroy();
      else res.writeHead(503).end();
    });
    // Bound a silent connection. Active SSE traffic resets this socket inactivity timer.
    upstream.setTimeout(60000, () => upstream.destroy());
    req.on('error', () => upstream.destroy());
    res.on('close', () => upstream.destroy());
    req.pipe(upstream);
  });
}

module.exports = { gateway };
if (require.main === module) {
  gateway(process.env.WEBSITE_HOSTNAME, ['synthetic','production'].includes(process.env.KF_EDGE_STATE), http.request, process.env.KF_EDGE_STATE === 'production')
    .listen(Number(process.env.PORT || 8080), '0.0.0.0');
}
