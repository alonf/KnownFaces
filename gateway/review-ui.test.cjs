const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const code = fs.readFileSync('knownfaces/static/review-auth.js', 'utf8');
const path = '/photos/01234567-89ab-4cde-8123-456789abcdef';
const scope = 'api://fixture/knownfaces.photo.view';
async function run(pathname, loggedIn, callback) {
  const calls = [], elements = {};
  const window = {}; window.self = window.top = window;
  class Auth {
    async initialize() {}
    async handleRedirectPromise() {return callback;}
    getActiveAccount() {return loggedIn && {id:'test'};}
    setActiveAccount() {}
    async loginRedirect(opts) {calls.push(['login',opts.state,opts.scopes[0]]);}
    async acquireTokenSilent() {return {accessToken:'test'};}
  }
  const ctx = {window, msal:{PublicClientApplication:Auth},location:{pathname,origin:'https://fixture.invalid',replace:path=>calls.push(['return',path])},
    document:{querySelector:()=>({})}, el:id=>elements[id] ??= {}, URL:{createObjectURL:()=>'blob:test'},
    message:()=>{},showPhoto:(_, image)=>calls.push(['display',image]),
    fetch:async(path,opts)=>{
      calls.push(['fetch',path,opts.headers?.Authorization,opts.cache]);
      return {ok:true,json:async()=>({scope}),blob:async()=>({})};
    }};
  window.addEventListener=()=>{};
  await vm.runInNewContext(code+'\nopenRemotePhoto()',ctx);
  return calls;
}
test('browser redirect restores only a validated snapshot and displays its authenticated preview',async()=>{
  assert.deepEqual((await run(path,false)).at(-1),['login',path,scope]);
  assert.deepEqual((await run('/photos/auth',false,{account:{},state:path})).at(-1),['return',path]);
  assert.deepEqual((await run('/photos/auth',false,{account:{},state:'https://untrusted.invalid'})).at(-1),['return','/photos']);
  const calls=await run(path,true);
  assert.deepEqual(calls.slice(-3),[
    ['fetch',path.replace('/photos','/v1/photo-review'),'Bearer test','no-store'],
    ['fetch',path.replace('/photos','/v1/photo-review')+'/preview','Bearer test','no-store'],
    ['display','blob:test'],
  ]);
});
