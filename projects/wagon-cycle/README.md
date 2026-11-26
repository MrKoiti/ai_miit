## Запуск

Нужен Python 3.11–3.13. Команды выполняются из каталога `wagon-cycle`.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python forecast.py
python -m pytest -q
python app.py --set-key
python app.py
```

Откройте [веб-чат](http://127.0.0.1:8002). Если порт занят, запустите `python app.py --port 8003`.

Архив содержит модель, обученную на приложенном датасете. Команда `python forecast.py` воспроизводит обучение и пересчитывает отчёт `artifacts/metrics.json`. Загружайте сериализованные артефакты только из доверенного источника.

Команда `python app.py --set-key` принимает ключ без отображения при вводе и сохраняет его локально. Можно указать ключ через переменную окружения `LLM_API_KEY`. Адрес по умолчанию — `https://llm.kamani.tech/v1`, модель — `course-fast`. Их можно задать через `LLM_BASE_URL` и `LLM_MODEL`.

## Файлы

| Файл | Содержимое |
|---|---|
| `forecast.py` | Подготовка данных, обучение, контрольная оценка, прогноз и объяснение |
| `agent.py` | Вызов прокси, схемы инструментов, проверка аргументов, ответ логисту |
| `app.py` | Веб-сервер, диалоги и журнал в SQLite |
| `data/wagon_cycles.csv.gz` | Исходная учебная выгрузка курса для варианта А |
| `artifacts/metrics.json` | Метрики апрельской проверки |
| `tests/test_project.py` | Проверки модели, отказов, диалога, SQLite и формата вызова прокси |
