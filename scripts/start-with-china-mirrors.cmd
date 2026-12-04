@echo off
setlocal
rem First launch from mainland China: download Python from npmmirror and the model from hf-mirror.com.
rem Only the first launch downloads anything; afterwards start "Local Photo Search.exe" directly.
rem Python packages themselves come from files.pythonhosted.org and download.pytorch.org (pinned in uv.lock).
set "APP_EXE=%~dp0Local Photo Search.exe"
if not exist "%APP_EXE%" (
  echo Local Photo Search.exe was not found next to this script.
  echo Please run this script from the extracted release folder, not from the source tree.
  exit /b 1
)
set "UV_PYTHON_INSTALL_MIRROR=https://registry.npmmirror.com/-/binary/python-build-standalone"
set "HF_ENDPOINT=https://hf-mirror.com"
start "" "%APP_EXE%"
