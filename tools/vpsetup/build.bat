@echo off
REM Build vpsetup.exe with PyInstaller.
REM Prerequisites: pip install pyinstaller

pyinstaller --onefile --noconsole --name "SymphonyVP Setup" vpsetup.py
echo.
echo Built: dist\SymphonyVP Setup.exe
pause
