@echo off
rem Windows launcher for build.py. All arguments are passed on.
setlocal
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && (
    py -3 "%~dp0build.py" %*
    goto done
)
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && (
    python "%~dp0build.py" %*
    goto done
)
echo Python 3.13 is required to build GoExport but was not found. 1>&2
echo Install it with: winget install Python.Python.3.13 1>&2
exit /b 1
:done
exit /b %ERRORLEVEL%
