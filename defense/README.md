# Тесты на 22.12.2026

## Из корня репозитория в PowerShell

### Юнит-тесты → `defense/results_unit.xml`

```powershell
& '.\.venv\Scripts\python.exe' -X utf8 -m pytest agent/tests/test_unit.py -v --junitxml=defense/results_unit.xml
```

### Eval с вызовами API → `defense/results_eval.xml`

```powershell
& '.\.venv\Scripts\python.exe' -X utf8 -m pytest agent/tests/test_eval.py -v --live --junitxml=defense/results_eval.xml
```
