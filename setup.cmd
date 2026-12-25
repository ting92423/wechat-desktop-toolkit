@echo off
chcp 65001 >nul
echo.
echo === WeChat Desktop Toolkit: first-time setup / 第一次設定 ===
echo Open WeChat for PC and log in, then press any key.
echo 先開好電腦版微信、登入，再按任意鍵繼續。
pause >nul
where python >nul 2>nul
if errorlevel 1 (
  echo Python not found. Install Python 3.11+ and tick "Add python.exe to PATH".
  echo 找不到 Python。請先裝 Python 3.11 以上，安裝時勾選「Add python.exe to PATH」。
  pause
  exit /b 1
)
cd /d "%~dp0"
python -m pip install cryptography zstandard pywin32
python wechat_key.py %*
echo.
echo If you see "資料庫金鑰：...已存進 keys.dat" it worked. / 看到金鑰已存就成功。
pause
