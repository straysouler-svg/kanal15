@echo off
rem Канал 15: рация без окна, значок возле часов (меню: громкость, тишина, журнал, выход)
rem 28.11: запуск ТОЛЬКО из собранного exe (правило Шефа; исходники — только для разработки,
rem старый запуск из исходников — в "CB Radio.before_exeswitch.cmd")
start "" "G:\Claude\gruzovichki\build\app_neutral\CB-Radio.exe" %*
