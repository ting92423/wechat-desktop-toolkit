"""
WeChat 4.x 圖片金鑰「只讀」驗證（第 0 步之二）

目標：確認「只讀微信記憶體」能不能拿到圖片（V2 .dat）的 AES-128 金鑰。

做法（嚴格限制）：
- 只讀記憶體，不注入、不改微信、不碰微信檔案。
- 取幾張 **_t 縮圖** 的「AES 區第一個 16-byte 區塊」當樣本（只讀檔頭後 16 bytes 的密文）。
- 掃記憶體找候選 16-byte 金鑰，用 AES-128-ECB 解那個區塊，看解出來的開頭是不是正常圖片格式
  （JPEG FF D8 FF、PNG、GIF、BMP、WEBP）。要「至少 2 張不同縮圖」都解成合法圖片開頭才算找到，
  避免亂數巧合（錯金鑰讓兩張不同密文都剛好解成圖片開頭的機率約 2^-48，可忽略）。
- **只印找到／沒找到。不印金鑰、不存檔、不顯示任何圖片內容、不看圖是什麼。**

V2 .dat 格式（從本機樣本實際推出來）：
  [0:6]   簽章 07 08 56 32 08 07
  [6:10]  aes_size（uint32 LE，實測固定 1024）
  [10:14] xor_size（uint32 LE）
  [14]    padding（實測 1）
  [15:15+aes_size]  AES-128-ECB 加密（圖片開頭）
  之後：一小段原文 + 一段 XOR
所以第一個 AES 區塊 = dat[15:31]，正確金鑰解出來 = 圖片真正的前 16 bytes。
"""
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import find_key_probe as fk
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SIG = bytes.fromhex("070856320807")
IMG_MAGICS = (
    bytes.fromhex("ffd8ff"),          # JPEG
    bytes.fromhex("89504e470d0a1a0a"),  # PNG
    bytes.fromhex("47494638"),         # GIF
    bytes.fromhex("424d"),             # BMP
    bytes.fromhex("52494646"),         # WEBP (RIFF)
)
HEX32_RE = re.compile(rb"[0-9a-fA-F]{32}")


def looks_image(plain16):
    return any(plain16.startswith(m) for m in IMG_MAGICS)


def aes_ecb_block(key, block16):
    d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return d.update(block16) + d.finalize()


def collect_samples(limit=8, base=None):
    """回傳 [(名稱, 第一個AES區塊的16bytes密文), ...]，只取 _t 縮圖。base 同 find_key_probe.find_dbs。"""
    base = os.fspath(base or fk.WECHAT_DOCS)
    out = []
    for root, _d, files in os.walk(base):
        for fn in files:
            if not fn.endswith("_t.dat"):
                continue
            p = os.path.join(root, fn)
            try:
                with open(p, "rb") as f:
                    head = f.read(31)
            except OSError:
                continue
            if len(head) < 31 or head[:6] != SIG:
                continue
            aes_size = struct.unpack_from("<I", head, 6)[0]
            if aes_size < 16:
                continue
            out.append((fn, head[15:31]))
            if len(out) >= limit:
                return out
    return out


def test_key(key, samples):
    """至少 2 張解成合法圖片開頭才算對。"""
    good = 0
    for _name, cblk in samples:
        try:
            if looks_image(aes_ecb_block(key, cblk)):
                good += 1
                if good >= 2:
                    return True
        except Exception:
            return False
    return good >= 2 and good == len(samples)


def scan_for_image_key(h, samples):
    seen = set()
    tested_hex = 0
    # 先用快方法：記憶體裡的 32-hex ASCII 當候選
    for base, size in fk.enum_regions(h):
        data = fk.read_mem(h, base, size)
        if not data:
            continue
        for m in HEX32_RE.finditer(data):
            hx = m.group(0).lower()
            if hx in seen:
                continue
            seen.add(hx)
            try:
                key = bytes.fromhex(hx.decode())
            except ValueError:
                continue
            tested_hex += 1
            if test_key(key, samples):
                return "hex-ASCII(32)", tested_hex, 0
    return None, tested_hex, 0


def scan_raw(h, samples, cap_seconds=90):
    """備援：原始 16-byte 窗格（跳過含 0 或低變化的），有時間上限。"""
    import time
    t0 = time.time()
    tested = 0
    seen = set()
    for base, size in fk.enum_regions(h):
        if time.time() - t0 > cap_seconds:
            break
        data = fk.read_mem(h, base, size)
        if not data or len(data) < 16:
            continue
        for i in range(0, len(data) - 16, 4):  # 4-byte 對齊，降量
            w = data[i:i + 16]
            if w.count(0) > 1:
                continue
            if len(set(w)) < 12:
                continue
            if w in seen:
                continue
            seen.add(w)
            tested += 1
            if test_key(w, samples):
                return "raw-16(對齊4)", tested
        if time.time() - t0 > cap_seconds:
            break
    return None, tested


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print("=== WeChat 圖片金鑰只讀驗證（第 0 步之二）===")
    samples = collect_samples()
    print(f"取樣 _t 縮圖：{len(samples)} 張（只讀每張的第一個 16-byte 密文區塊）")
    if len(samples) < 2:
        print("可驗證的縮圖不足 2 張，結束。")
        return 2

    pids = fk.wechat_pids()
    if not pids:
        print("微信沒在執行，請先開啟並登入，結束。")
        return 3
    print(f"Weixin.exe PID：{pids}")

    for pid in pids:
        h = fk.open_proc(pid)
        if not h:
            print(f"  PID {pid} 打不開")
            continue
        try:
            print(f"  掃 PID {pid}（hex 候選）…")
            how, nhex, _ = scan_for_image_key(h, samples)
            if how:
                print(f"\n  ★ 成功：只讀拿到圖片金鑰，{len(samples)} 張縮圖都解成合法圖片開頭（方法 {how}）")
                print("  結論：圖片金鑰只讀可得 → 可行。（不印金鑰、不存圖。）")
                fk.k32.CloseHandle(h)
                return 0
            print(f"    hex 候選試了 {nhex} 個，沒中。改試原始 16-byte 窗格（限時 90 秒）…")
            how2, nraw = scan_raw(h, samples)
            if how2:
                print(f"\n  ★ 成功：只讀拿到圖片金鑰（方法 {how2}，試了 {nraw} 個）")
                print("  結論：圖片金鑰只讀可得 → 可行。")
                fk.k32.CloseHandle(h)
                return 0
            print(f"    原始窗格試了 {nraw} 個，這個程序沒中。")
        finally:
            try:
                fk.k32.CloseHandle(h)
            except Exception:
                pass

    print()
    print("  這次沒找到圖片金鑰。最可能原因：圖片金鑰只在『微信正在顯示圖片』時才載入記憶體。")
    print("  請在微信裡點開 2～3 張圖片（任何聊天室的圖都行），不要關掉，再立刻跑一次這支程式。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
