"""本地单实例 SenseVoice 文件转写服务；不访问麦克风。"""
import io
import json
import logging
import os
from pathlib import Path
import re
import struct
import threading
import wave
from contextlib import asynccontextmanager
from typing import Literal

import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from pydantic import BaseModel

MODEL = "iic/SenseVoiceSmall"
RATE = 16000
MAX_FRAMES = RATE * 30
MAX_FILE = MAX_FRAMES * 2 + 8192
LOG = logging.getLogger("uvicorn.error")
model = None
device = None
state = "loading"
inference_lock = threading.Lock()


VAD_MODEL = "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"  # fsmn-vad
def _models_root():
    """模型默认放在项目外；可用 AERO_MODELS_ROOT 指定整个缓存根。"""
    explicit = os.environ.get("AERO_MODELS_ROOT")
    if explicit:
        return Path(explicit)
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / ".cache") / "AeroCopilot" / "models"


MODEL_CACHE = _models_root()
model_dirs = None


# ---------------------------------------------------------------------------
# 本地指令理解：小模型离线推理，只给规则认不出的说法用
# ---------------------------------------------------------------------------
LLM_MODEL = "Qwen2.5-0.5B-Instruct"


def _resolve_llm_dir():
    """兼容 modelscope 旧缓存与新的 hub 快照布局；可用 AERO_AI_MODEL_DIR 指定。"""
    explicit = os.environ.get("AERO_AI_MODEL_DIR")
    if explicit:
        return Path(explicit)
    legacy = MODEL_CACHE / "Qwen" / LLM_MODEL
    if legacy.is_dir():
        return legacy
    hub = MODEL_CACHE / "models"
    if hub.is_dir():
        for snapshot in sorted(hub.glob(f"*{LLM_MODEL}*/snapshots/*")):
            if (snapshot / "config.json").is_file():
                return snapshot
    return legacy


LLM_DIR = _resolve_llm_dir()
llm = None
llm_state = "idle"
llm_lock = threading.Lock()

AI_SYSTEM = """你是无人机地面站的口语理解模块。只输出一行 JSON，不要解释。
判断规则：只有整句话明确是在指挥这架飞机、或在询问它的状态时，才给出意图；闲聊、感叹、与飞行无关、拿不准的，一律 none。
takeoff 起飞/升空/离地；hover 原地停住/保持高度；land 降落/落地/下来；status 明确问电量、高度或飞行情况。
格式：{"intent":"takeoff|hover|land|status|none","height":数字或null}
只有 takeoff 且明确说了高度（单位米，0.5 到 5）才填 height，其余一律 null。
例：
离地一点点 -> {"intent":"takeoff","height":null}
飞到一米二 -> {"intent":"takeoff","height":1.2}
停着别乱动 -> {"intent":"hover","height":null}
回到地面 -> {"intent":"land","height":null}
还剩多少电 -> {"intent":"status","height":null}
天气不错 -> {"intent":"none","height":null}
你叫什么名字 -> {"intent":"none","height":null}
我有点累了 -> {"intent":"none","height":null}"""


def load_llm():
    global llm, llm_state
    llm_state = "loading"
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        if not LLM_DIR.is_dir():
            raise RuntimeError(f"模型目录不存在：{LLM_DIR}")
        tokenizer = AutoTokenizer.from_pretrained(str(LLM_DIR), local_files_only=True)
        net = AutoModelForCausalLM.from_pretrained(str(LLM_DIR), torch_dtype=torch.float32, local_files_only=True)
        net.eval()
        llm = (tokenizer, net)
        llm_state = "ok"
        LOG.info("本地理解模型已加载：%s", LLM_MODEL)
    except Exception:
        llm_state = "error"
        LOG.warning("本地理解模型未加载，指令理解继续使用规则表。")


def load_llm_after_asr():
    import time
    for _ in range(90):
        if state == "ok":
            break
        time.sleep(2)
    load_llm()


def understand_text(text):
    import torch
    tokenizer, net = llm
    messages = [{"role": "system", "content": AI_SYSTEM}, {"role": "user", "content": text}]
    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(prompt, return_tensors="pt")
    with torch.inference_mode():
        out = net.generate(**inputs, max_new_tokens=24, do_sample=False, pad_token_id=tokenizer.eos_token_id)
    return tokenizer.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True).strip()


def parse_ai_reply(reply):
    matched = re.search(r"\{[^{}]*\}", reply or "")
    if not matched:
        return None
    try:
        data = json.loads(matched.group(0))
    except json.JSONDecodeError:
        return None
    intent = data.get("intent")
    if intent not in {"takeoff", "hover", "land", "status", "none"}:
        return None
    height = data.get("height")
    if height is None:
        return {"intent": intent, "height": None}
    if isinstance(height, bool) or not isinstance(height, (int, float)):
        return None
    height = float(height)
    if not 0.5 <= height <= 5:
        return None
    return {"intent": intent, "height": height}


def resolve_source(var, model_id, allow_download):
    local = os.environ.get(var)
    if local:
        if not Path(local).is_dir():
            raise RuntimeError(f"{var} 未指向现有模型目录")
        return local
    from modelscope import snapshot_download
    return snapshot_download(model_id, cache_dir=str(MODEL_CACHE), local_files_only=not allow_download)


def build_model(target):
    from funasr import AutoModel
    return AutoModel(model=model_dirs[0], vad_model=model_dirs[1], hub="ms",
                     device=target, trust_remote_code=False, disable_update=True,
                     disable_pbar=True, disable_log=True)


def load_model(allow_download=False):
    global model_dirs, model, device, state
    try:
        import torch
        model_dirs = (resolve_source("ASR_MODEL_DIR", MODEL, allow_download),
                      resolve_source("ASR_VAD_DIR", VAD_MODEL, allow_download))
        device = "cpu"
        if torch.cuda.is_available():
            try:
                model = build_model("cuda:0")
                device = "cuda:0"
            except (RuntimeError, OSError) as exc:
                LOG.warning("CUDA 初始化失败（%s），将使用 CPU。", type(exc).__name__)
        if device == "cpu":
            model = build_model("cpu")
        state = "ok"
    except Exception:
        state = "error"
        LOG.exception("SenseVoice / VAD 加载失败，请检查依赖及模型目录，修正后重启。")


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=load_model, name="asr-load", daemon=True).start()
    threading.Thread(target=load_llm_after_asr, name="llm-load", daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.middleware("http")
async def check_request(request, call_next):
    if request.method == "POST":
        if request.headers.get("origin") or request.headers.get("transfer-encoding"):
            return JSONResponse({"detail": "仅接受本地服务转交的定长音频上传。"}, status_code=403)
        size = request.headers.get("content-length", "")
        if not size.isascii() or not size.isdigit() or len(size) > 10:
            return JSONResponse({"detail": "上传须提供有效的 Content-Length。"}, status_code=411)
        if int(size) > MAX_FILE + 8192:
            return JSONResponse({"detail": "音频超过大小限制。"}, status_code=413)
    return await call_next(request)


@app.get("/health")
def health():
    status = state
    return {"status": status, "model_loaded": status == "ok", "model": MODEL, "device": device}


def decode_wav(data):
    if len(data) > MAX_FILE:
        raise HTTPException(413, "音频超过大小限制。")
    try:
        with wave.open(io.BytesIO(data), "rb") as src:
            if (src.getcomptype(), src.getframerate(), src.getnchannels(), src.getsampwidth()) != ("NONE", RATE, 1, 2):
                raise HTTPException(415, "请使用 16 kHz 单声道 PCM16 WAV。")
            n = src.getnframes()
            if not 0 < n <= MAX_FRAMES:
                raise HTTPException(422, "音频时长须在 0 至 30 秒之间。")
            samples = src.readframes(n)
            if len(samples) != n * 2:
                raise HTTPException(422, "WAV 数据不完整。")
    except (EOFError, wave.Error, struct.error, OSError) as exc:
        raise HTTPException(415, "无法解析 WAV 音频。") from exc
    return np.frombuffer(samples, dtype="<i2").astype(np.float32) / 32768.0


@app.post("/asr/recognize")
def recognize(file: UploadFile = File(...), language: Literal["zh", "en", "yue", "ja", "ko", "auto"] = "zh"):
    try:
        audio = decode_wav(file.file.read(MAX_FILE + 1))
    finally:
        file.file.close()
    if state != "ok":
        raise HTTPException(503, "模型加载失败，请检查识别服务日志。" if state == "error" else "模型仍在加载。")
    if not inference_lock.acquire(blocking=False):
        raise HTTPException(429, "正在处理上一段音频。")
    global device, model
    try:
        options = dict(input=audio, fs=RATE, language=language, use_itn=True, batch_size_s=30)
        try:
            result = model.generate(**options, cache={})
        except RuntimeError as exc:
            if device != "cuda:0" or not any(word in str(exc).lower() for word in ("cuda", "cudnn", "cublas", "out of memory")):
                raise
            LOG.warning("CUDA 推理失败，切换 CPU 重试当前请求。")
            model = build_model("cpu")
            device = "cpu"
            result = model.generate(**options, cache={})
        text = "".join(re.sub(r"<\|[^|<>]*\|>", "", row.get("text", "")) for row in (result or []))
        return {"text": text.strip(), "model": MODEL, "language": language, "duration": len(audio) / RATE}
    except Exception as exc:
        LOG.error("识别失败：%s", type(exc).__name__)
        raise HTTPException(500, "本地模型推理失败，请检查服务日志。") from exc
    finally:
        inference_lock.release()


class AiText(BaseModel):
    text: str


@app.get("/ai/health")
def ai_health():
    return {"status": llm_state, "model": LLM_MODEL}


@app.post("/ai/understand")
def ai_understand(req: AiText):
    if llm_state != "ok":
        raise HTTPException(503, "本地理解模型尚未就绪。")
    text = (req.text or "").strip()
    if not text or len(text) > 200:
        raise HTTPException(422, "文本长度不符合要求。")
    if not llm_lock.acquire(blocking=False):
        raise HTTPException(429, "正在理解上一句话。")
    try:
        result = parse_ai_reply(understand_text(text))
        if not result:
            raise HTTPException(422, "这句话没理解出来。")
        return result
    except HTTPException:
        raise
    except Exception:
        LOG.warning("本地理解模型推理失败。")
        raise HTTPException(500, "本地理解模型推理失败。")
    finally:
        llm_lock.release()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true", help="下载依赖模型到项目缓存并执行加载检查")
    if parser.parse_args().prepare:
        load_model(allow_download=True)
        if state != "ok":
            raise SystemExit(1)
        print(f"ASR ready ({device})")
    else:
        import uvicorn
        uvicorn.run(app, host="127.0.0.1", port=8899, access_log=False, proxy_headers=False)
