@echo off
rem UPS 安全关机：由 UPS Control 服务器通过 SSH 执行。
rem 1) 保底：先预约 90 秒后强制关机。后面任何一步卡住（例如某个程序不退出），到时间也会关机；SSH 断开不影响。
shutdown /s /f /t 90 /c "UPS 断电，90 秒后强制关机"

rem 2) 在这里加入收尾步骤（按实际修改），例如让程序先正常退出：
rem taskkill /IM matrix-bot.exe >nul 2>&1
rem 等待 30 秒：通过 SSH 运行时不能用 timeout 命令，用 ping 代替
rem ping -n 31 127.0.0.1 >nul
rem taskkill /F /IM matrix-bot.exe >nul 2>&1

rem 3) 必须以 exit /b 0 结尾
exit /b 0
