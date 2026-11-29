const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
const {boundary,choose,extract}=require('./start-private-package.cjs');
const src=fs.readFileSync(require.resolve('./gateway.cjs'),'utf8').replaceAll('\r\n','\n');
test('package writer can change transport timeout and revision only',()=>{
  const original=boundary(Buffer.from(src));
  const updated='// KnownFaces release '+'a'.repeat(40)+'\n'+src.replace('60000,','30000,');
  assert.equal(boundary(Buffer.from(updated)), original);
  for(const edit of [src.replace('/mcp','/admin'),src.replace('8094','8093'),src.replace('req.headers.host !== host','false')])
    assert.notEqual(boundary(Buffer.from(edit)),original);
  assert.throws(()=>boundary(Buffer.from(src.replace('60000,','999999,'))));
});
test('expired trial falls back even when the runner has stopped',()=>{
  const state={good:{code:'old'},candidate:{code:'new'},expires:1000};
  assert.equal(choose(state,999),state.candidate);
  assert.equal(choose(state,1000),state.good);
});
test('loader rejects invalid package or code digest',()=>{
  const bytes=Buffer.alloc(100);
  const ref={zip:crypto.createHash('sha256').update(bytes).digest('hex'),code:'a'.repeat(64)};
  assert.throws(()=>extract(bytes,ref));
});
