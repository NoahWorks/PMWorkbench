@echo off
rem PMWorkbench updater launcher.
rem Usage: Update.bat [-Source ^<zip path^>]   (no argument: pick a zip in this folder)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Update.ps1" %*
if errorlevel 1 pause
