@echo off
setlocal
set "PYTHON_BASIC_REPL=1"
set "PYTHONIOENCODING=utf-8"
python "%~dp0query.py" %*
