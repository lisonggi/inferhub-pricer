@echo off
chcp 65001 >nul
cd /d "%~dp0"
title InferHub 自动调价（命令行）
echo ============================================
echo  InferHub 自动比价调价（命令行）
echo  DRY-RUN：只打印决策，不会改价
echo ============================================
python -m inferhub_pricer.cli --once --dump
pause
