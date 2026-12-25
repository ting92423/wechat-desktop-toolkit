# WeChat Desktop Toolkit

[English](README.en.md) ｜ 繁體中文

在自己的 Windows 電腦上，直接讀**電腦版微信存在本機的資料**：查對話原文、搜訊息、看聯絡人和群組、語音轉逐字稿，也可以每天把對話增量匯出成 Markdown。

全部只用 Python 和 Windows 內建功能，不需要登入任何服務，資料不離開你的電腦。

> [!WARNING]
> **非官方工具，與微信／騰訊無關。**
> - 這種讀法（從微信程式記憶體取出金鑰、解開本機加密資料庫）**可能違反微信的使用條款**，最壞的情況是帳號被停用。請自行評估，風險自負。
> - **只能用在你自己的帳號、你自己的電腦上。** 讀別人的對話可能觸法。
> - 微信改版後可能失效（本工具在 4.2.1 版驗證）。

## 功能

| 功能 | 說明 |
|---|---|
| 查對話、搜訊息 | 用會話名稱列出對話、跨會話搜尋關鍵字 |
| 聯絡人、群組 | 看聯絡人備註名、群組成員與群主 |
| 語音轉逐字稿 | 微信語音是 SILK 格式，解碼後用 faster-whisper 轉台灣繁體逐字稿 |
| 每天增量匯出 | 把對話匯出成 Markdown，只匯出上次之後的新訊息 |

**拿不到的東西**：圖片無法通用離線解密（微信的設計限制，記錄在案）；影片和檔案只有在你電腦版點開、下載過的才找得到。

**目前的限制**：

- **最近的訊息可能查不到**。微信開著時，剛收到的訊息會先放在暫存檔，過一陣子才寫進這個工具讀的資料檔。這時會提醒你「對話資料更新到幾點」；要確認對方最後說了什麼，請直接看微信。每日匯出會在之後補上。
- **只讀得到第一個訊息檔**。微信用久了，可能把訊息分存成好幾個檔（`message_0.db`、`message_1.db`…）。發現有其他檔時會提醒你結果不完整，每日匯出也會寫進紀錄檔（見「每天增量匯出」）。

## 運作原理（簡述）

1. 電腦版微信把聊天紀錄存在本機的 **SQLCipher 加密資料庫**（一個對話一張表）。
2. `setup.cmd` 讀一次微信程式的記憶體，取出資料庫金鑰，用 Windows DPAPI 加密後存在本專案資料夾的 `keys.dat`（只有你的 Windows 帳號解得開）。
3. 之後讀資料庫都是**唯讀、自己 AES 解頁**，不會修改微信的任何檔案。
4. 訊息內容用 zstandard 解壓；語音是 SILK，用 pilk 解成 PCM 再轉文字。

## 需要什麼

| 項目 | 說明 |
|---|---|
| Windows 10／11 | 裝好電腦版微信並登入 |
| Python 3.11 以上 | 到 python.org 下載；安裝時勾「Add python.exe to PATH」 |
| 必要套件 | `cryptography`、`zstandard`、`pywin32`（`setup.cmd` 會自動裝） |
| （選用）語音轉文字 | 要另外裝套件、下載模型，步驟見下方「語音轉文字」；有 NVIDIA 顯示卡會快很多 |

## 第一次設定（只要做一次）

1. 下載這個專案（Code → Download ZIP），解壓縮。
2. 打開電腦版微信並登入。
3. 雙擊 **`setup.cmd`**，看到「資料庫金鑰：…已存進 keys.dat」就成功。
   - 換了微信帳號、或微信大改版後打不開時，再雙擊一次（金鑰變了會自動重找）。
   - 微信資料不在「文件」裡時，在終端機打 `.\setup.cmd --data-dir "<xwechat_files 的完整路徑>"`。

## 怎麼用

在資料夾空白處按右鍵，選「在終端機中開啟」，再打下面的指令。

### 查對話

```
python -I wechat_reader.py chats                       # 列出所有會話
python -I wechat_reader.py rows <會話username>          # 讀某個會話
python -I wechat_reader.py find "<關鍵字>"             # 跨會話搜尋
python -I wechat_reader.py voice <會話username> <local_id>   # 單則語音轉文字
```

`chats` 會印出每個會話的 **username**（像 `wxid_xxx` 或 `xxx@chatroom`），後面的指令會用到。加 `--json` 可輸出 JSON。

### 語音轉文字（選用，先做一次準備）

```
python -m pip install pilk faster-whisper opencc-python-reimplemented
python -I download_asr_model.py
```

第二行會連網下載辨識模型，檔案很大，只要做一次。之後轉文字都在你的電腦上離線進行。
`voice` 要用的 `local_id`，用 `rows <會話username> --json` 查得到。

### 有兩個以上的微信帳號，或資料放在別的位置

| 選項 | 用途 |
|---|---|
| `--account <帳號資料夾名稱>` | 指定要讀哪個帳號。不加就讀最近使用的，並列出其他帳號的名稱 |
| `--data-dir "<路徑>"` | 微信資料不在 `文件\xwechat_files` 時，指到 `xwechat_files` 資料夾 |

查對話和匯出都可以加。每個帳號第一次讀之前，要先登入那個帳號跑一次 `setup.cmd`。
匯出時，輸出資料夾歸第一個匯出的帳號，其他帳號會放進以帳號命名的子資料夾，進度分開記。

### 每天增量匯出

```
python -I wechat_sweep.py --out <輸出資料夾>
```

把每個會話匯出成一個 Markdown 檔，只加上次匯出之後的新訊息。

想把新訊息裡的語音也轉成文字，加上 `--voice`（較慢，要先做完上面「語音轉文字」的準備）。沒轉成功的語音會先寫成「[語音]」，下次加 `--voice` 匯出時自動再試，補好的文字會加在檔案最後，標明「補轉語音」。加 `--voice` 之前已經匯出的語音不會回頭補，要用 `voice` 指令逐則轉。

想每天自動跑，先手動執行一次確認成功，再到 Windows「工作排程器」建立基本工作，動作選「啟動程式」，路徑都要寫完整：

| 欄位 | 填什麼 |
|---|---|
| 程式或指令碼 | `pythonw.exe` 的完整路徑（在終端機打 `where.exe pythonw` 查） |
| 新增引數 | `-I "<這個資料夾的完整路徑>\wechat_sweep.py" --out "<輸出資料夾的完整路徑>"` |

排程在背景跑，沒有畫面。沒有完整成功時，原因會寫在這個資料夾裡 `sweep-error` 開頭的文字檔；同一個工作下次成功就會自動刪掉。每一組引數各有一個檔（檔名後面有代碼），不會互相蓋掉；想知道是哪個工作，在終端機執行一次同樣的指令，沒成功時會印出檔名。改過引數後，舊的那份要自己刪。

## 常見問題

| 狀況 | 怎麼辦 |
|---|---|
| 找不到微信資料庫 | 微信沒裝或沒登入過；確認 `文件\xwechat_files` 存在，放在別的位置就加 `--data-dir` |
| 金鑰取不到 | 微信要開著、登入狀態；再跑一次 `setup.cmd` |
| 語音轉文字失敗 | 照「語音轉文字」裝好套件，並執行一次 `python -I download_asr_model.py` |
| 每天匯出沒有新內容 | 看這個資料夾裡有沒有 `sweep-error` 開頭的文字檔，原因寫在裡面 |
| 圖片拿不到 | 微信圖片無法通用離線解，這是已知限制 |

## 測試過的環境

- Windows 11、電腦版微信 4.2.1。
- 微信改版（尤其大版本）後資料庫結構可能變，屆時需要更新。

## 資料夾裡有什麼

| 檔案 | 做什麼 |
|---|---|
| `setup.cmd` | 裝套件、取金鑰（只做一次） |
| `wechat_reader.py` | 查對話、搜訊息、語音轉文字（主要入口） |
| `wechat_sweep.py` | 每天增量匯出 |
| `wechat_account.py` | 找出帳號資料夾、決定讀哪一個 |
| `wechat_key.py`、`find_key_probe.py`、`find_image_key_probe.py` | 從記憶體取金鑰、DPAPI 保存 |
| `wechat_db.py` | 解 SQLCipher 資料庫 |
| `wechat_message.py`、`wechat_contact.py` | 解訊息、聯絡人與群組 |
| `wechat_media.py` | 影片／檔案定位 |
| `wechat_asr.py` | 微信語音（SILK）轉文字 |
| `line_asr.py`、`asr_worker.py` | 通用語音轉文字（faster-whisper 包裝，與 LINE 版共用） |
| `download_asr_model.py` | 下載語音模型（只有這支會連網） |
| `tests/` | 測試，只用假資料：`python -m unittest discover -s tests -t .` |

## 隱私

- 不連網。只有兩個由你自己執行的步驟會連網：安裝套件（`setup.cmd`、`pip install`），以及用 `download_asr_model.py` 下載語音模型。
- 金鑰用 Windows DPAPI 加密存在本機的 `keys.dat`，已列入 `.gitignore`，不會被 commit。
- 程式碼裡的註解是作者自用時留下的開發紀錄（繁體中文），保留著方便理解每個設計的原因。

## 授權

[MIT](LICENSE)
