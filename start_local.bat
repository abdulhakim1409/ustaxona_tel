@echo off
cd /d "%~dp0"
start "Ustaxona Sayt" cmd /k ".venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000"
start "Ustaxona Bot" cmd /k ".venv\Scripts\python.exe manage.py runbot"
