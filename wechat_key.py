"""以 Windows 使用者範圍的 DPAPI 保存呼叫端提供的金鑰。"""

import ctypes
import os
import struct
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

try:
    import win32crypt
except ImportError:
    win32crypt = None


_KEY_FILE = Path(__file__).resolve().with_name("keys.dat")
_VERSION = b"WCK\x02"  # v2：每個資料庫各一把金鑰，存成 salt→金鑰 的對照（v1 為單把，已淘汰）
_UI_FORBIDDEN = 1


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _native_dpapi(payload, protect):
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    blob_ptr = ctypes.POINTER(_Blob)
    # 說明文字、額外熵、保留欄位與提示均不使用。
    operation.argtypes = [
        blob_ptr, ctypes.c_void_p, blob_ptr, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, blob_ptr,
    ]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(payload)
    source = _Blob(len(payload), ctypes.addressof(buffer))
    result = _Blob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None,
                         _UI_FORBIDDEN, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            kernel32.LocalFree(result.data)


def _dpapi(payload, *, protect):
    if os.name != "nt":
        raise OSError("金鑰儲存僅支援 Windows DPAPI。")
    if win32crypt is None:
        return _native_dpapi(payload, protect)
    if protect:
        return win32crypt.CryptProtectData(payload, None, None, None, None, _UI_FORBIDDEN)
    return win32crypt.CryptUnprotectData(payload, None, None, None, _UI_FORBIDDEN)[1]


def store_keys(keymap: dict, img_key: bytes):
    """keymap: {salt_hex: enc_key(32)}；img_key: 16 位元組（沒有就 _NO_IMG）。

    微信每個資料庫各一把金鑰，所以存成 salt→金鑰 的完整對照。
    先完成加密，再以同目錄的密文檔原子替換；金鑰全程不落明文。"""
    if not isinstance(img_key, bytes) or len(img_key) != 16:
        raise ValueError("圖片金鑰必須是 16 位元組。")
    buf = bytearray(_VERSION + img_key + struct.pack("<H", len(keymap)))
    for salt_hex, enc in keymap.items():
        salt = bytes.fromhex(salt_hex)
        if len(salt) != 16 or not isinstance(enc, bytes) or len(enc) != 32:
            raise ValueError("金鑰對格式錯誤（salt 需 16、enc 需 32 位元組）。")
        buf += salt + enc
    ciphertext = _dpapi(bytes(buf), protect=True)
    with tempfile.NamedTemporaryFile(dir=_KEY_FILE.parent, delete=False) as out:
        pending = Path(out.name)
        try:
            out.write(ciphertext)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        os.replace(pending, _KEY_FILE)
    finally:
        pending.unlink(missing_ok=True)


def load_keys() -> tuple[dict, bytes]:
    """只解封本機密文，回傳 (keymap:{salt_hex:enc_key}, img_key)。
    資料庫使用前的 HMAC 驗證由 get_db_key 負責。"""
    payload = _dpapi(_KEY_FILE.read_bytes(), protect=False)
    head = len(_VERSION)
    if len(payload) < head + 18 or not payload.startswith(_VERSION):
        raise ValueError("不支援的金鑰檔格式。")
    img_key = payload[head:head + 16]
    (count,) = struct.unpack_from("<H", payload, head + 16)
    off = head + 18
    keymap = {}
    for _ in range(count):
        if off + 48 > len(payload):
            raise ValueError("金鑰檔長度不符。")
        keymap[payload[off:off + 16].hex()] = payload[off + 16:off + 48]
        off += 48
    if off != len(payload):
        raise ValueError("金鑰檔長度不符。")
    return keymap, img_key


_NO_IMG = b"\x00" * 16  # keys.dat 裡的佔位：代表圖片金鑰還沒拿到


def _any_db_path(account_dir):
    """在這個帳號的 db_storage 內找一個已加密（salt 非全 0）的主資料庫完整路徑，用來驗證金鑰。
    優先用對話資料庫，跟查詢時讀的是同一個；不能抓 db_storage 以外的 .db，那些不屬這個金鑰體系。"""
    storage = Path(account_dir) / "db_storage"
    for path in [storage / "message" / "message_0.db", *sorted(storage.rglob("*.db"))]:
        try:
            with path.open("rb") as f:
                salt = f.read(16)
        except OSError:
            continue
        if len(salt) == 16 and salt != b"\x00" * 16:
            return str(path)
    return None


def _account_dir_of(path):
    """由資料庫路徑往上找帳號資料夾（db_storage 的上一層）；不在標準位置就回 None。"""
    for parent in Path(path).resolve().parents:
        if parent.name == "db_storage":
            return parent.parent
    return None


def _find_img_key(h, samples):
    """複製 find_image_key_probe 的掃法，但回傳金鑰 bytes（原 probe 只回傳方法名）。"""
    import find_image_key_probe as fik
    seen = set()
    for base, size in fik.fk.enum_regions(h):
        data = fik.fk.read_mem(h, base, size)
        if not data:
            continue
        for m in fik.HEX32_RE.finditer(data):
            hx = m.group(0).lower()
            if hx in seen:
                continue
            seen.add(hx)
            try:
                key = bytes.fromhex(hx.decode())
            except ValueError:
                continue
            if fik.test_key(key, samples):
                return key
    return None


def find_keys(account_dir=None):
    """只讀微信記憶體拿「所有」資料庫的金鑰，回傳 (keymap:{salt_hex:enc_key}, img_key:16|None)。

    微信 4.2 每個資料庫各一把獨立金鑰（實測 20 個 db 共 20 把），所以回傳完整對照，
    由 get_db_key 依目標 db 的 salt 取用。沿用第 0 步驗過的原型：資料庫金鑰用
    find_key_probe（方法 D），圖片金鑰用 find_image_key_probe 的縮圖樣本驗證。
    全程只讀記憶體，不注入、不改微信。微信要開著並登入。
    account_dir：只找這個帳號的資料庫；同時留著別的帳號時，沒登入的那些本來就找不到金鑰。
    """
    sys.path.insert(0, str(_KEY_FILE.parent))
    import find_key_probe as fk
    import find_image_key_probe as fik

    pids = fk.wechat_pids()
    if not pids:
        raise RuntimeError("微信（Weixin.exe）沒在執行，無法取得金鑰；請開啟並登入微信後重試。")
    dbs = fk.find_dbs(account_dir)
    if not dbs:
        raise RuntimeError("找不到微信資料庫（db_storage 下沒有 .db）。")
    want = {salt.hex() for (_n, salt, _p) in dbs}

    keymap = {}
    orig = fk.verify_enc_key

    def cap(enc, page1):
        ok = orig(enc, page1)
        if ok:
            keymap[page1[:16].hex()] = enc
        return ok

    fk.verify_enc_key = cap
    img_key = None
    try:
        samples = fik.collect_samples(base=account_dir)
        for pid in pids:
            h = fk.open_proc(pid)
            if not h:
                continue
            try:
                fk.scan(h, dbs)
                if samples and img_key is None:
                    img_key = _find_img_key(h, samples)
            finally:
                fk.k32.CloseHandle(h)
            if keymap.keys() >= want and (img_key is not None or not samples):
                break
    finally:
        fk.verify_enc_key = orig

    if not keymap:
        raise RuntimeError("只讀記憶體沒找到任何資料庫金鑰（微信可能剛開、金鑰還沒載入，"
                           "或現在登入的是別的帳號；請確認後稍候重試）。")
    return keymap, img_key


def _salt_of(path) -> str:
    with open(path, "rb") as f:
        return f.read(16).hex()


def get_db_key(path) -> bytes:
    """回傳能解開「指定」資料庫的金鑰（每 db 一把，依檔案前 16 位元組 salt 取用）。
    先查存檔並 HMAC 驗；查不到或驗不過（金鑰已變）就只讀記憶體重掃並更新 keys.dat。"""
    from wechat_db import verify_first_page
    salt_hex = _salt_of(path)
    saved = {}
    try:
        saved, _img = load_keys()
        enc = saved.get(salt_hex)
        if enc:
            verify_first_page(path, enc)
            return enc
    except Exception:
        pass
    keymap, img_key = find_keys(_account_dir_of(path))
    enc = keymap.get(salt_hex)
    if not enc:
        raise RuntimeError("記憶體裡沒有這個資料庫的金鑰（可能尚未載入，或現在登入的是別的帳號；請確認後稍候重試）。")
    verify_first_page(path, enc)  # 新找的一定要驗過才存
    # 保留已存的其他金鑰：另一個帳號沒登入時，記憶體裡找不回它的金鑰。
    store_keys({**saved, **keymap}, img_key if img_key else _NO_IMG)
    return enc


def get_img_key(account_dir=None) -> bytes:
    """優先用存好的；沒有就只讀記憶體重找（圖片金鑰可能要微信正在顯示圖片才載入記憶體）。"""
    saved = {}
    try:
        saved, img = load_keys()
        if img != _NO_IMG:
            return img
    except Exception:
        pass
    keymap, img_key = find_keys(account_dir)
    if not img_key:
        raise RuntimeError("沒拿到圖片金鑰；請在微信裡點開一張圖片讓它載入記憶體後重試。")
    store_keys({**saved, **keymap}, img_key)
    return img_key


if __name__ == "__main__":
    # 隔離模式不會自動加入腳本所在目錄。
    sys.path.insert(0, str(_KEY_FILE.parent))
    import argparse
    import wechat_account
    parser = argparse.ArgumentParser(description="取得微信資料庫金鑰並加密存進 keys.dat。")
    parser.add_argument("database", nargs="?", help="指定要驗證的資料庫檔（通常不用給）")
    wechat_account.add_arguments(parser)
    args = parser.parse_args()
    try:
        if args.database:
            target, account_dir = args.database, _account_dir_of(args.database)
        else:
            account_dir, accounts = wechat_account.pick_account(args.data_dir, args.account)
            if len(accounts) > 1:
                print(f"這台電腦有 {len(accounts)} 個微信帳號，這次設定的是「{account_dir.name}」。")
            target = _any_db_path(account_dir)
        if not target:
            sys.exit("找不到可驗證的微信資料庫。")
        get_db_key(target)  # 有就驗、沒有或失效就只讀記憶體重找並存
        print("資料庫金鑰：取得並通過第一頁 HMAC 驗證，已存進 keys.dat（DPAPI 加密）。")
        try:
            get_img_key(account_dir)
            print("圖片金鑰：取得並已存。")
        except Exception as e:
            print(f"圖片金鑰：尚未取得（{e}）")
    except Exception as e:
        sys.exit(f"失敗：{e}")
