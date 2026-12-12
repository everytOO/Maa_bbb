@echo off
setlocal EnableExtensions
rem 切换控制台为 UTF-8，确保中文与状态符号正常显示
chcp 65001 >nul
set "PYTHONUTF8=1"

echo ============================================================
echo   MAA_bbb · 一键运行体检报告
echo ============================================================

rem 自动定位运行根目录与 tw_helper.py：
rem   情况 A：本脚本放在程序根目录（与 tw_helper.py、interface.json 同级）
rem   情况 B：本脚本放在 resource\resource_tw\tools\ 目录内（仓库或工具子目录）
set "APP_DIR=%~dp0"
set "HELPER_PY="
if exist "%~dp0tw_helper.py" (
    set "HELPER_PY=%~dp0tw_helper.py"
    if exist "%~dp0interface.json" (
        set "APP_DIR=%~dp0"
    ) else if exist "%~dp0debug" (
        set "APP_DIR=%~dp0"
    ) else if exist "%~dp0..\..\..\interface.json" (
        for %%I in ("%~dp0..\..\..") do set "APP_DIR=%%~fI"
    ) else if exist "%~dp0..\..\..\debug" (
        for %%I in ("%~dp0..\..\..") do set "APP_DIR=%%~fI"
    )
)
rem 去掉路径末尾反斜杠，方便拼接子路径
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"

echo.
echo [1/3] 实时运行摘要（debug\last_run_report.txt）
echo ------------------------------------------------------------
if exist "%APP_DIR%\debug\last_run_report.txt" (
    type "%APP_DIR%\debug\last_run_report.txt"
) else (
    echo 尚未找到 debug\last_run_report.txt。
    echo 下次通过 MFW 运行一次任务后，task_monitor 会自动生成该摘要文件。
)

echo.
echo [2/3] 底层事件流完整体检（tw_helper.py --report）
echo ------------------------------------------------------------
rem 按顺序查找控制台 Python（不使用 pythonw，否则控制台看不到输出）
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
    where python >nul 2>nul && set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [!] 未检测到可用的 Python 3（py 或 python），无法运行 tw_helper.py --report。
    echo     请安装 Python 3 并勾选 "Add python.exe to PATH"。
) else if not defined HELPER_PY (
    echo [!] 未找到 tw_helper.py，无法运行底层日志体检。
) else (
    %PY_CMD% "%HELPER_PY%" --report
    if errorlevel 1 (
        echo [!] tw_helper.py --report 返回非零状态码：%ERRORLEVEL%
    )
)

echo.
echo [3/3] 最近 5 张错误现场截图（debug\on_error\*.png）
echo ------------------------------------------------------------
if exist "%APP_DIR%\debug\on_error\*.png" (
    set /a _CNT=0
    for /f "delims=" %%F in ('dir /b /o-d "%APP_DIR%\debug\on_error\*.png" 2^>nul') do (
        call :SHOW_SHOT "%%F"
    )
) else (
    echo 暂无错误截图（debug\on_error\ 为空，说明近期没有触发失败截图）。
)

echo.
echo ============================================================
rem 若从命令行传入 --no-pause 则不阻塞等待按键，方便自动化自检调用
if /i not "%~1"=="--no-pause" pause
exit /b 0

:SHOW_SHOT
if %_CNT% GEQ 5 goto :eof
set /a _CNT+=1
echo   [%_CNT%] %APP_DIR%\debug\on_error\%~1
goto :eof
