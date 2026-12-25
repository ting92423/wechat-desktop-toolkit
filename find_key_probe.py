"""
WeChat 4.x 金鑰「只讀」驗證程式（第 0 步 / 可行性驗證）

只做一件事：驗證「不注入、不改微信、只讀一次微信記憶體」能不能拿到資料庫金鑰。

嚴格限制：
- 只用 PROCESS_VM_READ | PROCESS_QUERY_INFORMATION 打開 Weixin.exe，**只讀記憶體**。
- 不注入、不 hook、不寫入微信的任何記憶體或檔案。
- 資料庫檔案只讀「複製到暫存的前 64 KB」，驗證第一頁，**不讀任何對話內容**。
- 只印：用哪個方法找到、找到幾把金鑰、每個資料庫能不能用找到的金鑰驗過。
  **絕不印出金鑰本身，也不印任何對話內容。**（第 0 步只驗證可行性，不保存金鑰。）

加密細節（SQLCipher 4，WeChat 4.x raw key）：
  salt     = db_page1[0:16]
  mac_salt = salt XOR 0x3A（每個 byte）
  mac_key  = PBKDF2-HMAC-SHA512(enc_key, mac_salt, 2, 32)
  HMAC-SHA512( db_page1[16:4032] + struct.pack("<I", 1) ) == db_page1[4032:4096]

演算法整理自公開專案 TANGandXUE/wcdb-key-tool（MIT）；本檔為自行重寫，不含其程式碼複本。
"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac as hmac_mod
import os
import re
import struct
import subprocess
import sys
import tempfile

PAGE_SZ = 4096
SALT_SZ = 16
KEY_SZ = 32
RESERVE_SZ = 80  # IV(16) + HMAC-SHA512(64)

WECHAT_DOCS = os.path.join(os.path.expanduser("~"), "Documents", "xwechat_files")

# ---- 讀資料庫第一頁（只複製前 64KB 的一小段，不讀對話）----------------------


def find_dbs(base=None):
    """回傳 [(顯示名, salt_bytes, page1_bytes), ...]，只讀每個 .db 的前 64KB。
    base：只找這個資料夾底下（例如單一帳號），不給就找預設位置的全部帳號。"""
    out = []
    base = os.fspath(base or WECHAT_DOCS)
    if not os.path.isdir(base):
        return out
    for root, _dirs, files in os.walk(base):
        if os.sep + "db_storage" not in root:
            continue
        for fn in files:
            if not fn.endswith(".db"):
                continue
            path = os.path.join(root, fn)
            try:
                # 共用唯讀 + 複製前 64KB，完全不動原檔、不鎖檔
                with open(path, "rb") as f:
                    head = f.read(64 * 1024)
            except OSError:
                continue
            if len(head) < PAGE_SZ:
                continue
            salt = head[:SALT_SZ]
            # 全 0 或看起來不像 salt 的跳過
            if salt == b"\x00" * SALT_SZ:
                continue
            name = os.path.join(os.path.basename(root), fn)
            out.append((name, salt, head[:PAGE_SZ]))
    return out


def verify_enc_key(enc_key, page1):
    if len(enc_key) != KEY_SZ:
        return False
    salt = page1[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=KEY_SZ)
    hmac_data = page1[SALT_SZ:PAGE_SZ - RESERVE_SZ + 16]  # [16:4032]
    stored = page1[PAGE_SZ - 64:PAGE_SZ]                  # [4032:4096]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hm.digest() == stored


# ---- 打開微信處理程序、列出可讀記憶體區段（只讀）---------------------------

MEM_COMMIT = 0x1000
READABLE = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}
MAX_ADDR = 0x00007FFFFFFFFFFF
PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("__align", wt.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


def wechat_pids():
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, creationflags=0x08000000,
        )
    except OSError:
        return []
    pids = []
    for line in r.stdout.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 5 and parts[0].lower() == "weixin.exe":
            try:
                mem = int(parts[4].replace(",", "").replace(" K", "").replace("K", "").strip() or 0)
            except ValueError:
                mem = 0
            pids.append((int(parts[1]), mem))
    pids.sort(key=lambda x: x[1], reverse=True)
    return [p for p, _ in pids]


def open_proc(pid):
    k32.OpenProcess.restype = wt.HANDLE
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    return k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)


def enum_regions(h):
    k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    mbi = MBI()
    addr = 0
    while addr < MAX_ADDR:
        if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize or 0
        if mbi.State == MEM_COMMIT and mbi.Protect in READABLE and 0 < size < 500 * 1024 * 1024:
            yield base, size
        nxt = base + size
        if nxt <= addr:
            break
        addr = nxt


def read_mem(h, base, size):
    k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k32.ReadProcessMemory.restype = wt.BOOL
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    if not k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size, ctypes.byref(got)):
        return b""
    return buf.raw[:got.value]


def read_at(h, addr, size):
    """在任意絕對位址讀 size bytes（跨區段也行）。"""
    if addr <= 0 or addr >= MAX_ADDR or size <= 0 or size > 1 << 20:
        return b""
    return read_mem(h, addr, size)


def u64(b, off):
    if off + 8 > len(b):
        return 0
    return struct.unpack_from("<Q", b, off)[0]


# ---- 三種找金鑰策略（任何一種驗過就算成功）---------------------------------

HEX_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
NEEDLE = b"com.Tencent.WCDB.Config.Cipher"
XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)


def xor_repeat(data, mask):
    m = (mask * (len(data) // len(mask) + 1))[:len(data)]
    return bytes(a ^ b for a, b in zip(data, m))


def recover_from_blob(blob, dbs, found, used_strategy):
    """
    blob 是被 XOR 遮罩混淆的 Config.Cipher 內容，裡面有 pragma：
        x'<64 hex 的 enc_key><32 hex 的 salt>'
    遮罩每 32 bytes 循環。salt 的 hex 我們已知（來自 db 檔頭），
    所以：在 blob 每個位置假設那 32 bytes 就是 salt_hex，反推出整把 32-byte 遮罩，
    再用遮罩解出前面 64 hex 的 enc_key，拿第一頁 HMAC 驗。驗過才算（不會認錯）。
    不依賴公開工具寫死的遮罩，遮罩換了也能解。
    """
    if not blob or len(blob) < 96:
        return
    n = len(blob)
    for name, salt, page1 in dbs:
        if salt.hex() in found:
            continue
        for case in (salt.hex().lower(), salt.hex().upper()):
            salt_ascii = case.encode("ascii")  # 32 bytes
            for p in range(64, n - 32 + 1):
                mask = bytearray(32)
                for i in range(32):
                    mask[(p + i) % 32] = blob[p + i] ^ salt_ascii[i]
                enc = bytearray(64)
                ok = True
                for i in range(64):
                    c = blob[p - 64 + i] ^ mask[(p - 64 + i) % 32]
                    if c not in b"0123456789abcdefABCDEF":
                        ok = False
                        break
                    enc[i] = c
                if not ok:
                    continue
                try:
                    enc_key = bytes.fromhex(enc.decode("ascii"))
                except ValueError:
                    continue
                if verify_enc_key(enc_key, page1):
                    found[salt.hex()] = name
                    used_strategy.setdefault(salt.hex(), "D-指標走訪")
                    return


def walk_config_cipher(h, dbs, found, used_strategy):
    """
    正規 4.1+ 方法：記憶體裡有字串 "com.Tencent.WCDB.Config.Cipher"，
    別處有「指向它的位址 + 長度」的一對 8+8 bytes；由那裡照指標一層層走到設定物件，
    再走到那段被混淆的 blob。offset 參考公開工具（為 4.1.x），這版可能不同，
    所以走訪時放寬檢查、把 node / 設定物件裡每個像指標的值都當候選試，最後一律用 HMAC 把關。
    """
    needle_len = len(NEEDLE)
    # 先全記憶體找出字串本身的位址
    needle_addrs = []
    regions = list(enum_regions(h))
    for base, size in regions:
        data = read_mem(h, base, size)
        if not data:
            continue
        i = data.find(NEEDLE)
        while i >= 0:
            needle_addrs.append(base + i)
            i = data.find(NEEDLE, i + 1)
    if not needle_addrs:
        return 0
    patterns = [struct.pack("<Q", a) + struct.pack("<Q", needle_len) for a in needle_addrs]
    pair_hits = 0
    tried = set()          # 已試過的 (dptr, dlen)，去重
    attempts = [0]
    CAP = 20000            # 最多試這麼多個 blob，避免空轉

    def try_blob(dptr, dlen):
        if (dptr, dlen) in tried:
            return
        tried.add((dptr, dlen))
        attempts[0] += 1
        blob = read_at(h, dptr, int(dlen))
        if blob:
            recover_from_blob(blob, dbs, found, used_strategy)

    for base, size in regions:
        data = read_mem(h, base, size)
        if not data:
            continue
        for pat in patterns:
            pos = data.find(pat)
            while pos >= 0:
                pair_hits += 1
                qaddr = base + pos
                node = read_at(h, qaddr - 0x10, 0x80)
                for o in range(0, max(0, len(node) - 8), 8):
                    cptr = u64(node, o)
                    if not (0x10000 <= cptr < MAX_ADDR):
                        continue
                    cfg = read_at(h, cptr, 0x120)
                    if not cfg:
                        continue
                    for oo in range(0, len(cfg) - 16, 8):
                        dptr = u64(cfg, oo)
                        dlen = u64(cfg, oo + 8)
                        if 0x10000 <= dptr < MAX_ADDR and 64 < dlen <= 512:
                            try_blob(dptr, dlen)
                            if len(found) == len(dbs) or attempts[0] >= CAP:
                                return pair_hits
                pos = data.find(pat, pos + 1)
    return pair_hits


def test_candidates(hexstr, dbs, found, used_strategy, strat):
    """hexstr 前 64 字當 enc_key，對所有 db 驗；驗過就記錄（只記 salt，不存金鑰）。"""
    enc_hex = hexstr[:64].lower()
    try:
        enc_key = bytes.fromhex(enc_hex)
    except ValueError:
        return
    if len(enc_key) != KEY_SZ:
        return
    for name, salt, page1 in dbs:
        if salt.hex() in found:
            continue
        if verify_enc_key(enc_key, page1):
            found[salt.hex()] = name
            used_strategy.setdefault(salt.hex(), strat)


def test_raw_key(enc_key, dbs, found, used_strategy, strat):
    if len(enc_key) != KEY_SZ:
        return
    for name, salt, page1 in dbs:
        if salt.hex() in found:
            continue
        if verify_enc_key(enc_key, page1):
            found[salt.hex()] = name
            used_strategy.setdefault(salt.hex(), strat)


def scan(h, dbs):
    found = {}          # salt_hex -> db 名稱
    used_strategy = {}  # salt_hex -> 哪個策略
    salts = {salt: True for _n, salt, _p in dbs}
    region_count = 0
    bytes_read = 0
    needle_hits = 0

    for base, size in enum_regions(h):
        if len(found) == len(dbs):
            break
        data = read_mem(h, base, size)
        if not data:
            continue
        region_count += 1
        bytes_read += len(data)

        # 策略 1：明文 pragma  x'<64hex><32hex>'
        for m in HEX_RE.finditer(data):
            test_candidates(m.group(1).decode(), dbs, found, used_strategy, "A-明文pragma")

        # 策略 2：binary raw key 貼在 salt 附近
        for salt in salts:
            start = 0
            while True:
                i = data.find(salt, start)
                if i < 0:
                    break
                for off in (-KEY_SZ, SALT_SZ, -KEY_SZ - SALT_SZ, KEY_SZ):
                    j = i + off
                    if 0 <= j and j + KEY_SZ <= len(data):
                        test_raw_key(data[j:j + KEY_SZ], dbs, found, used_strategy, "B-salt鄰近")
                start = i + 1

        if NEEDLE in data:
            needle_hits += data.count(NEEDLE)

    # 策略 D：正規指標走訪（4.1+ 的 Config.Cipher）
    if len(found) < len(dbs) and needle_hits:
        walk_config_cipher(h, dbs, found, used_strategy)

    return found, used_strategy, region_count, bytes_read, needle_hits


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print("=== WeChat 4.x 金鑰只讀驗證（第 0 步）===")
    dbs = find_dbs()
    print(f"找到資料庫檔案：{len(dbs)} 個（只讀前 64KB 驗第一頁，不讀對話）")
    if not dbs:
        print("找不到 db_storage 下的 .db，結束。")
        return 2

    pids = wechat_pids()
    if not pids:
        print("微信（Weixin.exe）沒在執行。請先開啟並登入電腦版微信，再跑一次。")
        return 3
    print(f"Weixin.exe PID：{pids}")

    for pid in pids:
        h = open_proc(pid)
        if not h:
            err = ctypes.get_last_error()
            print(f"  PID {pid} 打不開（錯誤碼 {err}；5 可能要用系統管理員身分執行）")
            continue
        try:
            print(f"  掃描 PID {pid} 的記憶體中…")
            found, strat, rc, br, nh = scan(h, dbs)
        finally:
            k32.CloseHandle(h)
        print(f"  讀了 {rc} 個記憶體區段、約 {br/1024/1024:.0f} MB；Config.Cipher 字串出現 {nh} 次")
        if found:
            print()
            print(f"  ★ 成功：找到 {len(found)} / {len(dbs)} 個資料庫的金鑰（都通過第一頁 HMAC 驗證）")
            by_strat = {}
            for sh, s in strat.items():
                by_strat[s] = by_strat.get(s, 0) + 1
            for s, c in sorted(by_strat.items()):
                print(f"     方法 {s}：{c} 個")
            print("  哪些資料庫驗過（只列名稱，不含內容）：")
            opened = {sh: name for sh, name in found.items()}
            for name in sorted(opened.values()):
                print(f"     ✓ {name}")
            missing = [n for n, salt, _p in dbs if salt.hex() not in found]
            for n in sorted(missing):
                print(f"     ✗ {n}（沒找到，可能該功能的庫還沒被微信打開）")
            print()
            print("  結論：只讀就能拿到金鑰 → 可行。（本步不保存金鑰，實作時再存。）")
            return 0
        print(f"  PID {pid}：這次沒找到金鑰。")

    print()
    print("  結論：三種只讀方法都沒驗到金鑰。")
    print("  可能：4.2.1.11 金鑰藏法和公開工具的 offset 不同，需要更深入的逆向，")
    print("        或這台這版只讀拿不到（要注入才行，但那違反規矩）。請回報這個結果。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
