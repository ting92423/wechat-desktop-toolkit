"""將單筆已查出的微信訊息列正規化，不存取資料庫或媒體檔案。"""

import re
from xml.etree import ElementTree

import zstandard


_TYPES = {
    1: "text",
    3: "image",
    34: "voice",
    42: "card",       # 名片／聯絡人卡
    43: "video",
    47: "sticker",
    48: "location",   # 位置
    49: "app",
    50: "voip",       # 語音／視訊通話
    10000: "system",
}
_SENDER_PREFIX = re.compile(r"^([A-Za-z0-9_@-]+):\n")


def _message_type(raw_type):
    if type(raw_type) is not int or raw_type < 0:
        return "unknown"
    if raw_type in _TYPES:
        return _TYPES[raw_type]

    # 高位編碼尚待樣本確認。超過 32 位元時看低 32 位元，
    # 其餘按十進位末三碼判讀，兩者都只接受已知主類型。
    base = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type % 1000
    return _TYPES.get(base, "unknown")


def _content_text(content):
    if isinstance(content, str):
        return content or None
    if not isinstance(content, (bytes, bytearray, memoryview)):
        return None
    try:
        data = bytes(content)
        if data.startswith(zstandard.FRAME_HEADER):
            # 支援未記錄原始長度的資料框，截斷時不可採用部分解壓結果。
            decoder = zstandard.ZstdDecompressor().decompressobj()
            data = decoder.decompress(data)
            if not decoder.eof or decoder.unused_data:
                return None
        return data.decode("utf-8") or None
    except (zstandard.ZstdError, ValueError, OverflowError):
        return None


def _decode_app(content, record):
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, ValueError, LookupError):
        return
    app = root if root.tag == "appmsg" else root.find(".//appmsg")
    if app is None:
        return

    media = record["media"]
    for key in ("title", "des", "url"):
        value = (app.findtext(key) or "").strip()
        if value:
            media[key] = value
    record["text"] = media.get("title") or media.get("des")
    try:
        record["app_subtype"] = int(app.findtext("type") or "")
    except ValueError:
        # 缺少或無法解析子類型時仍保留可讀的摘要。
        pass


def decode_message(row: dict) -> dict:
    """將一筆 Msg_ 列轉為新記錄。缺漏或損壞的內容不影響原始識別欄位。"""
    if not isinstance(row, dict):
        row = {}
    raw_type = row.get("local_type")
    kind = _message_type(raw_type)
    record = {
        "local_id": row.get("local_id"),
        "type": kind,
        "raw_type": raw_type,
        "sender_id": row.get("real_sender_id"),
        "sender_hint": None,
        "time": row.get("create_time"),
        "text": None,
        "app_subtype": None,
        "media": {},
        "is_system": kind == "system",
    }
    # TODO：待實際樣本確認圖片、語音、影片、貼圖的參照欄位，
    # 以及檔案、轉發、引用與小程式等 app 子類型的專屬結構。
    if kind not in ("text", "app"):
        return record
    content = _content_text(row.get("message_content"))
    if content is None:
        return record
    if kind == "app":
        _decode_app(content, record)
    else:
        match = _SENDER_PREFIX.match(content)
        if match:
            record["sender_hint"] = match.group(1)
            content = content[match.end():]
        record["text"] = content
    return record
