#!/bin/sh
# Build the SymphonyVP Setup app with PyInstaller (macOS / Linux).
# Prerequisites: pip install pyinstaller
set -e
pyinstaller --onefile --windowed --name "SymphonyVP Setup" vpsetup.py
echo
echo "Built: dist/SymphonyVP Setup"
