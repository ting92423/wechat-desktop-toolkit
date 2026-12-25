# WeChat Desktop Toolkit

English ｜ [繁體中文](README.md)

Read the data that **WeChat for PC stores on your own Windows computer**: search chats, read conversations, browse contacts and groups, transcribe voice messages, and export conversations incrementally to Markdown every day.

Uses only Python and built-in Windows APIs. No login to any service; your data never leaves your computer.

> [!WARNING]
> **Unofficial. Not affiliated with WeChat or Tencent.**
> - Extracting the key from WeChat's process memory and decrypting the local database **may violate WeChat's Terms of Use**; in the worst case your account could be suspended. Use at your own risk.
> - **Use it only on your own account and your own computer.** Reading other people's conversations may be illegal.
> - It may break when WeChat updates (verified on version 4.2.1).

## Features

| Feature | Notes |
|---|---|
| Search chats, dump messages | List a conversation by username, search a keyword across conversations |
| Contacts and groups | Contact remark names, group members and owner |
| Voice transcription | WeChat voice is SILK; decoded and transcribed with faster-whisper |
| Daily incremental export | Export conversations to Markdown, only messages since last run |

**Not available**: images cannot be decrypted offline in general (a WeChat design limitation, documented); videos and files are only found if you opened/downloaded them in WeChat for PC.

**Current limitations**:

- **The latest messages may be missing.** While WeChat is running, new messages sit in a temporary file for a while before reaching the file this toolkit reads. You will see a notice with the time the data was last updated; to confirm what someone said last, check WeChat itself. The daily export picks these messages up later.
- **Only the first message file is read.** Over time WeChat may split messages into several files (`message_0.db`, `message_1.db`, …). If the toolkit finds more, it warns you that results are incomplete, and the daily export also records it in its error log (see "Daily incremental export").

## How it works (short version)

1. WeChat for PC keeps chat history in a local **SQLCipher-encrypted database** (one table per conversation).
2. `setup.cmd` reads WeChat's process memory once to extract the database key, encrypts it with Windows DPAPI and stores it in `keys.dat` in this folder (only your Windows account can decrypt it).
3. After that, the database is opened **read-only, decrypting pages with AES ourselves**; no WeChat file is ever modified.
4. Message content is decompressed with zstandard; voice is SILK, decoded to PCM with pilk, then transcribed.

## Requirements

| Item | Notes |
|---|---|
| Windows 10 / 11 | WeChat for PC installed and logged in |
| Python 3.11+ | From python.org; tick "Add python.exe to PATH" |
| Required packages | `cryptography`, `zstandard`, `pywin32` (installed by `setup.cmd`) |
| (Optional) speech-to-text | Needs extra packages and a model download, see "Speech-to-text" below; much faster with an NVIDIA GPU |

## First-time setup (once)

1. Download this repository (Code → Download ZIP) and unzip it.
2. Open WeChat for PC and log in.
3. Double-click **`setup.cmd`**. The key line about `keys.dat` means it worked.
   - Run it again after switching WeChat accounts, or if it stops working after a big WeChat update (the key is re-found automatically).
   - If WeChat data is not under Documents, run `.\setup.cmd --data-dir "<full path of xwechat_files>"` in a terminal.

## Usage

Right-click an empty area in the folder, choose "Open in Terminal", then run:

### Read chats

```
python -I wechat_reader.py chats                          # list all conversations
python -I wechat_reader.py rows <chat username>           # read a conversation
python -I wechat_reader.py find "<keyword>"               # search across conversations
python -I wechat_reader.py voice <chat username> <local_id>   # transcribe one voice message
```

`chats` prints each conversation's **username** (like `wxid_xxx` or `xxx@chatroom`), used by the other commands. Add `--json` for JSON output.

### Speech-to-text (optional, prepare once)

```
python -m pip install pilk faster-whisper opencc-python-reimplemented
python -I download_asr_model.py
```

The second line goes online to download the speech model. It is a large file and only needed once. After that, transcription runs offline on your computer.
To find the `local_id` for `voice`, use `rows <chat username> --json`.

### More than one WeChat account, or data stored elsewhere

| Option | Purpose |
|---|---|
| `--account <account folder name>` | Which account to read. Defaults to the most recently used one and lists the others |
| `--data-dir "<path>"` | Path of the `xwechat_files` folder when it is not under `Documents` |

Both work for reading and exporting. Before reading an account for the first time, log in to it and run `setup.cmd` once.
When exporting, the output folder belongs to the first account exported; other accounts go into a subfolder named after the account, with separate progress.

### Daily incremental export

```
python -I wechat_sweep.py --out <output folder>
```

Exports each conversation to a Markdown file, appending only messages since the last export.

Add `--voice` to also transcribe voice messages among the new ones (slower; do the "Speech-to-text" preparation above first). A voice message that fails is written as `[語音]` and retried automatically the next time you export with `--voice`; the recovered text is added at the end of the file, marked `補轉語音`. Voice messages exported before you started using `--voice` are not revisited; use the `voice` command for those.

To run it daily, first run it once by hand to confirm it works. Then create a basic task in Windows Task Scheduler with the action "Start a program", using full paths:

| Field | Value |
|---|---|
| Program/script | Full path of `pythonw.exe` (run `where.exe pythonw` to find it) |
| Add arguments | `-I "<full path of this folder>\wechat_sweep.py" --out "<full path of the output folder>"` |

**If you have more than one WeChat account, create one task per account** and add `--account <account folder name>` at the end of its arguments (run the `chats` command to see the account names on this computer). Run each task once by hand first, and schedule them at different times. Without `--account`, only the most recently used account at that moment is exported, and the error log notes how many accounts were left out.

Scheduled runs have no window. If a run does not fully succeed, the reason is written to a text file starting with `sweep-error` in this folder; the next successful run of the same task removes it. Each set of arguments has its own file (with a code in its name), so tasks do not overwrite each other. To see which task a file belongs to, run the same command in a terminal; it prints the file name if it does not succeed. After changing a task's arguments, delete its old file yourself.

## Troubleshooting

| Situation | What to do |
|---|---|
| WeChat database not found | WeChat is not installed or never logged in; check `Documents\xwechat_files` exists, or pass `--data-dir` if it is elsewhere |
| Key not found | WeChat must be open and logged in; run `setup.cmd` again |
| Voice transcription fails | Follow "Speech-to-text" to install the packages, and run `python -I download_asr_model.py` once |
| Daily export adds nothing new | Check this folder for a text file starting with `sweep-error`; it contains the reason |
| Images unavailable | WeChat images cannot be decrypted offline in general; known limitation |

## Tested on

- Windows 11, WeChat for PC 4.2.1.
- The database layout can change across WeChat updates (especially major ones) and would then need updating.

## What's in the folder

| File | Purpose |
|---|---|
| `setup.cmd` | Install packages, extract the key (once) |
| `wechat_reader.py` | Search chats, dump messages, transcribe voice (main entry) |
| `wechat_sweep.py` | Daily incremental export |
| `wechat_account.py` | Find account folders and choose one |
| `wechat_key.py`, `find_key_probe.py`, `find_image_key_probe.py` | Extract the key from memory, DPAPI storage |
| `wechat_db.py` | SQLCipher database decryption |
| `wechat_message.py`, `wechat_contact.py` | Decode messages, contacts and groups |
| `wechat_media.py` | Locate videos / files |
| `wechat_asr.py` | WeChat voice (SILK) transcription |
| `line_asr.py`, `asr_worker.py` | Generic speech-to-text (faster-whisper wrapper, shared with the LINE toolkit) |
| `download_asr_model.py` | Download the speech model (the only script that goes online) |
| `tests/` | Tests, fake data only: `python -m unittest discover -s tests -t .` |

## Privacy

- No network access, except for two steps you run yourself: installing packages (`setup.cmd`, `pip install`) and downloading the speech model with `download_asr_model.py`.
- The key is stored locally in `keys.dat`, encrypted with Windows DPAPI, and is git-ignored.
- Code comments are the author's development notes in Traditional Chinese, kept because they explain why each design choice was made.

## License

[MIT](LICENSE)
