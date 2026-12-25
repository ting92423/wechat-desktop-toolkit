"""語音轉文字的工作程式（faster-whisper）。由 line_asr.py 用子行程叫，平常不要直接跑。

一定要用裝了 faster-whisper 的 Python（例如 pip install faster-whisper opencc-python-reimplemented 過的 Python），一律加 -I：
  python -I asr_worker.py [--model large-v3-turbo|medium|small]
      [--device auto|cuda|cpu] [--threads 8] [--beam 5] [--language zh] [--parent-pid <叫我的程式 pid>]
stdin：JSON 清單，每項是音檔路徑字串，或 {"id": 任意值, "path": 路徑}。
stdout：每轉完一個檔就印一行 JSON：id、path、text、language、duration、seconds、device、model、error，
        另有 segments（每段起訖秒數與文字）、dropped（被當成幻覺丟掉的段落）、note、priority_class。
        text 是模型原文（可能是簡體）；轉台灣繁體由 line_asr.py 做。
stderr：進度（載入模型、第幾個檔、轉到第幾秒；不印逐字稿內容），line_asr.py 靠它判斷「還活著」。
結束碼：0 正常（個別檔案失敗看那一行的 error）；2 stdin 不是 JSON 清單；
        3 這個 Python 沒有 faster_whisper；4 所有模型／裝置都載入失敗（這兩種也會先每檔印一行 error，
          並附 setup_error=true：是環境還沒裝好，不是那個音檔的問題）；
        5 叫我的程式（--parent-pid）已經結束（例如被排程砍掉），我也跟著停，不留在背景佔顯示卡。

行為（照 12/15 原型實測的做法）：
  * 模型只載入一次；暖機只跑一次編碼＋一步解碼（不拿靜音跑完整轉錄，模型會對靜音亂編字）。
  * GPU 載入或執行失敗自動改 CPU；記憶體不夠就降級模型（large-v3-turbo → medium → small）。
  * large-v3-turbo、int8、beam 5、language=zh（英文照樣輸出英文）、繁中 initial_prompt、
    vad_filter（只送有人聲的部分）、condition_on_previous_text=False（避免一句錯一路錯）。
  * 完全離線：只用本機已下載的模型（local_files_only＋HF_HUB_OFFLINE），不下載。
    模型要先由使用者執行 download_asr_model.py 下載一次。
  * 別的程式庫若往 stdout 印東西，一律改送 stderr，stdout 只留一行一筆的 JSON。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

SR = 16000
MODEL_IDS = {
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "medium": "medium",
    "small": "small",
}
DEFAULT_MODEL = "large-v3-turbo"
ALIASES = {"turbo": "large-v3-turbo"}
# 粗估需要的顯示卡記憶體（MiB，int8，含執行時暫存）
VRAM_NEED = {"large-v3-turbo": 1500, "medium": 1500, "small": 600}
DOWNGRADE = {"large-v3-turbo": "medium", "medium": "small", "small": None}
PROMPT_ZH = "以下是台灣華語的語音訊息，使用繁體中文和標點符號。"
# Whisper 對著靜音／雜音常編出的字幕腔；只在模型自己也沒把握時才丟（丟掉的記在 dropped）
HALLU = re.compile(r"(字幕|Amara|訂閱|订阅|點贊|点赞|點讚|明鏡|欄目|栏目|感謝觀看|谢谢观看|請不吝)")
END_PUNCT = re.compile(r"[。，？！、；：,.?!…]$")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg):
    print(f"[asr_worker] {msg}", file=sys.stderr, flush=True)


def protocol_stream():
    """stdout 只留給結果；別的程式庫（含 C 層）印到 stdout 的東西改送 stderr。"""
    out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", newline="\n")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    return out


def priority_class():
    """回報自己的優先權類別（0x4000＝低於標準），讓呼叫端確認真的有降優先權。"""
    if os.name != "nt":
        return None
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetPriorityClass.argtypes = [ctypes.c_void_p]
    return kernel32.GetPriorityClass(kernel32.GetCurrentProcess())


def watch_parent(pid, exit_code=5):
    """叫我的程式結束時（被排程砍掉、當掉）我也結束：開一條背景執行緒等它的 process handle。
    只在 Windows 有作用；pid 空的就不看。它已經不在了就直接結束。"""
    if os.name != "nt" or not pid:
        return False
    import ctypes
    import threading
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    handle = kernel32.OpenProcess(0x00100000, False, int(pid))   # SYNCHRONIZE：只用來等它結束
    if not handle:
        if ctypes.get_last_error() == 87:   # ERROR_INVALID_PARAMETER：沒有這個 pid＝它已經結束
            log(f"叫我的程式（pid {pid}）已經不在了，停止")
            os._exit(exit_code)
        log(f"看不到叫我的程式（pid {pid}，錯誤 {ctypes.get_last_error()}），不盯它，照常轉")
        return False

    def wait():
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        log(f"叫我的程式（pid {pid}）已經結束，我也停止（不留在背景佔顯示卡）")
        os._exit(exit_code)

    threading.Thread(target=wait, daemon=True).start()
    return True


def read_jobs():
    data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError("要的是 JSON 清單")
    jobs = []
    for i, item in enumerate(data):
        if isinstance(item, str):
            jobs.append({"id": i, "path": item})
        elif isinstance(item, dict) and isinstance(item.get("path"), str):
            jobs.append({"id": item.get("id", i), "path": item["path"]})
        else:
            raise ValueError(f"第 {i} 項不是音檔路徑")
    return jobs


def emit(out, job, **fields):
    row = {"id": job["id"], "path": job["path"], "text": None, "language": None, "duration": None,
           "seconds": None, "device": None, "model": None, "error": None}
    row.update(fields)
    out.write(json.dumps(row, ensure_ascii=False) + "\n")
    out.flush()


# ---------- GPU 需要的 DLL（cuBLAS / cuDNN） ----------
def add_cuda_dll_dirs():
    cands = [os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", sub, "bin")
             for sub in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime")]
    # 備援：系統 Python 的 torch 附的 CUDA DLL（venv 已有 cuBLAS 就不用）
    torch_lib = os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python311\Lib\site-packages\torch\lib")
    found_cublas = False
    for d in cands + [torch_lib]:
        if not os.path.isdir(d) or (found_cublas and d == torch_lib):
            continue
        try:
            os.add_dll_directory(d)
        except OSError:
            continue
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
        if os.path.exists(os.path.join(d, "cublas64_12.dll")):
            found_cublas = True


def free_vram_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return None


def join_segments(texts, language):
    if language not in ("zh", "ja", "yue"):
        return " ".join(texts)
    text = ""
    for t in texts:
        if text:
            if text[-1].isascii() and t[0].isascii():
                text += " "  # 英文接英文：空一格，不插中文逗號
            elif not END_PUNCT.search(text):
                text += "，"  # 兩段之間沒標點就補逗號，避免兩句黏在一起
        text += t
    return re.sub(r"(?<=[A-Za-z][.?!,])(?=[A-Za-z])", " ", text)  # 英文句子黏在一起時補空白


def is_missing_model(exc):
    """本機沒有這個模型（huggingface_hub 在離線時丟的錯）。用名稱比對，不多匯入一個套件。"""
    return any(cls.__name__ == "LocalEntryNotFoundError" for cls in type(exc).__mro__)


def is_resource_error(msg):
    low = msg.lower()
    return "memory" in low or "alloc" in low


class Engine:
    def __init__(self, model, device, threads):
        self.threads = threads
        self.model_name = None
        self.device = None
        self.m = None
        self.load(ALIASES.get(model, model), device)

    def _try(self, name, device):
        t = time.time()
        log(f"載入模型 {name}（{device}）中…（通常 10～30 秒；硬碟冷或電腦很忙時可能好幾分鐘）")
        m = WhisperModel(MODEL_IDS[name], device=device, compute_type="int8",  # GTX 1660 實測 int8 最快
                         cpu_threads=self.threads, local_files_only=True)
        # 暖機只跑一次編碼器＋一步解碼，確定 cuBLAS/cuDNN 載得到、記憶體夠
        m.detect_language(audio=np.full(SR, 1e-4, np.float32))
        log(f"模型 {name} 載入於 {device}（int8），{time.time() - t:.1f} 秒")
        return m

    def load(self, name, device):
        order = []
        if device in ("auto", "cuda"):
            free = free_vram_mib()
            n = name
            if free is not None:
                while n and VRAM_NEED[n] > free:
                    log(f"顯示卡剩 {free} MiB，不夠跑 {n}")
                    n = DOWNGRADE[n]
            if n:
                order.append((n, "cuda"))
        if device in ("auto", "cpu") or not order:
            order.append((name, "cpu"))
        last = None
        for n, d in order:
            while n:
                try:
                    self.m = self._try(n, d)
                    self.model_name, self.device = n, d
                    return
                except Exception as e:  # DLL 找不到、CUDA 記憶體不足、模型不在本機…
                    last = e
                    log(f"{n}@{d} 失敗：{type(e).__name__}: {str(e)[:160]}")
                    if is_resource_error(str(e)):
                        n = DOWNGRADE[n]  # 記憶體不夠 → 降級
                    else:
                        break  # 其他錯誤（例如 GPU 不能用）→ 換下一個裝置
        self.m = None
        if is_missing_model(last):
            option = "" if n == DEFAULT_MODEL else f" --model {n}"
            raise RuntimeError(f"還沒下載語音模型 {n}，請先執行一次：python -I download_asr_model.py{option}")
        raise RuntimeError(f"所有模型／裝置都載入失敗：{type(last).__name__}: {last}")

    def fallback(self):
        """執行中出錯：GPU → CPU 同模型；CPU → 降一級模型。換不了回傳 False。"""
        if self.device == "cuda":
            log("GPU 執行出錯，改用 CPU")
            self.m = None
            self.load(self.model_name, "cpu")
            return True
        nxt = DOWNGRADE.get(self.model_name)
        if nxt:
            self.m = None
            self.load(nxt, "cpu")
            return True
        return False

    def transcribe_one(self, path, language, beam, label=""):
        t0 = time.time()
        audio = decode_audio(path, sampling_rate=SR)  # 16kHz 單聲道；m4a/aac/wav/mp3 都可以
        total = len(audio) / SR
        log(f"{label}開始，音長 {total:.1f} 秒（{self.device}/{self.model_name}）")
        kw = dict(language=language, beam_size=beam, vad_filter=True, vad_parameters=VAD,
                  condition_on_previous_text=False)
        if language == "zh":
            kw["initial_prompt"] = PROMPT_ZH
        segs, dropped = [], []
        for s in self.m.transcribe(audio, **kw)[0]:
            log(f"{label}轉到 {s.end:.1f}／{total:.1f} 秒")   # 只印進度，不印內容
            txt = s.text.strip()
            if not txt:
                continue
            unsure = s.no_speech_prob > 0.3 or s.avg_logprob < -0.8
            if (HALLU.search(txt) and unsure) or (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0):
                dropped.append(txt)
                continue
            segs.append(dict(start=round(s.start, 2), end=round(s.end, 2), text=txt))
        out = dict(text=join_segments([x["text"] for x in segs], language), language=language,
                   duration=round(len(audio) / SR, 2), seconds=round(time.time() - t0, 2),
                   device=self.device, model=self.model_name, segments=segs)
        if not segs:
            out["note"] = "no_speech"
        if dropped:
            out["dropped"] = dropped
        return out

    def transcribe_file(self, path, language="zh", beam=5, label=""):
        for _ in range(4):
            if self.m is None:
                return dict(error="模型已無法使用（前面換裝置／降級都失敗）")
            try:
                return self.transcribe_one(path, language, beam, label)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                gpu_or_memory = isinstance(e, RuntimeError) and (
                    "CUDA" in msg or "cuBLAS" in msg or "cudnn" in msg.lower() or is_resource_error(msg))
                if not gpu_or_memory:
                    return dict(error=msg[:300], device=self.device, model=self.model_name)
                try:
                    if not self.fallback():
                        return dict(error=msg[:300], device=self.device, model=self.model_name)
                except Exception as e2:  # 換裝置／降級也載不起來
                    return dict(error=f"{msg[:150]}；改用別的裝置也失敗：{str(e2)[:150]}")
        return dict(error="重試太多次", device=self.device, model=self.model_name)


def main():
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    out = protocol_stream()
    ap = argparse.ArgumentParser(description="語音轉文字工作程式（給 line_asr.py 叫）")
    ap.add_argument("--model", default=DEFAULT_MODEL, choices=sorted(MODEL_IDS) + sorted(ALIASES))
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--threads", type=int, default=8, help="CPU 執行緒（只影響 CPU 模式）")
    ap.add_argument("--beam", type=int, default=5)
    ap.add_argument("--language", default="zh")
    ap.add_argument("--parent-pid", type=int, default=0, help="叫我的程式的 pid；它結束我就跟著結束")
    a = ap.parse_args()
    watch_parent(a.parent_pid)
    try:
        jobs = read_jobs()
    except Exception as e:
        log(f"stdin 讀不懂：{type(e).__name__}: {e}")
        return 2
    if not jobs:
        return 0
    prio = priority_class()

    def fail_all(msg, code):
        log(msg)
        for job in jobs:
            emit(out, job, error=msg, setup_error=True, priority_class=prio)
        return code

    os.environ["HF_HUB_OFFLINE"] = "1"  # 不准下載模型
    add_cuda_dll_dirs()
    global np, WhisperModel, VadOptions, VAD, decode_audio
    try:
        import numpy as np
        from faster_whisper import WhisperModel
        from faster_whisper.audio import decode_audio
        from faster_whisper.vad import VadOptions
    except Exception as e:
        return fail_all(f"這個 Python（{sys.executable}）沒有 faster_whisper 或它需要的套件"
                        f"（{type(e).__name__}: {e}）；要用裝了 faster-whisper 的 venv，例如 pip install faster-whisper 過的 Python", 3)
    VAD = VadOptions(min_silence_duration_ms=700, speech_pad_ms=400)
    try:
        eng = Engine(a.model, a.device, a.threads)
    except Exception as e:
        return fail_all(f"模型載入失敗：{e}"[:400], 4)
    for number, job in enumerate(jobs, 1):
        label = f"第 {number}/{len(jobs)} 個："
        emit(out, job, **eng.transcribe_file(job["path"], a.language, a.beam, label), priority_class=prio)
    return 0


if __name__ == "__main__":
    sys.exit(main())
