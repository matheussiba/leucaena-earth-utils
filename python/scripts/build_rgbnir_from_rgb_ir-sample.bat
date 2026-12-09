@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title RGBNIR  E:\RGB + F:\IR  -^>  G:\RGBNIR
chcp 65001 >nul

REM =====================================================================
REM  Copie para: build_rgbnir_from_rgb_ir.bat  (local, fora do git)
REM  Edite a copia (caminhos E:/F:/G: etc.).
REM
REM  sp_inside binario nao e usado; use MIN_SP_PERCENT.
REM  MAX_WATER_PERCENT=40 -> so tiles com water_percent menor que 40.
REM  MAX_AGRI_PERCENT=80 -> so tiles com agri_percent menor que 80.
REM  MIN_SP_PERCENT=55 -> so tiles com sp_percent maior que 55.
REM  Vazio (set "MAX_WATER_PERCENT=") = ignora a coluna.
REM =====================================================================

REM >>> So grids com water_percent menor que este numero.
REM >>> Vazio (set "MAX_WATER_PERCENT=") = ignora a coluna e pega qualquer agua.
set "MAX_WATER_PERCENT=40"

REM >>> So grids com agri_percent menor que este numero.
REM >>> Vazio (set "MAX_AGRI_PERCENT=") = ignora a coluna.
set "MAX_AGRI_PERCENT=80"

REM >>> So grids com mais que esta porcentagem dentro de SP.
REM >>> Ex.: 55 aceita sp_percent > 55; 55 exato fica de fora.
set "MIN_SP_PERCENT=55"

REM >>> true = log verboso (tmp.tif, bandas, PULA/FILA...). false = so tempo/espaco/progresso.
set "DEBUG=false"

set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
REM Evita o CMD "congelar" o print ate clicar/redimensionar (Quick Edit).
reg add "HKCU\Console" /v QuickEdit /t REG_DWORD /d 0 /f >nul 2>&1

echo ============================================================
echo  RGB + IR  -^>  RGBNIR de 4 bandas
echo  RGB    E:\RGB
echo  IR     F:\IR
echo  Saida  G:\RGBNIR
echo  Retoma sozinho: o que ja estiver em G:\RGBNIR e pulado.
echo  Planilhas: rgbnir_summary.csv e rgbnir_registry.csv
echo  sp_inside: ignorado ^(use MIN_SP_PERCENT^)
if "%MAX_WATER_PERCENT%"=="" (
  echo  Agua    : sem limite
) else (
  echo  Agua    : water_percent ^< %MAX_WATER_PERCENT%
)
if "%MAX_AGRI_PERCENT%"=="" (
  echo  Agro    : sem limite
) else (
  echo  Agro    : agri_percent ^< %MAX_AGRI_PERCENT%
)
if "%MIN_SP_PERCENT%"=="" (
  echo  %% SP    : sem limite
) else (
  echo  %% SP    : sp_percent ^> %MIN_SP_PERCENT%
)
echo  DEBUG   : %DEBUG%
echo ============================================================
echo.

set "PY="
where python >nul 2>&1 && set "PY=python"
if not defined PY (
    where py >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    echo [ERRO] Python nao esta no PATH.
    echo Instale Python ou abra o OSGeo4W / prompt do QGIS e rode este .bat de la.
    echo.
    pause
    exit /b 2
)

set "WATER_ARG="
set "AGRI_ARG="
set "SP_PERCENT_ARG="
set "DEBUG_ARG=--no-debug"
if not "%MAX_WATER_PERCENT%"=="" set WATER_ARG=--max-water-percent %MAX_WATER_PERCENT%
if not "%MAX_AGRI_PERCENT%"=="" set AGRI_ARG=--max-agri-percent %MAX_AGRI_PERCENT%
if not "%MIN_SP_PERCENT%"=="" set SP_PERCENT_ARG=--min-sp-percent %MIN_SP_PERCENT%
if /I "%DEBUG%"=="true" set "DEBUG_ARG=--debug"

echo Usando: %PY%
echo Argumentos extras: %*
echo.

%PY% -u "%~dp0build_rgbnir_from_rgb_ir.py" %SP_PERCENT_ARG% %WATER_ARG% %AGRI_ARG% %DEBUG_ARG% %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="3" (
    echo [AVISO] Outra copia deste script JA ESTA RODANDO ^(trava no disco de saida^).
    echo         Nao abra duas janelas. Deixe a outra continuar; esta so avisa e sai.
    echo Codigo: 3
    echo.
    echo Esta janela fecha sozinha em 15 segundos...
    timeout /t 15 /nobreak >nul
    exit /b 3
)

echo Terminou com codigo %RC%.
echo Resumo:      G:\RGBNIR\rgbnir_summary.csv
echo Registro:    G:\RGBNIR\rgbnir_registry.csv
echo Dicionario:  G:\RGBNIR\rgbnir_registry_dicionario.csv
echo.
echo Se o codigo nao for 0, rode este .bat de novo para continuar do que falta.

REM Duplo clique: pausa para da para ler. Ja dentro de um CMD aberto: nao pausa.
echo %cmdcmdline% | findstr /i /c:"%~f0" >nul
if %errorlevel%==0 pause
exit /b %RC%
