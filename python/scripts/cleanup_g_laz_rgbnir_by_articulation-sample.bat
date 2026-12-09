@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Cleanup G LAZ + RGBNIR by articulation
chcp 65001 >nul

REM =====================================================================
REM  Copie para: cleanup_g_laz_rgbnir_by_articulation.bat
REM  O .bat local fica fora do git; este sample fica no repositorio.
REM
REM  SEGURANCA:
REM    APPLY_DELETE=false -> somente lista e grava CSV; NAO apaga.
REM    APPLY_DELETE=true  -> apaga os arquivos selecionados.
REM  Rode primeiro com false e confira o CSV na pasta deste .bat.
REM
REM  sp_inside binario nao e usado (filtro e so sp_percent / agua / agri).
REM  CLEAN_LAZ / CLEAN_RGBNIR ligam cada pasta (padrao: so LAZ).
REM =====================================================================

set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

set "LAZ_DIR=G:\laz"
set "RGBNIR_DIR=G:\RGBNIR"

REM true = varre/apaga essa pasta. false = pula.
set "CLEAN_LAZ=true"
set "CLEAN_RGBNIR=false"

REM Vazio = ignora o campo.
set "MIN_SP_PERCENT=55"
set "MAX_WATER_PERCENT=40"
set "MAX_AGRI_PERCENT=80"

REM MUDE PARA true SOMENTE DEPOIS DE CONFERIR O DRY-RUN.
set "APPLY_DELETE=false"

REM CSV do dry-run na pasta do .bat (evita G:\ sem espaco).
REM Vazio = grava em G:\ (pai comum de LAZ/RGBNIR).
set "AUDIT_CSV=%~dp0cleanup_laz_rgbnir_audit.csv"

echo ============================================================
echo  Limpeza LAZ + RGBNIR pelo GPKG de articulacao
echo  LAZ    : %LAZ_DIR%  CLEAN_LAZ=%CLEAN_LAZ%
echo  RGBNIR : %RGBNIR_DIR%  CLEAN_RGBNIR=%CLEAN_RGBNIR%
echo  sp_inside: ignorado ^(use MIN_SP_PERCENT^)
if "%MIN_SP_PERCENT%"=="" (echo  SP pct : ignorada) else (echo  SP pct : apaga sp_percent ^<= %MIN_SP_PERCENT%)
if "%MAX_WATER_PERCENT%"=="" (echo  Agua   : ignorada) else (echo  Agua   : apaga water_percent ^>= %MAX_WATER_PERCENT%)
if "%MAX_AGRI_PERCENT%"=="" (echo  Agro   : ignorada) else (echo  Agro   : apaga agri_percent ^>= %MAX_AGRI_PERCENT%)
echo  APPLY_DELETE: %APPLY_DELETE%
if "%AUDIT_CSV%"=="" (echo  CSV    : G:\cleanup_laz_rgbnir_*.csv ^(padrao^)) else (echo  CSV    : %AUDIT_CSV%)
echo ============================================================
echo.

if not exist "%~dp0cleanup_g_laz_rgbnir_by_articulation.py" (
  echo [ERRO] Script Python nao encontrado nesta pasta.
  pause
  exit /b 2
)

set "DO_LAZ=0"
set "DO_RGBNIR=0"
if /I "%CLEAN_LAZ%"=="true" set "DO_LAZ=1"
if /I "%CLEAN_LAZ%"=="1" set "DO_LAZ=1"
if /I "%CLEAN_LAZ%"=="yes" set "DO_LAZ=1"
if /I "%CLEAN_LAZ%"=="sim" set "DO_LAZ=1"
if /I "%CLEAN_RGBNIR%"=="true" set "DO_RGBNIR=1"
if /I "%CLEAN_RGBNIR%"=="1" set "DO_RGBNIR=1"
if /I "%CLEAN_RGBNIR%"=="yes" set "DO_RGBNIR=1"
if /I "%CLEAN_RGBNIR%"=="sim" set "DO_RGBNIR=1"
if "%DO_LAZ%"=="0" if "%DO_RGBNIR%"=="0" (
  echo [ERRO] CLEAN_LAZ e CLEAN_RGBNIR estao false. Ligue pelo menos um.
  pause
  exit /b 2
)

set "PY="
where python >nul 2>&1 && set "PY=python"
if not defined PY (
  where py >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
  echo [ERRO] Python nao esta no PATH.
  pause
  exit /b 2
)

set "LAZ_ARG=--no-laz"
set "RGBNIR_ARG=--no-rgbnir"
set "SP_PERCENT_ARG="
set "WATER_ARG="
set "AGRI_ARG="
set "APPLY_ARG="
set "LOG_ARG="
if "%DO_LAZ%"=="1" set "LAZ_ARG=--laz"
if "%DO_RGBNIR%"=="1" set "RGBNIR_ARG=--rgbnir"
if not "%MIN_SP_PERCENT%"=="" set SP_PERCENT_ARG=--min-sp-percent %MIN_SP_PERCENT%
if not "%MAX_WATER_PERCENT%"=="" set WATER_ARG=--max-water-percent %MAX_WATER_PERCENT%
if not "%MAX_AGRI_PERCENT%"=="" set AGRI_ARG=--max-agri-percent %MAX_AGRI_PERCENT%
if /I "%APPLY_DELETE%"=="true" set "APPLY_ARG=--apply"
if /I "%APPLY_DELETE%"=="1" set "APPLY_ARG=--apply"
if not "%AUDIT_CSV%"=="" set LOG_ARG=--log "%AUDIT_CSV%"

if not defined APPLY_ARG (
  echo [DRY-RUN] NADA SERA APAGADO. Confira o CSV no final.
) else (
  echo ************************************************************
  echo  ATENCAO: APPLY_DELETE=true. ARQUIVOS SERAO APAGADOS.
  echo  Ctrl+C agora para cancelar.
  echo ************************************************************
  timeout /t 10 /nobreak >nul
)
echo.

%PY% -u "%~dp0cleanup_g_laz_rgbnir_by_articulation.py" --laz-dir "%LAZ_DIR%" --rgbnir-dir "%RGBNIR_DIR%" %LAZ_ARG% %RGBNIR_ARG% %SP_PERCENT_ARG% %WATER_ARG% %AGRI_ARG% %APPLY_ARG% %LOG_ARG% %*
set "RC=%ERRORLEVEL%"

echo.
echo Terminou com codigo %RC%.
echo.
pause
exit /b %RC%
