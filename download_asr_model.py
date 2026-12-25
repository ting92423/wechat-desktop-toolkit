"""下載語音轉文字用的模型。整個專案只有這支會連網下載，由你自己執行一次；之後轉文字都離線。

用法：python -I download_asr_model.py [--model large-v3-turbo|medium|small]
"""

import argparse
from pathlib import Path
import sys

if __name__ == "__main__" and sys.flags.isolated:  # -I 不會自動加入程式所在的資料夾
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from asr_worker import DEFAULT_MODEL, MODEL_IDS


def main(argv=None):
    parser = argparse.ArgumentParser(description="下載語音轉文字用的模型（只需要做一次，會連網）。")
    parser.add_argument("--model", default=DEFAULT_MODEL, choices=sorted(MODEL_IDS))
    args = parser.parse_args(argv)
    try:
        from faster_whisper import download_model
    except ImportError:
        sys.exit("還沒安裝語音套件，請先執行：\n"
                 "python -m pip install pilk faster-whisper opencc-python-reimplemented")
    print(f"正在下載語音模型 {args.model}。檔案很大，可能要一段時間，也不一定會顯示進度，請不要關閉視窗。",
          flush=True)
    try:
        download_model(MODEL_IDS[args.model])
    except Exception as exc:
        sys.exit(f"下載失敗，請確認網路後再執行一次。（{type(exc).__name__}: {exc}）")
    print("下載完成，之後語音轉文字不需要連網。")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    main()
