@echo off
rem Start the CCM patch GUI. Needs Python 3.8+ and once: python -m pip install -r requirements.txt
cd /d "%~dp0"
start "" pythonw gui.py
