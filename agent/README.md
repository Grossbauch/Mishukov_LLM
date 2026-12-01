# Ассистент преподавателя для проверки работ

Преподаватель выбирает рубрику и передаёт текст работы. Агент предлагает балл по каждому критерию, приводит объяснение и цитату из работы. Итог остаётся предложением для преподавателя. Примеры и рубрика вымышлены.

[Отчёт для предзащиты](METRICS.md) · [Результаты прогона 6/6](reports/baseline-2026-12-01.json) · [Трейс работы на 7/10](reports/trace-no-check.json)

## Запуск в PowerShell

Из каталога `agent` в текущем репозитории:

```powershell
& '../.venv/Scripts/python.exe' -X utf8 run_grader.py
```

Команда использует `examples/no-check.txt` и `examples/linear-equation.json`. 
`python -m pip install -r requirements.txt` необходим для установки зависимостей.
`.env` обязательно нужно добавить в корневой `.gitignore`.

Чтобы задать работу и рубрику явно:

```powershell
& '../.venv/Scripts/python.exe' -X utf8 run_grader.py examples/one-side.txt --rubric examples/linear-equation.json
```

Для одного запуска можно выбрать модель через `--model`. Если Polza возвращает HTTP 503 для Mistral, можно повторить демо с DeepSeek в режиме `low`:

```powershell
& '../.venv/Scripts/python.exe' -X utf8 run_grader.py --model 'deepseek/deepseek-v4.1-flash@reasoning_effort=low'
```

## Диалог в терминале

Выбери готовую рубрику при запуске, вставь текст синтетической работы в строку «Преподаватель» и набери `/проверить` отдельной строкой. Агент ответит с баллами, объяснениями и ID трейса. За один сеанс можно проверить несколько работ по выбранной рубрике. Команда `/выход` завершает сеанс.

```powershell
& '../.venv/Scripts/python.exe' -X utf8 run_grader.py --chat --rubric examples/discount-rubric.json
```


## Трейс и метрики

Команда печатает ID и полный путь к JSON-трейсу этого же запроса. Трейс можно открыть в редакторе или командой `run_grader.py --show-trace <путь>` через тот же Python. На шаге `load_rubric` видны условия начисления баллов. На `propose_grades` видны ответ, расход токенов и стоимость в рублях, если провайдер их вернул. На `verify_grades` видны причины отклонения результата или проверенный итог.

Каждый запуск получает собственный JSON. Старые трейсы можно хранить для сравнения запусков. Чтобы открыть последний трейс проверки работы:

```powershell
& '../.venv/Scripts/python.exe' -X utf8 run_grader.py --show-latest
```