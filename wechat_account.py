"""找出這台電腦上的微信帳號資料夾，決定要讀哪一個。只看檔案時間，不讀內容。"""

from __future__ import annotations

from pathlib import Path


# 微信使用中會一直寫這兩個檔（和旁邊的 -wal），用它們的時間判斷哪個帳號最近在用。
_ACTIVE_FILES = ("session/session.db", "message/message_0.db")


class AccountError(RuntimeError):
    """訊息會列出帳號或路徑，只給畫面看；寫進紀錄檔請用 log_text。"""

    def __init__(self, message, log_text):
        super().__init__(message)
        self.log_text = log_text


def default_data_dir() -> Path:
    return Path.home() / "Documents" / "xwechat_files"


def _last_used(account_dir) -> float:
    latest = 0.0
    for name in _ACTIVE_FILES:
        for suffix in ("", "-wal"):
            try:
                latest = max(latest, (account_dir / "db_storage" / (name + suffix)).stat().st_mtime)
            except OSError:
                pass
    return latest


def list_accounts(data_dir=None) -> list[Path]:
    """列出帳號資料夾，最近使用的排最前面。"""
    root = Path(data_dir) if data_dir else default_data_dir()
    accounts = [path.parent for path in root.glob("*/db_storage") if path.is_dir()]
    return sorted(accounts, key=lambda path: (-_last_used(path), path.name))


def pick_account(data_dir=None, name=None) -> tuple[Path, list[Path]]:
    """回傳 (要讀的帳號資料夾, 全部帳號資料夾)。沒指定 name 就選最近使用的。"""
    accounts = list_accounts(data_dir)
    if not accounts:
        raise AccountError(
            f"在 {Path(data_dir) if data_dir else default_data_dir()} 找不到微信帳號資料夾。"
            "微信資料放在別的位置時，請加 --data-dir 指到 xwechat_files 那個資料夾。",
            "找不到微信帳號資料夾；資料放在別的位置時，請加 --data-dir。")
    if name is None:
        return accounts[0], accounts
    for path in accounts:
        if path.name == name:
            return path, accounts
    raise AccountError(
        f"找不到帳號「{name}」。這台電腦上有：{'、'.join(path.name for path in accounts)}",
        "找不到 --account 指定的帳號。")


def add_arguments(parser):
    parser.add_argument("--account", help="要讀哪個微信帳號（帳號資料夾名稱），預設最近使用的")
    parser.add_argument("--data-dir", help="微信資料放在別的位置時，指到 xwechat_files 資料夾")
