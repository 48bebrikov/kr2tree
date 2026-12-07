# `kr2tree` — генерация решающих деревьев и RDF/SPARQL из клинических рекомендаций

Прототип программного конвейера для автоматического перевода клинических рекомендаций (КР) Минздрава РФ (Приказ № 103н) в верифицированные решающие деревья, граф знаний в RDF-онтологии `cr:` и исполняемые запросы `SPARQL 1.1`.

## Основные возможности

- **Сегментация и контекстные блоки** (`ingest.py`, `segment.py`, `blocks.py`): разбор PDF/HTML, поиск тезисов от строк УУР/УДД, сборка тезиса с комментариями и таблицами, детектор решающих таблиц.
- **Извлечение правил с защитой от галлюцинаций** (`extract.py`): правила «ЕСЛИ — ТО — КРОМЕ» с валидацией JSON-схемы (`Pydantic`) и трёхметрической проверкой дословных цитат (`RapidFuzz`, порог ≥ 85).
- **Мультионтологическое связывание** (`vocab.py`, `grounding.py`, `rdf_terms.py`): привязка признаков и назначений к `SNOMED CT` (`sct:`), `WHO ATC` (`atc:`), `МКБ-10`, `НМУ` (Приказ № 804н, `nmu:`), `QUDT` (`qudt:`), `SKOS` и `W3C PROV-O`.
- **Детерминированная компиляция и верификация** (`assemble_det.py`, `logic.py`, `verify.py`): сборка решающих деревьев на базе DPLL-решателя выполнимости, проверка достижимости ветвей, противопоказаний и покрытия критериев оценки качества.
- **Исполнение в RDF и SPARQL 1.1** (`triple_model.py`, `rdf_engine.py`, `sparql.py`): трёхзначная логика Клини (`true`/`false`/`unknown`) для обработки `NOT` при неполных данных и трансляция путей деревьев в стандартные запросы `SPARQL 1.1` (`RDFLib`).

## Структура проекта

```text
src/kr2tree/            # исходный код конвейера, DPLL-компилятора, RDF и SPARQL
configs/default.yaml    # настройки моделей, порогов и онтологического связывания
prompts/                # промпты для семантических этапов LLM
docs/examples/migraine/ # готовый пример (таблица 3а, RDF, тестовые факты пациента)
data/runs/              # готовые результаты прогонов ы(КР «Мигрень», КР «Рак желудка»)
tests/                  # модульные и интеграционные тесты (без вызовов LLM)
scripts/                # вспомогательные скрипты (конвертация HTML, демо, проверки URI)
```

## Быстрый старт (без API-ключей)

Требуется Python 3.11+.

```powershell
pip install -e .[dev]
python -m pytest -q
```

Запуск проверки `SPARQL 1.1` и трёхзначной логики на готовом примере диагностической таблицы 3а КР «Мигрень» (`docs/examples/migraine/`):

```powershell
python -m pytest -q tests/test_sparql_and_tables.py
```

## Полный запуск на документе КР

```powershell
Copy-Item .env.example .env   # указать OPENROUTER_API_KEY
python -m kr2tree run data/raw/KR295_4.pdf --until segment   # только сегментация (без LLM)
python -m kr2tree run data/raw/KR295_4.pdf                   # полный конвейер
```

Исполнение сгенерированных запросов `SPARQL 1.1` на готовом прогоне КР «Мигрень» и примере RDF-профиля пациента (`docs/examples/migraine/patient_table3a.ttl`):

```powershell
python -m kr2tree sparql-query data/runs/KR295_4_deepseek_v4_1_flash docs/examples/migraine/patient_table3a.ttl --scenario tbl_3_migraine_without_aura
```

Пример RDF-профиля `docs/examples/migraine/patient_table3a.ttl` (симптомы заданы терминами `SNOMED CT` через `cr:hasFinding`):

```turtle
@prefix cr:   <https://example.org/cr/vocab#> .
@prefix sct:  <http://snomed.info/id/> .
@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .
@prefix case: <urn:cr:case:> .

case:patient1 a cr:Patient ;
    <https://example.org/cr/vocab#property/migraine_attacks_count> "6.0"^^xsd:decimal ;
    <https://example.org/cr/vocab#property/attack_duration_hours> "12.0"^^xsd:decimal ;
    <https://example.org/cr/vocab#property/headache_characteristics>
        <https://example.org/cr/vocab#value/headache_characteristics%2Funilateral> ,
        <https://example.org/cr/vocab#value/headache_characteristics%2Fpulsating> ;
    cr:hasFinding sct:409668002, sct:313387002 ;
    <https://example.org/cr/vocab#property/no_better_alternative_diagnosis> "true"^^xsd:boolean .
```

Команда возвращает JSON со сработавшим листом (`Мигрень без ауры`), выведенным триплетом решения (`cr:hasDiagnosis sct:56097005`) и текстом выполненного запроса `SPARQL 1.1`. Без флага `--scenario` проверяются все деревья выбранного прогона.
