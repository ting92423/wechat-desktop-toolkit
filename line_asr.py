"""本機把語音檔轉成台灣繁體中文逐字稿（給 LINE 語音訊息用；完全離線，不連網）。

用法（系統 Python 3.11，一律加 -I）：
  python -I line_asr.py <音檔> [更多音檔...]
選項：
  --model large-v3-turbo|medium|small   預設 large-v3-turbo
  --device auto|cuda|cpu                預設 auto（有 GPU 用 GPU，失敗自動改 CPU）
  --force                               已轉過也重轉
  --quiet                               不印轉文字程式的進度
程式裡用：
  sys.path.insert(0, "<這個資料夾>"); import line_asr
  results = line_asr.transcribe(["a.m4a", "b.m4a"])
  # 每個音檔一個 dict（順序同輸入）：path text language duration seconds device model error skipped
  #   sha1 txt_path json_path segments；error 不是 None 就是失敗（程式不會因此當掉）。

做法：
  - 真正轉文字的是同資料夾的 asr_worker.py，用裝了 faster-whisper 的 Python 跑（預設就是執行這支程式的 Python），
    優先權設「低於標準」，老闆在用電腦時不會卡。環境變數 LINE_ASR_PYTHON 可換別的 Python。
  - 模型只載入一次；GPU 失敗改 CPU；記憶體不夠降級模型。只用本機已下載的模型，不下載（要先執行一次 download_asr_model.py）。
  - worker 會印進度（載入模型、第幾個檔、轉到第幾秒）；完全沒輸出超過 IDLE_TIMEOUT 秒就當卡住、停掉。
    呼叫端結束（例如被排程砍掉）時 worker 自己跟著結束，不留在背景佔顯示卡。
  - 優先權「低於標準」：別的程式吃滿 CPU 時會分不到 CPU、慢很多（12/15 實測 3.65 秒的音檔轉了 49 秒），看進度就知道它還在跑。
  - 模型輸出用 OpenCC s2twp 轉台灣繁體，再修 臺→台、賬→帳、中文旁的半形標點改全形、中文字間的空白改逗號。
  - 結果寫在音檔旁邊：同名 .txt（只有一行逐字稿）和同名 .asr.json（完整資訊，含音檔 sha1）。
    .txt 在、音檔 sha1 沒變就跳過不重轉。失敗不寫檔，下次會重試。
  - 不在 LINE 自己的資料夾（%LOCALAPPDATA%\\LINE）裡寫檔：LINE 快取裡的語音檔請先複製出來再轉。
逐字稿是私人資料：只存在本機音檔旁邊，不送外部服務。
"""
import argparse
import collections
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "asr_worker.py")
DEFAULT_PYTHON = sys.executable
LINE_DIR = os.path.join(os.environ["LOCALAPPDATA"], "LINE") if os.environ.get("LOCALAPPDATA") else None
# 轉文字程式這麼久（秒）完全沒有輸出（結果和進度都沒有）就當它卡住、停掉它。
# 它載入模型時會先印一行、每轉一段印一次進度；12/15 電腦滿載時載入模型最久約 7 分鐘，留一倍餘裕。
IDLE_TIMEOUT = 900

try:
    from opencc import OpenCC

    _CC = OpenCC("s2twp")
except Exception:  # 沒有 OpenCC 就照原樣輸出（.asr.json 的 opencc 欄會是 false）
    _CC = None

_CJK = r"[\u3400-\u9fff\uf900-\ufaff]"
_PUNCT = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}


# ---------- 轉台灣繁體 ----------
def to_tw(text):
    """簡轉台灣繁體（含台灣慣用詞），再修台灣慣用字與標點。英文句子裡的標點不動。"""
    t = _CC.convert(text) if _CC else text
    t = t.replace("臺", "台").replace("賬", "帳").replace("﹐", "，").replace("﹖", "？")
    t = re.sub(rf"(?<={_CJK})\s*([,?!:;])\s*|\s*([,?!:;])\s*(?={_CJK})",
               lambda m: _PUNCT[m.group(1) or m.group(2)], t)
    t = re.sub(rf"(?<={_CJK})\s+(?={_CJK})", "，", t)  # 中文字之間的空白多半是停頓
    return t.replace("\r", " ").replace("\n", " ").strip()


# ---------- 結果檔 ----------
def sidecar_paths(audio):
    """音檔旁邊的同名 .txt 和 .asr.json（沒有副檔名的音檔就直接接上去）。"""
    base = os.path.splitext(audio)[0]
    return base + ".txt", base + ".asr.json"


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def _previous(txt, js, sha1):
    """已轉過而且音檔沒變就回傳上次的 .asr.json 內容，否則 None。"""
    if not (os.path.isfile(txt) and os.path.isfile(js)):
        return None
    try:
        with open(js, encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("sha1") != sha1 or info.get("error") or not isinstance(info.get("text"), str):
        return None
    return info


def _inside_line_dir(path):
    if not LINE_DIR:
        return False
    root = os.path.normcase(os.path.abspath(LINE_DIR)).rstrip("\\/") + os.sep
    return os.path.normcase(path).startswith(root)


def _finish(res, item):
    """把 worker 交回的一筆轉成台灣繁體、寫結果檔，填進 res。"""
    for k in ("language", "duration", "seconds", "device", "model"):
        res[k] = item.get(k)
    if item.get("error"):
        res["error"] = str(item["error"])
        if item.get("setup_error"):  # 缺套件或缺模型，不是這個音檔的問題；呼叫端不該算成一次失敗
            res["setup_error"] = True
        return
    text = to_tw(item.get("text") or "")
    segs = [dict(s, text=to_tw(s.get("text") or "")) for s in item.get("segments") or [] if isinstance(s, dict)]
    try:
        info = {
            "audio": os.path.basename(res["abs_path"]), "path": res["abs_path"], "sha1": res["sha1"],
            "size": os.path.getsize(res["abs_path"]), "text": text,
            "language": res["language"], "duration": res["duration"], "seconds": res["seconds"],
            "device": res["device"], "model": res["model"], "error": None,
            "note": item.get("note"), "segments": segs, "dropped": [to_tw(str(d)) for d in item.get("dropped") or []],
            "opencc": _CC is not None, "priority_class": item.get("priority_class"),
            "created": datetime.now().isoformat(timespec="seconds"),
        }
        _write_atomic(res["txt_path"], text + "\n")
        _write_atomic(res["json_path"], json.dumps(info, ensure_ascii=False, indent=1) + "\n")
    except OSError as e:
        res["error"] = f"轉好了但寫不進結果檔：{e}"
        return
    res.update(text=text, segments=segs, note=info["note"], priority_class=info["priority_class"])


# ---------- 叫 worker ----------
def _run_worker(jobs, model, device, python, on_result, log, idle_timeout, time_limit=None, startup_timeout=None):
    """叫 asr_worker.py（低於標準優先權），每交回一筆就呼叫 on_result。回傳沒做完時的原因（做完回 None）。

    idle_timeout：worker 這麼久完全沒輸出（stdout 結果、stderr 進度都沒有）就停掉它。
    time_limit：整批最多花幾秒（None＝不限）；到了就停掉，已交回的照樣算，沒轉完的回傳原因。
    startup_timeout：worker 第一次輸出之前最多等幾秒（None＝跟 idle_timeout 一樣）。電腦滿載時低優先權的 worker
    光是啟動就可能要十幾秒（12/15 實測 11.75 秒），這段不該被當成卡住。"""
    flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen([python, "-I", WORKER, "--model", model, "--device", device,
                                 "--parent-pid", str(os.getpid())],   # 我被砍掉時 worker 也會自己結束
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=flags)
    except OSError as e:
        return f"叫不起轉文字程式（{python}）：{e}"
    lines, tail = queue.Queue(), collections.deque(maxlen=20)
    started = time.monotonic()
    last_output = [started]   # 最後一次看到 worker 任何輸出的時間（兩條讀取執行緒都會更新）
    seen = [False]            # worker 有沒有輸出過任何東西（還沒有就用 startup_timeout）

    def pump_out():
        for raw in proc.stdout:
            last_output[0] = time.monotonic()
            seen[0] = True
            lines.put(raw)
        lines.put(None)

    def pump_err():
        for raw in proc.stderr:
            last_output[0] = time.monotonic()
            seen[0] = True
            s = raw.decode("utf-8", "replace").rstrip()
            tail.append(s)
            if log:
                try:
                    log(s)
                except Exception:
                    pass  # 印進度出錯不能停止讀 stderr（不讀的話 worker 會塞住）

    readers = [threading.Thread(target=f, daemon=True) for f in (pump_out, pump_err)]
    for t in readers:
        t.start()
    try:
        proc.stdin.write(json.dumps(jobs, ensure_ascii=False).encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass  # worker 已經先結束了，下面從結束碼和 stderr 看原因
    wanted, done, reason = {j["id"] for j in jobs}, set(), None
    while True:
        now = time.monotonic()
        if time_limit is not None and now - started >= time_limit:
            proc.kill()
            reason = f"超過這次可用的時間（{time_limit:.0f} 秒），沒轉完的下次再轉"
            break
        limit = idle_timeout if seen[0] or startup_timeout is None else max(idle_timeout, startup_timeout)
        if now - last_output[0] >= limit:
            proc.kill()
            reason = f"轉文字程式超過 {limit:g} 秒沒有交出結果、也沒有任何進度，已停止"
            break
        wait = limit - (now - last_output[0])
        if time_limit is not None:
            wait = min(wait, time_limit - (now - started))
        try:
            raw = lines.get(timeout=max(0.05, min(wait, 2.0)))   # 最多 2 秒醒來一次，重看上面兩個條件
        except queue.Empty:
            continue
        if raw is None:
            break
        try:
            item = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue  # 不是結果行就略過
        if isinstance(item, dict) and item.get("id") in wanted and item["id"] not in done:
            done.add(item["id"])
            on_result(item)
    code = proc.wait()
    for t in readers:
        t.join(timeout=5)
    if not any(t.is_alive() for t in readers):
        proc.stdout.close()
        proc.stderr.close()
    if reason is None and done != wanted:
        last = next((s for s in reversed(tail) if s.strip()), "")
        reason = f"轉文字程式中途結束（結束碼 {code}）" + (f"：{last[-200:]}" if last else "")
    return reason


def transcribe(paths, model="large-v3-turbo", device="auto", *, force=False, python=None, log=None,
               idle_timeout=IDLE_TIMEOUT, time_limit=None, startup_timeout=None):
    """把音檔轉成台灣繁體逐字稿，寫成音檔旁邊的 .txt／.asr.json。回傳每個音檔一個 dict（順序同輸入）。

    任何問題（找不到音檔、找不到 venv、沒有 faster_whisper、模型載不起來、worker 當掉）都寫在該筆的 error，不丟例外。
    python：轉文字用的 Python（預設環境變數 LINE_ASR_PYTHON，再來執行這支程式的 Python）。
    log：收轉文字程式進度訊息的函式（例如 print），None 就不印。進度只有載入模型、第幾個檔、轉到第幾秒，不含逐字稿。
    idle_timeout：轉文字程式這麼多秒完全沒輸出就當它卡住、停掉。
    time_limit：整批最多花幾秒（None＝不限；排程用來趕在工作排程器的 1 小時上限前收手），沒轉完的寫在 error。
    startup_timeout：轉文字程式第一次輸出前最多等幾秒（None＝同 idle_timeout）。
    """
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    results, jobs, by_audio, by_txt, aliases = [], [], {}, {}, []
    for i, p in enumerate(paths):
        ap = os.path.abspath(os.fspath(p))
        txt, js = sidecar_paths(ap)
        res = {"path": os.fspath(p), "abs_path": ap, "text": None, "language": None, "duration": None,
               "seconds": None, "device": None, "model": None, "error": None, "skipped": False,
               "sha1": None, "txt_path": txt, "json_path": js}
        results.append(res)
        key = os.path.normcase(ap)
        if key in by_audio:  # 同一個檔重複給：共用結果
            aliases.append((i, by_audio[key]))
            continue
        if not os.path.isfile(ap):
            res["error"] = "找不到音檔"
            continue
        if _inside_line_dir(ap):
            res["error"] = "音檔在 LINE 的資料夾裡；為了不動 LINE 的檔案，請先複製到別處再轉"
            continue
        if os.path.normcase(txt) in by_txt:
            res["error"] = f"跟 {results[by_txt[os.path.normcase(txt)]]['path']} 會寫到同一個 .txt，請改檔名"
            continue
        by_audio[key], by_txt[os.path.normcase(txt)] = i, i
        try:
            res["sha1"] = sha1_of(ap)
        except OSError as e:
            res["error"] = f"讀不到音檔：{e}"
            continue
        prev = None if force else _previous(txt, js, res["sha1"])
        if prev:
            res.update({k: prev.get(k) for k in ("text", "language", "duration", "seconds", "device", "model",
                                                  "segments", "note")}, skipped=True)
        else:
            jobs.append({"id": i, "path": ap})
    if jobs:
        py = python or os.environ.get("LINE_ASR_PYTHON") or DEFAULT_PYTHON
        if not os.path.isfile(py):
            reason = f"找不到語音轉文字用的 Python：{py}（要裝了 faster-whisper；可用環境變數 LINE_ASR_PYTHON 指定）"
        elif not os.path.isfile(WORKER):
            reason = f"找不到 {WORKER}"
        else:
            got = set()

            def on_result(item):
                got.add(item["id"])
                try:
                    _finish(results[item["id"]], item)
                except Exception as e:  # 一筆怪資料不能弄垮整批
                    results[item["id"]]["error"] = f"整理結果時出錯：{type(e).__name__}: {e}"

            reason = _run_worker(jobs, model, device, py, on_result, log, idle_timeout, time_limit, startup_timeout)
            jobs = [j for j in jobs if j["id"] not in got]
        for j in jobs:
            results[j["id"]]["error"] = reason or "轉文字程式沒有交回這個檔的結果"
    for i, src in aliases:
        results[i].update({k: v for k, v in results[src].items() if k != "path"})
    for res in results:
        res.pop("abs_path", None)
    return results


# ---------- 命令列 ----------
def main(argv=None):
    if sys.stdout:  # pythonw 沒有 stdout
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # -I 會忽略 PYTHONIOENCODING
    if sys.stderr:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="本機把語音檔轉成台灣繁體逐字稿（寫成音檔旁的 .txt／.asr.json）")
    ap.add_argument("files", nargs="+", help="音檔（m4a、aac、wav、mp3…）")
    ap.add_argument("--model", default="large-v3-turbo", choices=["large-v3-turbo", "medium", "small"])
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--force", action="store_true", help="已轉過也重轉")
    ap.add_argument("--quiet", action="store_true", help="不印轉文字程式的進度")
    a = ap.parse_args(argv)
    log = None if a.quiet else (lambda s: print(s, file=sys.stderr, flush=True))
    results = transcribe(a.files, a.model, a.device, force=a.force, log=log)
    tally, audio_sec, work_sec = collections.Counter(), 0.0, 0.0
    for r in results:
        name = os.path.basename(r["path"])
        if r["error"]:
            tally["失敗"] += 1
            print(f"失敗\t{name}\t{r['error']}", flush=True)
            continue
        kind = "跳過（已轉過）" if r["skipped"] else "轉好"
        tally[kind] += 1
        if not r["skipped"]:
            audio_sec += r["duration"] or 0
            work_sec += r["seconds"] or 0
        print(f"{kind}\t{name}\t{r['duration']}s/{r['seconds']}s\t{r['device']}/{r['model']}\t{r['text']}", flush=True)
    summary = "、".join(f"{k} {v}" for k, v in tally.items())
    speed = f"，音長 {audio_sec:.0f} 秒、花 {work_sec:.1f} 秒（{audio_sec / work_sec:.1f} 倍速）" if work_sec else ""
    print(f"共 {len(results)} 檔：{summary}{speed}", flush=True)
    return 1 if tally["失敗"] else 0


if __name__ == "__main__":
    sys.exit(main())
