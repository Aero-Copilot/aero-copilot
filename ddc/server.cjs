'use strict';
// 地面站：本机网页（80）+ 按契约 v1.0 通过 TCP 连接机载（NDJSON）。
const http=require('node:http'), fs=require('node:fs/promises'), path=require('node:path');
const {randomUUID}=require('node:crypto');
const {understand,describe,meters,marker}=require('./protocol.cjs');
const fail=(code,message)=>{throw Object.assign(Error(message),{code})};
const idOK=x=>typeof x==='string'&&/^[\w-]{8,64}$/.test(x);
// AI 只做兜底分类，结论必须能在原话里找到线索。
const CUE={takeoff:/(起飞|升|飞|离地|上)/u,land:/(降|落|下|地面|着地)/u,hover:/(停|悬|稳住|原地|别动|保持)/u,status:/(电|状态|高度|多少|情况|怎么样|撑|飞|时间)/u};

function station({clock=Date.now,asr=require('./asr-proxy.cjs').adapter(),ai=require('./ai-proxy.cjs').adapter(),link=require('./link.cjs').create()}={}) {
 let history=[];
 const previews=new Map();

 function state(){const s=link.snapshot();return {online:s.online,device:s.device,telemetry:s.telemetry,link:s.link,history:history.map(({id,wire,status,time})=>({id,wire,status,time}))}}

 function remember(text,r){
  const id=randomUUID();previews.set(id,{text,wire:r.wire,task:r.task,at:clock()});
  for(const [k,v] of previews){if(clock()-v.at>600000)previews.delete(k)}
  while(previews.size>200)previews.delete(previews.keys().next().value);
  return id;
 }

 async function parse(text){
  let rule;
  try{return {...understand(text),source:'rule'}}catch(e){rule=e}
  if(rule.reason!=='NO_MATCH')fail(422,rule.message);
  const a=await ai.understand(text);
  if(!a||!CUE[a.intent])fail(422,rule.message);
  if(a.intent==='takeoff'){
   const h=meters(text);
   if(h===null)fail(422,'起飞要说明高度（0.3–3 米），例如「起飞一米二」');
   if(!(h>=0.3&&h<=3))fail(422,'起飞高度需在 0.3–3 米之间');
   const task={task_type:'TAKEOFF',params:{height_m:Math.round(h*100)/100}};
   return {task,wire:describe(task),matched:'起飞',source:'ai'};
  }
  if(a.intent==='land'){
   const id=marker(text);
   if(id===null)fail(422,'降落要说明标记编号，例如「降落到七号码」');
   if(!(id>=1&&id<=99))fail(422,'标记编号需在 1–99 之间');
   const task={task_type:'LAND',params:{marker_id:id,max_descent_mps:0.3}};
   return {task,wire:describe(task),matched:'降落',source:'ai'};
  }
  fail(422,'协议里没有这个任务（悬停请等待后续 STOP 类型），请说：起飞一米二、右转90度、后退两米、降落到七号码、跟随');
 }

 async function send(b){
  if(!idOK(b.requestId))fail(400,'请先解析任务');
  const p=previews.get(b.requestId);
  if(!p)fail(400,'预览已过期，请重新解析');
  if(p.text!==b.text||p.wire!==b.wire)fail(400,'确认内容已改变，请重新预览');
  const snap=link.snapshot();
  if(!snap.online)fail(409,`机载未连接（${snap.link.target}），未发送`);
  const r=await link.sendTask({task_type:p.task.task_type,params:p.task.params,source_text:p.text});
  const status=r.ok?'accepted':(r.code?'rejected':'timeout');
  const item={id:randomUUID(),wire:p.wire,status,time:new Date(clock()).toISOString(),code:r.code,reason:r.reason};
  history.unshift(item);history.length=Math.min(100,history.length);
  return {id:item.id,ok:r.ok,status,code:r.code,reason:r.reason};
 }

 const files={'/':['index.html','text/html'],'/voice.js':['voice.js','text/javascript'],'/ui.js':['ui.js','text/javascript'],'/style.css':['style.css','text/css']};
 async function body(req){
  if(req.headers['content-type']?.split(';')[0]!=='application/json')fail(415,'仅接受 JSON');
  let size=0,parts=[];
  for await(const p of req){size+=p.length;if(size>4096)fail(413,'请求过大');parts.push(p)}
  let b;try{b=JSON.parse(Buffer.concat(parts).toString())}catch{fail(400,'JSON 无效')}
  if(!b||typeof b!=='object'||Array.isArray(b))fail(400,'需要 JSON 对象');
  return b;
 }
 function handler(){
  return async(req,res)=>{
   const reply=(code,x,mime='application/json')=>{res.writeHead(code,{'Content-Type':mime+'; charset=utf-8','Cache-Control':'no-store','X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Referrer-Policy':'no-referrer'});res.end(mime==='application/json'?JSON.stringify(x):x)};
   try{
    const u=req.url, method=req.method;
    if(!/^(localhost|127\.0\.0\.1)(:\d+)?$/.test(req.headers.host||''))fail(403,'仅限本机地址');
    if(req.headers.origin&&req.headers.origin!=='http://'+req.headers.host || req.headers['sec-fetch-site']==='cross-site')fail(403,'不接受跨站访问');
    if(method==='GET'&&Object.hasOwn(files,u)){const [f,m]=files[u];return reply(200,await fs.readFile(path.join(__dirname,f)),m)}
    if(method==='GET'&&u==='/pair'){
     const s=link.snapshot();
     return reply(200,[
      'AeroCopilot · 机载链路（接口契约 v1.0）',
      '目标：'+s.link.target+'（机载开热点做服务端，本机作为客户端连接）',
      '传输：TCP + NDJSON，单行 ≤ 4 KB；心跳 1 Hz；3 秒无消息判断链；ack 300 ms 重发 3 次',
      '任务：TAKEOFF(height_m 0.3–3)、TURN(angle_deg ±180)、BACK(distance_m 0.2–5)、LAND(marker_id 1–99)、FOLLOW',
      '当前：'+(s.online?'已连接':'未连接')+(s.link.error?'（'+s.link.error+'）':''),
      '排查：确认电脑已连上机载热点；在机载上确认 9527 已监听；Windows 防火墙允许本机访问该端口。',
     ].join('\n'),'text/plain');
    }
    if(method==='GET'&&u==='/api/state')return reply(200,state());
    if(method==='GET'&&u==='/api/asr/ready')return reply(200,{ready:await asr.ready()});
    if(method==='POST'&&u==='/api/asr/audio')return reply(200,await asr.audio(req));
    if(method==='POST'){
     const b=await body(req);
     if(u==='/api/preview'){const r=await parse(b.text);return reply(200,{...r,requestId:remember(b.text,r)})}
     if(u==='/api/send')return reply(200,await send(b));
    }
    fail(404,'无此接口');
   }catch(e){reply(Number.isInteger(e.code)?e.code:500,{error:Number.isInteger(e.code)?e.message:'服务处理失败'})}
  };
 }
 return {handler,state,link};
}

const makeServer=handler=>{const s=http.createServer({requestTimeout:10000,headersTimeout:10000},handler);s.keepAliveTimeout=1000;return s};

if(require.main===module){
 const host=process.env.AERO_DEVICE_HOST||'10.42.0.1';
 const port=Number(process.env.AERO_DEVICE_PORT||9527);
 const link=require('./link.cjs').create({host,port});
 const st=station({link});
 const srv=makeServer(st.handler());
 srv.on('error',e=>{console.error('不能启动本机服务:',e.message);process.exit(1)});
 srv.listen(Number(process.env.PORT||80),'127.0.0.1',()=>{
  console.log(`AeroCopilot http://127.0.0.1:${process.env.PORT||80} · 机载 ${host}:${port}`);
  link.start();
 });
}
module.exports={station,makeServer};
