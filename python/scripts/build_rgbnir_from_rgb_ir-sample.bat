@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title RGBNIR  E:\RGB + F:\IR  -^>  G:\RGBNIR
chcp 65001 >nul

REM =====================================================================
REM  Copie para: build_rgbnir_from_rgb_ir.bat  (local, fora do git)
REM  Edite a copia (caminhos E:/F:/G: etc.).
REM
REM  INSIDE_SP=true  -> so rasters dentro de SP.
REM  INSIDE_SP=false -> tambem funde fora de SP, depois dos de dentro.
REM
REM  MAX_WATER_PERCENT=40 -> so tiles com water_percent menor que 40.
REM  Vazio (set "MAX_WATER_PERCENT=") = ignora a coluna.
REM  MAX_AGRI_PERCENT=90 -> so tiles com agri_percent menor que 90.
REM  Vazio (set "MAX_AGRI_PERCENT=") = ignora a coluna.
REM  MIN_SP_PERCENT=60 -> so tiles com sp_percent maior que 60.
REM  Deixe vazio enquanto a coluna sp_percent ainda nao existir no GPKG.
REM =====================================================================

REM >>> true = so dentro de SP. false = tambem fora de SP (depois).
set "INSIDE_SP=true"

REM >>> So grids com water_percent menor que este numero.
REM >>> Vazio (set "MAX_WATER_PERCENT=") = ignora a coluna e pega qualquer agua.
set "MAX_WATER_PERCENT=40"

REM >>> So grids com agri_percent menor que este numero.
REM >>> Vazio (set "MAX_AGRI_PERCENT=") = ignora a coluna.
set "MAX_AGRI_PERCENT=90"

REM >>> So grids com mais que esta porcentagem dentro de SP.
REM >>> Ex.: 60 aceita sp_percent > 60; 60 exato fica de fora.
set "MIN_SP_PERCENT="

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
echo  INSIDE_SP: %INSIDE_SP%
if /I "%INSIDE_SP%"=="false" (
  echo            false = dentro e depois fora de SP
) else if /I "%INSIDE_SP%"=="0" (
  echo            false = dentro e depois fora de SP
) else if /I "%INSIDE_SP%"=="no" (
  echo            false = dentro e depois fora de SP
) else if /I "%INSIDE_SP%"=="nao" (
  echo            false = dentro e depois fora de SP
) else (
  echo            true = so dentro de SP
)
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

set "INSIDE_ARG=--inside-sp"
if /I "%INSIDE_SP%"=="false" set "INSIDE_ARG=--no-inside-sp"
if /I "%INSIDE_SP%"=="0" set "INSIDE_ARG=--no-inside-sp"
if /I "%INSIDE_SP%"=="no" set "INSIDE_ARG=--no-inside-sp"
if /I "%INSIDE_SP%"=="nao" set "INSIDE_ARG=--no-inside-sp"
set "WATER_ARG="
set "AGRI_ARG="
set "SP_PERCENT_ARG="
if not "%MAX_WATER_PERCENT%"=="" set WATER_ARG=--max-water-percent %MAX_WATER_PERCENT%
if not "%MAX_AGRI_PERCENT%"=="" set AGRI_ARG=--max-agri-percent %MAX_AGRI_PERCENT%
if not "%MIN_SP_PERCENT%"=="" set SP_PERCENT_ARG=--min-sp-percent %MIN_SP_PERCENT%

echo Usando: %PY%
echo Argumentos extras: %*
echo.

%PY% -u "%~dp0build_rgbnir_from_rgb_ir.py" %INSIDE_ARG% %SP_PERCENT_ARG% %WATER_ARG% %AGRI_ARG% %*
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
