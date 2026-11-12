@echo off
chcp 65001 >nul
cd /d "%~dp0"
title InferHub 自动调价控制台
echo ============================================
echo  InferHub 自动调价 Web 控制台
echo  浏览器打开 http://127.0.0.1:8787/
echo  关闭本窗口即停止（DRY-RUN 演练模式，不会改价）
echo ============================================
python -m inferhub_pricer.webapp --open
pause
