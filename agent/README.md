## Из папки `agent` в PowerShell

### Юнит-тесты → `../defense/results_unit.xml`

```powershell
& '..\.venv\Scripts\python.exe' -X utf8 -m pytest tests/test_unit.py tests/test_telegram.py -v --junitxml=../defense/results_unit.xml
```

### Eval с вызовами API → `../defense/results_eval.xml`

```powershell
& '..\.venv\Scripts\python.exe' -X utf8 -m pytest tests/test_eval.py -v --live --junitxml=../defense/results_eval.xml
```
