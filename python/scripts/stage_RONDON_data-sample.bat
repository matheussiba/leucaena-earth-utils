@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Stage RONDON - LAZ+TIF  external HD  -^>  local
chcp 65001 >nul

REM =====================================================================
REM  Salve como: stage_RONDON_data.bat  (na mesma pasta do .py)
REM
REM  TRANSFER_LIDAR / TRANSFER_TIF: true ou false. Pelo menos um true.
REM  DRY_RUN: true = so simula sem copiar nem apagar; false = copia real.
REM  BLOCO: vazio = todos. Varios separados por virgula: EF,2024
REM  IGNORE_API: true = nao consulta leucaena.earth; false = exige token.
REM =====================================================================

set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
reg add "HKCU\Console" /v QuickEdit /t REG_DWORD /d 0 /f >nul 2>&1

REM >>> Pastas. SRC = HD externo (RONDON). DEST = destino local.
set "SRC=F:\laz"
set "DEST=E:\laz"

REM >>> O que transferir (true / false)
set "TRANSFER_LIDAR=true"
set "TRANSFER_TIF=false"

REM >>> true = apenas simula (nao copia nada). false = copia de verdade.
set "DRY_RUN=false"

REM >>> Filtro de BLOCO (vazio = todos). Ex.: set "BLOCO=EF" ou "ES_23,2024"
set "BLOCO="

REM >>> GPKG de articulacao IGC (usado quando BLOCO ou --list-blocos estiver ativo)
set "ARTICULACAO=E:\dados-msb\00-GITHUB\leucaena-earth-utils\data\articulacao_igc_sp\articulacao-igc-merged-spatialindex-sirgas2000.gpkg"

REM >>> Cota. Deixe vazio para copiar tudo o que falta.
set "MAX_FILES="
set "MAX_GB="

REM >>> API leucaena.earth. true = ignora API (copia direta); false = usa API.
set "IGNORE_API=true"
set "TRACK=lidar"
set "ALS_API_URL=https://leucaena.earth"
REM >>> Se IGNORE_API=false, cole o token abaixo (entre as aspas).
set "ALS_MACHINE_TOKEN="

echo ============================================================
echo  Stage RONDON - LAZ + optical (.tif)
echo  Origem     : %SRC%
echo  Destino    : %DEST%
echo  Tipos      : LIDAR=%TRANSFER_LIDAR%  ^|  TIF=%TRANSFER_TIF%
echo  Dry-run    : %DRY_RUN%
if "%BLOCO%"=="" (
  echo  BLOCO      : todos ^(sem filtro^)
) else (
  echo  BLOCO      : %BLOCO%
)
echo  Articulacao: %ARTICULACAO%
if "%MAX_FILES%"=="" (
  echo  Arquivos   : sem limite
) else (
  echo  Arquivos   : %MAX_FILES% novos
)
if "%MAX_GB%"=="" (
  echo  GB         : sem limite
) else (
  echo  GB         : %MAX_GB%
)
if "%MAX_FILES%"=="" if "%MAX_GB%"=="" echo  Cota       : nenhuma ^> copia o que ainda falta
if /I "%IGNORE_API%"=="true" (
  echo  API        : desligada ^(IGNORE_API=true^)
) else (
  echo  API        : %ALS_API_URL% ^(track=%TRACK%^)
  if "%ALS_MACHINE_TOKEN%"=="" (
    echo  Token      : vazio = o Python recusa ^(nao copia as cegas^)
  ) else (
    echo  Token      : definido no .bat ^(nao exibido^)
  )
)
echo ============================================================
echo.

if not exist "%~dp0stage_RONDON_data.py" (
  echo [ERRO] Nao achei stage_RONDON_data.py nesta pasta:
  echo   %~dp0
  echo.
  pause
  exit /b 2
)

if not exist "%SRC%\" (
  echo [ERRO] Pasta de origem nao existe: %SRC%
  echo Edite SRC neste .bat. Aponte para a pasta do HD externo.
  echo.
  pause
  exit /b 2
)

if not "%BLOCO%"=="" if not exist "%ARTICULACAO%" (
  echo [ERRO] Articulacao nao encontrada: %ARTICULACAO%
  echo.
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
  echo.
  pause
  exit /b 2
)

set "LIDAR_ARG=--transfer-lidar"
if /I "%TRANSFER_LIDAR%"=="false" set "LIDAR_ARG=--no-transfer-lidar"
if /I "%TRANSFER_LIDAR%"=="0" set "LIDAR_ARG=--no-transfer-lidar"
if /I "%TRANSFER_LIDAR%"=="nao" set "LIDAR_ARG=--no-transfer-lidar"
if /I "%TRANSFER_LIDAR%"=="no" set "LIDAR_ARG=--no-transfer-lidar"

set "TIF_ARG=--transfer-tif"
if /I "%TRANSFER_TIF%"=="false" set "TIF_ARG=--no-transfer-tif"
if /I "%TRANSFER_TIF%"=="0" set "TIF_ARG=--no-transfer-tif"
if /I "%TRANSFER_TIF%"=="nao" set "TIF_ARG=--no-transfer-tif"
if /I "%TRANSFER_TIF%"=="no" set "TIF_ARG=--no-transfer-tif"

set "DRY_ARG="
if /I "%DRY_RUN%"=="true" set "DRY_ARG=--dry-run"
if /I "%DRY_RUN%"=="1" set "DRY_ARG=--dry-run"
if /I "%DRY_RUN%"=="sim" set "DRY_ARG=--dry-run"
if /I "%DRY_RUN%"=="yes" set "DRY_ARG=--dry-run"

set "FILES_ARG="
set "GB_ARG="
set "BLOCO_ARG="
set "ARTIC_ARG="
set "API_ARG="

if not "%MAX_FILES%"=="" set "FILES_ARG=--max-files %MAX_FILES%"
if not "%MAX_GB%"=="" set "GB_ARG=--max-gb %MAX_GB%"
if not "%BLOCO%"=="" set BLOCO_ARG=--bloco "%BLOCO%"
if not "%ARTICULACAO%"=="" set ARTIC_ARG=--articulacao "%ARTICULACAO%"
if /I "%IGNORE_API%"=="true" set "API_ARG=--ignore-api"
if /I "%IGNORE_API%"=="1" set "API_ARG=--ignore-api"
if /I "%IGNORE_API%"=="sim" set "API_ARG=--ignore-api"

echo Usando: %PY%
echo Argumentos extras: %*
echo.

%PY% -u "%~dp0stage_RONDON_data.py" --source "%SRC%" --dest "%DEST%" %LIDAR_ARG% %TIF_ARG% %DRY_ARG% --als-api-url "%ALS_API_URL%" --track "%TRACK%" %ARTIC_ARG% %BLOCO_ARG% %FILES_ARG% %GB_ARG% %API_ARG% %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="3" (
  echo [AVISO] Outra copia deste script JA ESTA RODANDO ^(trava no destino^).
  echo         Nao abra duas janelas. Deixe a outra continuar; esta so avisa e sai.
  echo Codigo: 3
  echo.
  echo Esta janela fecha sozinha em 15 segundos...
  timeout /t 15 /nobreak >nul
  exit /b 3
)

echo Terminou com codigo %RC%.
echo Manifesto: %DEST%\stage_external_laz_tif_manifest.csv
echo.
if not "%RC%"=="0" (
  echo Se o codigo nao for 0, rode este .bat de novo.
  echo O que ja foi copiado nao e repetido, e qualquer .partial/.tmp antigo e limpo.
)

REM Duplo clique: pausa para dar para ler. Ja dentro de um CMD aberto: nao pausa.
echo %cmdcmdline% | findstr /i /c:"%~f0" >nul
if %errorlevel%==0 pause
exit /b %RC%