'use strict';
// Only ever forward audio to the loopback ASR service, never to the RDK or Internet.
const root='http://127.0.0.1:8899';
const fail=(code,message)=>{throw Object.assign(Error(message),{code})};
const maxBytes=44+16000*2*31;
function validWav(b){return b.length>=46 && b.toString('ascii',0,4)==='RIFF' && b.readUInt32LE(4)===b.length-8 && b.toString('ascii',8,16)==='WAVEfmt ' && b.readUInt32LE(16)===16 && b.readUInt16LE(20)===1 && b.readUInt16LE(22)===1 && b.readUInt32LE(24)===16000 && b.readUInt32LE(28)===32000 && b.readUInt16LE(32)===2 && b.readUInt16LE(34)===16 && b.toString('ascii',36,40)==='data' && b.readUInt32LE(40)===b.length-44 && b.length%2===0}
function adapter(url=root){let active=0;return {
 async ready(){try{const r=await fetch(url+'/health',{redirect:'error',signal:AbortSignal.timeout(1800)});if(!r.ok)return false;const j=await r.json();return j.model_loaded===true}catch{return false}},
 async audio(req){if(req.headers['content-type']?.split(';')[0]!=='audio/wav')fail(415,'仅接受 WAV 音频');if(active>=2)fail(429,'识别正在进行，请稍后重试');active++;
 try{const parts=[];let n=0;for await(const chunk of req){n+=chunk.length;if(n>maxBytes)fail(413,'单次语音过长');parts.push(chunk)}const b=Buffer.concat(parts);if(!validWav(b))fail(422,'录音格式不正确，请重新录音');const form=new FormData();form.append('file',new Blob([b],{type:'audio/wav'}),'voice.wav');
 let text;try{const r=await fetch(url+'/asr/recognize?language=zh',{method:'POST',body:form,redirect:'error',signal:AbortSignal.timeout(30000)});if(!r.ok)throw Error();const j=await r.json();if(typeof j.text!=='string')throw Error();text=j.text.replace(/<\|[^|<>]*\|>/g,'').trim()}catch{fail(503,'本机语音服务未就绪或识别超时，请稍后重试')}
 return {text};}finally{active--}}
}}
module.exports={adapter,validWav};
