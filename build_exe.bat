@echo off
chcp 65001 >nul

echo === Installation des dependances ===
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller

echo === Creation de l'application Windows ===
pyinstaller --noconfirm --clean --onedir --windowed ^
  --name "LabyrintheTelechargeur" ^
  --collect-all customtkinter ^
  --collect-all certifi ^
  app.py

echo.
echo === Termine ! ===
echo Executable : dist\LabyrintheTelechargeur\LabyrintheTelechargeur.exe
echo Copiez yt-dlp.exe et ffmpeg.exe dans dist\LabyrintheTelechargeur\.
pause
