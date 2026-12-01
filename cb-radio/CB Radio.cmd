@echo off
rem Канал 15: рация без окна, значок возле часов (меню: громкость, тишина, журнал, выход)
rem 29.11 (аудит A.20): переносимый запуск без хардкода диска — exe рядом с cmd -> личный билд -> исходники
rem (однострочные if-блоки: файл в репозитории в LF, многострочные скобки cmd.exe по LF парсит не всегда)
if exist "%~dp0CB-Radio.exe" (start "" "%~dp0CB-Radio.exe" %* & exit /b 0)
if exist "%~dp0..\build\app_personal\CB-Radio.exe" (start "" "%~dp0..\build\app_personal\CB-Radio.exe" %* & exit /b 0)
py -3 "%~dp0cb_radio.py" %*
