const { test } = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const { once } = require('node:events');
const { gateway } = require('./gateway.cjs');
const host = 'pilot.example.invalid';
async function listen(t, server) {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  return server.address().port;
}
function request(port, path, method = 'GET', headers = {}, body) {
  return new Promise((resolve, reject) => {
    const req = http.request({ hostname: '127.0.0.1', port, path, method, headers: {host, ...headers} }, resolve);
    req.on('error', reject);
    req.end(body);
  });
}
test('blocked or disallowed requests never connect', async t => {
  for (const active of [false, true]) {
    const port = await listen(t, gateway(host, active, () => assert.fail('unexpected upstream')));
    const denied = [['GET','/'],['POST','/v1/snapshots'],['GET','/v1/samples/x/crop'],['GET','/login'],
      ['GET','/v1/snapshots/x/image'],['GET','/mcp/'],['POST','/%6dcp'],['GET','/mcp?token=test'],
      ['POST','/.well-known/oauth-protected-resource/mcp'],['PUT','/mcp'],['GET','http://other.invalid/mcp']];
    if (!active) denied.push(['POST','/mcp'], ['GET','/.well-known/oauth-protected-resource']);
    for (const [method,path] of denied) assert.equal((await request(port,path,method)).statusCode,404);
    assert.equal((await request(port,'/mcp','POST',{host:'unapproved.invalid'})).statusCode,404);
  }
});
test('canonical headers, challenge, methods, incremental SSE and disconnect', {timeout:10000}, async t => {
  let release, disconnected;
  const observedClose = new Promise(resolve => { disconnected = resolve; });
  const backend = http.createServer((req,res) => {
    assert.equal(req.headers.host,host);
    assert.equal(req.headers['x-forwarded-host'],undefined);
    assert.equal(req.headers.cookie,undefined);
    if (req.method === 'POST') {
      assert.equal(req.headers.authorization,'Bearer synthetic');
      assert.equal(req.headers['mcp-protocol-version'],'2026-07-28');
      assert.equal(req.headers['mcp-session-id'],'fixture');
      assert.equal(req.headers['mcp-method'],'tools/call');
      req.setEncoding('utf8');
      let body = '';
      req.on('data', bytes => { body += bytes; });
      req.on('end', () => {
        assert.equal(body,'fixture body');
        res.writeHead(401,{'www-authenticate':'Bearer realm="fixture"','set-cookie':'private=x'}).end();
      });
      return;
    }
    if (req.url === '/mcp' && req.method === 'GET') {
      res.writeHead(200,{'content-type':'text/event-stream','mcp-session-id':'fixture'});
      res.write('data: first\n\n');
      release = () => res.write('data: second\n\n');
      res.on('close',disconnected);
    } else res.writeHead(200).end();
  });
  const port = await listen(t,backend);
  const edge = await listen(t,gateway(host,true,(options,callback) => {
    assert.equal(options.hostname,'knownfaces-mcp.invalid');
    assert.equal(options.port,8094);
    return http.request({...options, hostname:'127.0.0.1',port},callback);
  }));
  const denied = await request(edge,'/mcp','POST',{authorization:'Bearer synthetic',
    'mcp-protocol-version':'2026-07-28','mcp-session-id':'fixture','mcp-method':'tools/call',
    'x-forwarded-host':'wrong',cookie:'dummy'},'fixture body');
  assert.equal(denied.statusCode,401);
  assert.equal(denied.headers['www-authenticate'],'Bearer realm="fixture"');
  assert.equal(denied.headers['set-cookie'],undefined);
  for (const path of ['/.well-known/oauth-protected-resource','/.well-known/oauth-protected-resource/mcp'])
    assert.equal((await request(edge,path)).statusCode,200);
  assert.equal((await request(edge,'/mcp','DELETE')).statusCode,200);
  const stream = await request(edge,'/mcp');
  assert.equal(stream.headers['mcp-session-id'],'fixture');
  assert.equal(String((await once(stream,'data'))[0]),'data: first\n\n');
  const next = once(stream,'data');
  release();
  assert.equal(String((await next)[0]),'data: second\n\n');
  stream.destroy();
  await observedClose;
  backend.close();
  assert.equal((await request(edge,'/mcp')).statusCode,503);
});

test('only exact review, paging and correction paths reach the review projection in production',async t=>{
  const sid='01234567-89ab-4cde-8123-456789abcdef';
  const expected = require('node:crypto').createHash('sha256').update(require('node:fs').readFileSync(require.resolve('./gateway.cjs'))).digest('hex');
  const backend=http.createServer((req,res)=>{
    assert.equal(req.headers.cookie,undefined);
    assert.equal(req.headers.authorization,req.url.startsWith('/v1/')?'Bearer fixture':undefined);
    assert.equal(req.headers['x-knownfaces-cursor-format'],req.url.startsWith('/v1/photo-review/pages/')?'v1':undefined);
    res.writeHead(200,{'cache-control':'public','set-cookie':'untrusted=x','content-type':'text/plain',
      'x-knownfaces-gateway-sha256':'untrusted'}).end('ok');
  });
  const origin=await listen(t,backend);
  const port=await listen(t,gateway(host,true,(opts,cb)=>{
    assert.equal(opts.port,8094);
    return http.request({...opts,hostname:'127.0.0.1',port:origin},cb);
  },true));
  for(const path of ['/photos','/photos/'+sid,'/photos/auth','/photos/config','/static/review-auth.js','/v1/photo-review/'+sid+'/preview','/v1/photo-review/pages/recent','/v1/photo-review/pages/recent/'+sid,'/v1/photo-review/pages/needs-review/v1_'+'a'.repeat(107)]){
    const res=await request(port,path,'GET',{cookie:'local=fixture',authorization:'Bearer fixture','x-knownfaces-cursor-format':'from-client'});
    assert.equal(res.headers['x-knownfaces-gateway-sha256'],expected);
    assert.equal(res.statusCode,200);assert.equal(res.headers['cache-control'],'no-store');assert.equal(res.headers['set-cookie'],undefined);
  }
  for(const path of ['/photos/'+sid+'?token=x','/photos/../admin','/static/index.html','/v1/people','/login','/v1/photo-review/'+sid+'/original'])
    assert.equal((await request(port,path)).statusCode,404);
  assert.equal((await request(port,'/photos/'+sid,'POST')).statusCode,404);
  const correct='/v1/photo-review/'+sid+'/correct';
  assert.equal((await request(port,correct,'POST',{authorization:'Bearer fixture','content-type':'application/json'},'{}')).statusCode,200);
  for (const path of ['/v1/photo-review/pages/all','/v1/photo-review/pages/recent/v1_'+'a'.repeat(108),'/v1/photo-review/pages/recent?cursor=x',correct])
    assert.equal((await request(port,path)).statusCode,404);
  const reference = '/v1/photo-review/'+sid+'/reference';
  assert.equal((await request(port,reference,'POST',{authorization:'Bearer fixture','content-type':'application/json'},'{}')).statusCode,200);
  for (const [method,path] of [['GET',reference],['DELETE',reference],['POST',reference+'?enroll=1'],['POST','/v1/references']])
    assert.equal((await request(port,path,method)).statusCode,404);
  const label = '/v1/photo-review/'+sid+'/label';
  assert.equal((await request(port,label,'POST',{authorization:'Bearer fixture','content-type':'application/json'},'{}')).statusCode,200);
  for (const [method,path] of [['GET',label],['PUT',label],['POST',label+'?x=1'],['POST',label+'/'],['POST',label.replace('label','enroll')]])
    assert.equal((await request(port,path,method)).statusCode,404);
});
