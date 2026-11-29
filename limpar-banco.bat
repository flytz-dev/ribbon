@echo off
rem Apaga o historico de auditorias e os modelos criados no assistente (as contas continuam).
rem Feche o servidor antes de rodar.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Ambiente nao encontrado. Rode o setup.bat primeiro.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m tools.clear_database %*
pause
