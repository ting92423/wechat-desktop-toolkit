"""微信語音轉文字（M7）。

管線：media_0.db 的 VoiceInfo.voice_data（微信 SILK，開頭多 1 個 byte）
      → pilk 解成 PCM → 包成 WAV → faster-whisper 逐字稿。

語音辨識重用另一個引擎（LINE）現成的 line_asr（含 faster-whisper 環境與模型），
不在本模組重裝。對應關係：message 的 server_id ＝ VoiceInfo.svr_id（實測 1419/1652 命中，
其餘為已清除本地資料的舊語音）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import wave

import pilk

# 重用 LINE 引擎的語音辨識（可用環境變數覆寫其所在資料夾）。
# 語音轉文字共用 line_asr.py（通用程式，本專案同資料夾已附一份；也可用環境變數指到別處）
_LINE_READER_DIR = os.environ.get("LINE_READER_DIR", os.path.dirname(os.path.abspath(__file__)))
_PCM_RATE = 24000  # 微信語音取樣率


def _strip_wechat_prefix(voice_data: bytes) -> bytes:
    """微信在 SILK 前多放 1 個 byte（通常 0x02），去掉它讓開頭對齊 #!SILK_V3。"""
    vd = bytes(voice_data)
    return vd[1:] if vd[:1] == b"\x02" else vd


def audio_kind(voice_data: bytes) -> str:
    """只看開頭特徵判斷格式，不解內容。回 'SILK' / 'AMR' / '?'。"""
    body = _strip_wechat_prefix(voice_data)
    if body[:9] == b"#!SILK_V3":
        return "SILK"
    if bytes(voice_data)[:5] == b"#!AMR" or body[:5] == b"#!AMR":
        return "AMR"
    return "?"


def voice_data_to_wav(voice_data: bytes, out_wav: str, pcm_rate: int = _PCM_RATE) -> dict:
    """VoiceInfo.voice_data → 單聲道 16-bit WAV。回 {ok, kind, seconds, error}。"""
    kind = audio_kind(voice_data)
    if kind != "SILK":
        # AMR（此機僅 4 筆）等非 SILK 暫不支援；需要時可接 ffmpeg。
        return {"ok": False, "kind": kind, "seconds": None,
                "error": f"非 SILK（{kind}），暫不支援"}
    body = _strip_wechat_prefix(voice_data)
    with tempfile.TemporaryDirectory() as td:
        silk = os.path.join(td, "a.silk")
        pcm = os.path.join(td, "a.pcm")
        with open(silk, "wb") as f:
            f.write(body)
        pilk.decode(silk, pcm, pcm_rate=pcm_rate)
        with open(pcm, "rb") as f:
            data = f.read()
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(pcm_rate)
        w.writeframes(data)
    seconds = round(len(data) / (pcm_rate * 2), 1)
    return {"ok": True, "kind": "SILK", "seconds": seconds, "error": None}


def fetch_voice(media_db, server_id: int) -> bytes | None:
    """用 message 的 server_id 從 media_0.db 的 VoiceInfo 取 voice_data；取不到回 None。
    media_db：wechat_db.WeChatDB（或有 .query 的物件）。"""
    if not server_id:
        return None
    rows = media_db.query("SELECT voice_data FROM VoiceInfo WHERE svr_id=?", (server_id,))
    if rows and rows[0][0] is not None:
        return bytes(rows[0][0])
    return None


def _line_asr():
    if _LINE_READER_DIR not in sys.path:
        sys.path.insert(0, _LINE_READER_DIR)
    import line_asr
    return line_asr


def transcribe_voice(voice_data: bytes, *, model: str = "large-v3-turbo",
                     device: str = "auto") -> dict:
    """voice_data → WAV → line_asr 逐字稿。回 line_asr 的單筆結果
    {path,text,language,duration,seconds,device,model,error,skipped}；
    非 SILK 或解碼失敗時回 {text:None, error:...}。"""
    with tempfile.TemporaryDirectory() as td:
        wav = os.path.join(td, "voice.wav")
        conv = voice_data_to_wav(voice_data, wav)
        if not conv["ok"]:
            return {"path": None, "text": None, "language": None, "duration": conv["seconds"],
                    "seconds": None, "device": None, "model": None,
                    "error": conv["error"], "skipped": False}
        line_asr = _line_asr()
        res = line_asr.transcribe([wav], model=model, device=device)
        return res[0]


def transcribe_by_server_id(media_db, server_id: int, **kw) -> dict:
    """便利函式：server_id → 取 voice_data → 轉文字。取不到資料時回 error。"""
    vd = fetch_voice(media_db, server_id)
    if vd is None:
        return {"path": None, "text": None, "language": None, "duration": None,
                "seconds": None, "device": None, "model": None,
                "error": "VoiceInfo 查無此語音（可能已清除本地資料）", "skipped": False}
    return transcribe_voice(vd, **kw)
