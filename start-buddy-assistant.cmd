@echo off
rem 从任意位置双击都能跑：先切到本文件所在目录（项目根）
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
if not exist "data\logs" mkdir "data\logs"
rem 用 PATH 里的 python；换成自己的 venv 解释器也可以
python run.py >> "data\logs\stdout.log" 2>&1
