@echo off
REM Launch the SAM cropper. Choose the image folder from File -> Open in the GUI.

REM 1) Work from the folder this script lives in (handles any drive).
cd /d "%~dp0"

REM 2) Activate the project's virtual environment.
call ".venv\Scripts\activate.bat"

REM 3) Run the app.
python app.py
