За пять переводов из двоичной системы начисляется 1, 1, 1, 3 и 4 балла. Зачёт начинается с 5 баллов. Шкала оценок: 9–10 → 5, 7–8 → 4, 5–6 → 3, 0–4 → 2.

## Граф LangGraph

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	model(model)
	tools(tools<hr/><small><em>__tools = check_work, assign_grade</em></small>)
	__end__([<p>__end__</p>]):::last
	__start__ --> model;
	model -.-> __end__;
	model -.-> tools;
	tools --> model;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

## Диалог

```text
1. Учитель: Задание: перевести пять двоичных чисел в десятичные.
task: 101 1001 1101 10000 11011
answer: 5 9 13 16 25
Сначала вызови check_work с исходными строками task и answer. Затем вызови assign_grade с points из результата проверки. По результатам обоих инструментов сообщи по-русски, принята ли работа, баллы из 10, оценку из 5 и объясни ошибки.

2. Модель → check_work({"task": "101 1001 1101 10000 11011", "answer": "5 9 13 16 25"}) [call_209d1dcf8688412299a5578c]

3. check_work [call_209d1dcf8688412299a5578c]: {"points": 6, "maximum": 10, "errors": ["№5: 11011₂ = 27, ответ «25», потеряно баллов: 4"]}

4. Модель → assign_grade({"points": 6}) [call_01a2952338f8704da10e40e0]

5. assign_grade [call_01a2952338f8704da10e40e0]: {"points": 6, "grade": 3, "accepted": true}

6. Модель: Работа **принята**.

- **Баллы:** 6 из 10  
- **Оценка:** 3 из 5  

**Ошибка:**  
В пятом номере двоичное число `11011₂` переведено как `25`, но правильный ответ — `27`:
`11011₂ = 16 + 8 + 0 + 2 + 1 = 27`.

Первые четыре числа переведены верно:
`101₂ = 5`, `1001₂ = 9`, `1101₂ = 13`, `10000₂ = 16`.
```

В сообщении 3 `check_work` вернул `points = 6`. В сообщении 4 модель передала это число в `assign_grade`.

## Трейс из Langfuse

Trace ID `222cdf4a172e00e99d11833a2ef6d6bf`. Маршрут: `model` → `tools` → `model` → `tools` → `model`.

При втором обращении модель получила вопрос учителя, запрос на проверку и результат проверки.

| Шаг | Вход | Время, мс |
|---|---|---:|
| `model` | Сообщений: 1 | 2155.00 |
| `check_work` | {"task": "101 1001 1101 10000 11011", "answer": "5 9 13 16 25"} | 1.00 |
| `model` | Сообщений: 3 | 916.00 |
| `assign_grade` | {"points": 6} | 1.00 |
| `model` | Сообщений: 5 | 3490.00 |

<details>
<summary>Выгрузка шагов и вызовов инструментов</summary>

```json
{
  "trace_id": "222cdf4a172e00e99d11833a2ef6d6bf",
  "observations": [
    {
      "name": "session_02",
      "type": "CHAIN",
      "id": "b3d295fc6f17e97c",
      "parent": null,
      "start": "2026-12-20T20:27:21.947000+00:00",
      "duration_ms": 6577.0
    },
    {
      "name": "model",
      "type": "CHAIN",
      "id": "a03bf8f4fd37eb2f",
      "parent": "b3d295fc6f17e97c",
      "start": "2026-12-20T20:27:21.952000+00:00",
      "duration_ms": 2155.0,
      "input_messages": 1
    },
    {
      "name": "ChatOpenAI",
      "type": "GENERATION",
      "id": "3261efcf547a4d0a",
      "parent": "a03bf8f4fd37eb2f",
      "start": "2026-12-20T20:27:21.956000+00:00",
      "duration_ms": 2150.0,
      "model": "deepseek/deepseek-v4.1-flash"
    },
    {
      "name": "tools_condition",
      "type": "CHAIN",
      "id": "49e469ab2e31c6ec",
      "parent": "a03bf8f4fd37eb2f",
      "start": "2026-12-20T20:27:24.106000+00:00",
      "duration_ms": 1.0,
      "route": "tools"
    },
    {
      "name": "tools",
      "type": "CHAIN",
      "id": "a8a29060be0b786d",
      "parent": "b3d295fc6f17e97c",
      "start": "2026-12-20T20:27:24.108000+00:00",
      "duration_ms": 4.0
    },
    {
      "name": "check_work",
      "type": "TOOL",
      "id": "9ff62bc4ce04fc56",
      "parent": "a8a29060be0b786d",
      "start": "2026-12-20T20:27:24.110000+00:00",
      "duration_ms": 1.0,
      "input": {
        "task": "101 1001 1101 10000 11011",
        "answer": "5 9 13 16 25"
      },
      "tool_call_id": "call_209d1dcf8688412299a5578c",
      "output": {
        "points": 6,
        "maximum": 10,
        "errors": [
          "№5: 11011₂ = 27, ответ «25», потеряно баллов: 4"
        ]
      }
    },
    {
      "name": "model",
      "type": "CHAIN",
      "id": "1ce476b4dcf7dba2",
      "parent": "b3d295fc6f17e97c",
      "start": "2026-12-20T20:27:24.112000+00:00",
      "duration_ms": 916.0,
      "input_messages": 3
    },
    {
      "name": "ChatOpenAI",
      "type": "GENERATION",
      "id": "8e65fc23b04668f0",
      "parent": "1ce476b4dcf7dba2",
      "start": "2026-12-20T20:27:24.114000+00:00",
      "duration_ms": 912.0,
      "model": "deepseek/deepseek-v4.1-flash"
    },
    {
      "name": "tools_condition",
      "type": "CHAIN",
      "id": "b6422e28c162898a",
      "parent": "1ce476b4dcf7dba2",
      "start": "2026-12-20T20:27:25.027000+00:00",
      "duration_ms": 0.0,
      "route": "tools"
    },
    {
      "name": "tools",
      "type": "CHAIN",
      "id": "4c2362eaae667f50",
      "parent": "b3d295fc6f17e97c",
      "start": "2026-12-20T20:27:25.028000+00:00",
      "duration_ms": 4.0
    },
    {
      "name": "assign_grade",
      "type": "TOOL",
      "id": "eff31bd1cc397784",
      "parent": "4c2362eaae667f50",
      "start": "2026-12-20T20:27:25.030000+00:00",
      "duration_ms": 1.0,
      "input": {
        "points": 6
      },
      "tool_call_id": "call_01a2952338f8704da10e40e0",
      "output": {
        "points": 6,
        "grade": 3,
        "accepted": true
      }
    },
    {
      "name": "model",
      "type": "CHAIN",
      "id": "9ddbb6cb8b4be3e2",
      "parent": "b3d295fc6f17e97c",
      "start": "2026-12-20T20:27:25.032000+00:00",
      "duration_ms": 3490.0,
      "input_messages": 5
    },
    {
      "name": "ChatOpenAI",
      "type": "GENERATION",
      "id": "ddf0e7906c4584cd",
      "parent": "9ddbb6cb8b4be3e2",
      "start": "2026-12-20T20:27:25.033000+00:00",
      "duration_ms": 3487.0,
      "model": "deepseek/deepseek-v4.1-flash"
    },
    {
      "name": "tools_condition",
      "type": "CHAIN",
      "id": "52a0264a0e7b2ded",
      "parent": "9ddbb6cb8b4be3e2",
      "start": "2026-12-20T20:27:28.520000+00:00",
      "duration_ms": 1.0,
      "route": "__end__"
    }
  ]
}
```

</details>
