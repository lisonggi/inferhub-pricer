@echo off
chcp 65001 >nul
cd /d "%~dp0"
title InferHub 自动调价控制台 (DEMO)
echo ============================================
echo  DEMO 模式：市场数据是假的，改价只写内存
echo  用来先熟悉界面 / 调参数，不会碰你的账号
echo  浏览器打开 http://127.0.0.1:8787/
echo ============================================
python -m inferhub_pricer.webapp --demo --open
pause
