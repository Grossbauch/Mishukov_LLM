# Запуск бота и проверка качества

Команды выполняются в PowerShell из корня репозитория. Существующий Langfuse v3 должен быть доступен по адресу [127.0.0.1:3000](http://127.0.0.1:3000/project/assistant). В корневом `.env` укажи ключи этого проекта: `LANGFUSE_PUBLIC_KEY` и `LANGFUSE_SECRET_KEY`. Для запуска Python на Windows выстави `LANGFUSE_BASE_URL=http://127.0.0.1:3000`. Compose обращается к тому же серверу через `host.docker.internal`. Для другого сервера укажи `LANGFUSE_CONTAINER_URL`.

## Запуск Telegram

Останови другой экземпляр бота с тем же токеном. Затем запусти:

```powershell
docker compose up -d --build
docker compose ps
docker compose logs -f bot
```

Файлы из `agent/.grader-runs` доступны контейнеру и локальному Python. В папке хранятся база Telegram, трейсы и отчёты. После `docker compose restart bot` состояние должно сохраниться.

## История расходов

```powershell
& '.\.venv\Scripts\python.exe' -B -X utf8 agent/run_grader.py --check-langfuse
& '.\.venv\Scripts\python.exe' -B -X utf8 agent/run_grader.py --sync-langfuse
Start-Process 'http://127.0.0.1:3000/project/assistant'
```

Импорт собирает локальные трейсы, журнал расхода, архивные JSON и сохранённый live-eval XML. Дубликаты определяются по ID трейса. Импортированные трейсы называются `grader-history`. На вкладке Scores выбери `provider_cost_rub` и диапазон с даты первого прогона до текущего дня. На дашборде для этого score используй **сумму**. Карточка Model costs показывает расчёт Langfuse в долларах. Отчёт `agent/.grader-runs/usage/report.json` содержит известные расходы в рублях и число записей с отсутствующей ценой.

## Сравнение готовых оценок

```powershell
$downloads = Join-Path $env:USERPROFILE 'Downloads'
& '.\.venv\Scripts\python.exe' -B -X utf8 agent/run_eval.py (Join-Path $downloads 'grades-v1 (2).xlsx') (Join-Path $downloads 'ДЗ1. Определяемся с проектом (для студентов).xlsx') --output agent/.grader-runs/eval/smart-workbooks.json
```

Скрипт сопоставляет строки по четырём полям работы и сравнивает балл модели с оценкой в разделе «Цель проекта по SMART» эталонного комментария. В JSON также доступна общая оценка проекта из столбца G. Если нет численных эталонных баллов по буквам SMART, точность по критериям имеет значение `null`.

Сравнение готовых файлов выполняется локально. Оно не вызывает модель и не публикует данные или метрики в Langfuse.
