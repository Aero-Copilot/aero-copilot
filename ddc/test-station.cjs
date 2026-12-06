'use strict';
const test=require('node:test'), assert=require('node:assert/strict');
const {station,makeServer}=require('./server.cjs'),{encode}=require('./protocol.cjs');

test('中文理解：同音纠正、同义说法、高度说法与各项拒绝',()=>{
  const cases=[
    ['起飞。','TAKEOFF'],['请起飞到两米','TAKEOFF:2'],['起飞至零点五米','TAKEOFF:0.5'],['降落','LAND'],['悬停','HOVER'],['查询状态','STATUS'],
    ['我想让它起飞','TAKEOFF'],['现在可以起飞了吧','TAKEOFF'],['麻烦飞到三米高','TAKEOFF:3'],['帮我降落一下','LAND'],['先停一下','HOVER'],
    ['看看现在什么状态','STATUS'],['飞机电量还有多少','STATUS'],['报一下状态','STATUS'],['现在什么情况','STATUS'],['飞多高了','STATUS'],['还剩多少电','STATUS'],
    ['上天','TAKEOFF'],['升空吧','TAKEOFF'],['飞起来','TAKEOFF'],['可以飞了','TAKEOFF'],
    ['着地','LAND'],['降下来','LAND'],['下来吧','LAND'],['落到地面','LAND'],['帮我降下去','LAND'],
    ['保持高度','HOVER'],['别动','HOVER'],['停在原地','HOVER'],['稳住','HOVER'],
    ['起非吧','TAKEOFF'],['悬亭一下','HOVER'],['降洛','LAND'],['查寻状态','STATUS'],
    ['飞到半米','TAKEOFF:0.5'],['升到1.5米','TAKEOFF:1.5'],['飞到一米半','TAKEOFF:1.5'],['飞到一米五','TAKEOFF:1.5'],['起飞到 2 米','TAKEOFF:2'],
  ];
  for(const [s,w] of cases)assert.equal(encode(s),w,s);
  const bad=['不要起飞','不要上天','别降落','别悬停','先别起飞，等一下','能不能悬停','先降落后起飞','先起飞再降落',
    '起飞到八米','起飞到5.1米','飞到两百米','飞到两百厘米','起飞到两米然后升到三米','返航','你好',''];
  for(const s of bad)assert.throws(()=>encode(s),s);
});

test('规则认不出时交给本地 AI；否定仍直接拒绝',async t=>{
  const calls=[];
  const st=station({ai:{async understand(text){calls.push(text);return {intent:'hover',height:null}}}});
  const s=makeServer(st.handler('ui'));
  await new Promise(r=>s.listen(0,'127.0.0.1',r));
  t.after(()=>new Promise(r=>{s.closeAllConnections();s.close(r)}));
  const url='http://127.0.0.1:'+s.address().port;
  const preview=async text=>{const r=await fetch(url+'/api/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});return [r.status,await r.json()]};
  const [code,data]=await preview('让它慢悠悠地停在空中一下');
  assert.equal(code,200);assert.equal(data.wire,'HOVER');assert.equal(data.source,'ai');assert.equal(calls.length,1);
  assert.ok(data.requestId);
  const [bad,err]=await preview('不要起飞');
  assert.equal(bad,422);assert.match(err.error,/否定/);assert.equal(calls.length,1,'否定不应交给 AI');
});

test('隔离的本机测试设备：鉴权、在线、投递、回执、过期、离线和防重',async t=>{
  let now=Date.now();
  const st=station({clock:()=>now,token:'test-only'});
  const mk=async role=>{const s=makeServer(st.handler(role));await new Promise(r=>s.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>{s.closeAllConnections();s.close(r)}));return 'http://127.0.0.1:'+s.address().port};
  const ui=await mk('ui'), rdk=await mk('device');
  async function p(url,b,h={}){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json',...h},body:JSON.stringify(b)});return [r.status,await r.json()]}
  const state=()=>fetch(ui+'/api/state').then(r=>r.json());
  const preview=async text=>{const [status,d]=await p(ui+'/api/preview',{text});return {status,...d}};
  const postSend=(pv,extra={})=>p(ui+'/api/send',{text:'查询状态',wire:pv.wire,requestId:pv.requestId,...extra});
  const tick=(b={})=>p(rdk+'/rdk/exchange',{id:'test-rdk',telemetry:{flight:'bench',height:0,battery:78},...b},{authorization:'Bearer test-only'});

  assert.equal((await state()).online,false);
  assert.equal((await p(ui+'/api/send',{text:'查询状态',wire:'STATUS',requestId:'no-preview'}))[0],400,'未预览不得发送');
  assert.equal((await p(rdk+'/rdk/exchange',{}))[0],401);
  assert.equal((await fetch(rdk+'/pair')).status,404);
  assert.equal((await p(ui+'/api/preview',{text:'起飞'},{origin:'http://example.invalid'}))[0],403);

  const offline=await preview('查询状态');
  assert.equal(offline.status,200);assert.equal(offline.wire,'STATUS');assert.ok(offline.requestId);
  assert.equal((await postSend(offline))[0],409,'设备离线时发送应被拒绝');

  assert.equal((await tick())[0],200);
  assert.equal((await state()).telemetry.battery,78);
  assert.equal((await postSend(offline,{wire:'LAND'}))[0],400,'改过指令的预览不能发送');
  const [s1,d1]=await postSend(offline);
  assert.equal(s1,200);
  assert.equal((await postSend(offline))[1].id,d1.id,'同一预览只产生一条指令');
  assert.equal((await tick())[1].command.wire,'STATUS');
  assert.equal((await tick())[1].command,null,'指令只投递一次');
  assert.equal((await tick({ack:{id:d1.id,status:'accepted'}}))[0],200);
  assert.equal((await state()).history[0].status,'accepted');

  const pv2=await preview('查询状态');
  await postSend(pv2);
  now+=4000;
  assert.equal((await tick())[1].command,null);
  assert.equal((await state()).history[0].status,'expired');

  const pv3=await preview('查询状态');
  await postSend(pv3);
  await tick();
  now+=7000;
  const s=await state();
  assert.equal(s.online,false);
  assert.equal(s.telemetry,null);
  assert.equal(s.history[0].status,'unconfirmed');
  assert.equal((await tick())[1].command,null);
});
