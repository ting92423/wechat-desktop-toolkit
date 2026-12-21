"""定位微信本地媒體檔（M4）。

對應靠 `hardlink.db`：它的 `image/video/file_hardlink_info_v4` 表存
`md5 → file_name`，file_name 形如 `<md5>.mp4` / `<md5>.dat`。訊息 XML 的 md5
對到這裡，再到 `msg/video|file|attach` 下找實際檔案。

- 影片（type=43）：`msg/video/<年月>/<file_name>`（.mp4 原片、.jpg 縮圖），**明文可用**。
- 檔案（type=49 檔案類）：`msg/file/<年月>/<原始檔名>`，**明文可用**。
- 圖片（type=3）：`msg/attach/<聊天室md5>/<年月>/Img/<file_name>`（.dat），**加密**，
  金鑰按需載入記憶體、無法通用離線解（見 實作規劃.md），只定位不解密。

限制：只能定位「本機已下載」的媒體；雲端未下載的查無（屬正常）。
"""

from __future__ import annotations

import glob
import os
from xml.etree import ElementTree

import wechat_message as wm

_HARDLINK_TABLES = {
    "image": "image_hardlink_info_v4",
    "video": "video_hardlink_info_v4",
    "file": "file_hardlink_info_v4",
}


class WeChatMedia:
    def __init__(self, account_root, hardlink_db=None):
        """account_root：帳號資料夾。hardlink_db：開好的 hardlink.db（WeChatDB 或有 .query 者）。"""
        self.root = account_root
        self.video_dir = os.path.join(account_root, "msg", "video")
        self.file_dir = os.path.join(account_root, "msg", "file")
        self.attach_dir = os.path.join(account_root, "msg", "attach")
        self.maps = {"image": {}, "video": {}, "file": {}}
        if hardlink_db is not None:
            for kind, table in _HARDLINK_TABLES.items():
                try:
                    for md5, fname in hardlink_db.query(f"SELECT md5, file_name FROM {table}"):
                        if md5 and fname:
                            self.maps[kind][md5.lower()] = fname
                except Exception:
                    pass

    @staticmethod
    def _xml(content):
        text = wm._content_text(content)
        if not text:
            return None
        try:
            return ElementTree.fromstring(text)
        except Exception:
            return None

    def _find(self, root_dir, file_name, extra_glob=None):
        """在 root_dir 下任意年月/子層找 file_name，回第一個命中路徑或 None。"""
        for pat in (os.path.join(root_dir, "*", file_name),
                    os.path.join(root_dir, "*", "*", file_name),
                    os.path.join(root_dir, "**", file_name)):
            hit = glob.glob(pat, recursive=True)
            if hit:
                return hit[0]
        return None

    def locate_video(self, message_content) -> dict:
        """回 {video, thumb}（本機有才列）。"""
        el = self._xml(message_content)
        if el is None:
            return {}
        vm = el.find(".//videomsg")
        if vm is None:
            return {}
        out = {}
        for k in ("md5", "newmd5", "rawmd5", "originsourcemd5"):
            v = vm.get(k)
            if not v:
                continue
            fname = self.maps["video"].get(v.lower())
            if not fname:
                continue
            stem = fname.rsplit(".", 1)[0]
            if "video" not in out:
                p = self._find(self.video_dir, stem + ".mp4")
                if p:
                    out["video"] = p
            if "thumb" not in out:
                p = self._find(self.video_dir, stem + "_thumb.jpg") or self._find(self.video_dir, stem + ".jpg")
                if p:
                    out["thumb"] = p
            if out:
                break
        return out

    def locate_file(self, message_content) -> dict:
        """回 {file} 或 {note}。檔案用 appmsg <title>（原始檔名）比對明文檔。"""
        el = self._xml(message_content)
        if el is None:
            return {}
        app = el.find(".//appmsg")
        if app is None:
            return {}
        title = (app.findtext("title") or "").strip()
        if not title:
            return {}
        p = self._find(self.file_dir, glob.escape(title))
        if p:
            return {"file": p}
        return {"note": f"檔案「{title}」不在本機（未下載或已清除）"}

    def locate_image(self, message_content) -> dict:
        """回 {dat, note}。圖片加密、金鑰按需，不解密；只定位本地 .dat。"""
        note = "圖片 .dat 已加密，金鑰需在微信點開該圖才載入記憶體，無法通用離線解"
        el = self._xml(message_content)
        if el is None:
            return {"note": note}
        img = el.find(".//img")
        md5 = img.get("md5") if img is not None else None
        if md5:
            fname = self.maps["image"].get(md5.lower())
            if fname:
                p = self._find(self.attach_dir, fname)
                if p:
                    return {"dat": p, "note": note}
        return {"note": "找不到本地 .dat（未下載或已清）；" + note}


def account_root_from_db(db_path) -> str:
    p = db_path
    while p and os.path.basename(p) != "db_storage":
        p = os.path.dirname(p)
    return os.path.dirname(p) if p else ""


def open_hardlink(account_root):
    """開 hardlink.db（唯讀）供對照用；回 WeChatDB（呼叫端用 with 關閉）。"""
    from wechat_db import WeChatDB
    from wechat_key import get_db_key
    hl = os.path.join(account_root, "db_storage", "hardlink", "hardlink.db")
    if not os.path.isfile(hl):
        hits = glob.glob(os.path.join(account_root, "db_storage", "*", "hardlink.db"))
        hl = hits[0] if hits else None
    if not hl:
        raise FileNotFoundError("找不到 hardlink.db")
    return WeChatDB(hl, get_db_key(hl))
