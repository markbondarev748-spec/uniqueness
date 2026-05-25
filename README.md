# uniqueness — локальный антиплагиат

CLI на чистом Python stdlib для проверки текстов на уникальность против накопленной локальной базы. Работает offline, без внешних API.

## Установка

Уже установлен в `~/Applications/uniqueness/`. Зависимостей нет — только Python 3.10+ (нужен `from __future__ import annotations` и type hints с `|`).

## Использование через Claude Code

Скажи Claude `/uniqueness check <текст>` или просто "проверь этот текст на уникальность" — он сам запустит нужную подкоманду.

## Прямой запуск из терминала

```bash
cd ~/Applications/uniqueness

# Добавить текст
python3 uniq.py add --title "Моя статья" --source "vc-draft" --tags "ai,blog" -f path/to/text.md

# Из буфера обмена
pbpaste | python3 uniq.py add --title "Quick add" --source "clipboard"

# Проверить
python3 uniq.py check --pretty -f path/to/new_text.md

# Список
python3 uniq.py list --pretty --limit 20
python3 uniq.py list --pretty --tag ai
python3 uniq.py list --pretty --source vc-draft

# Удалить
python3 uniq.py remove 5

# Статистика
python3 uniq.py stats --pretty
```

## Как работает

**Точное совпадение:** SHA256 от нормализованного текста (lowercase, без пунктуации, схлопнутые пробелы). Ловит дословные копии и форматные перепечатки.

**Шинглы:** окно из 5 слов, SHA1 каждого окна. Метрики на основе пересечения множеств шинглов:
- `coverage_input` = доля шинглов входного текста, найденных в базе. Главная метрика "% не-уникальности".
- `coverage_base` = доля шинглов конкретного базового текста, покрытых входом. Полезно понять "входной текст почти полностью содержит вот этот старый".
- `jaccard` = |A ∩ B| / |A ∪ B|. Симметричная мера схожести.

**rewrite_targets** — главное поле для пользователя: дедуплицированный список фрагментов, которые надо переписать. Каждый элемент содержит оригинальный текст (с регистром и пунктуацией из исходника), char_start/char_end в исходном тексте, и список базовых записей `matched_in`, с которыми пересекается. Метрика `overall.pct_text_to_rewrite` — какой % входного текста (по словам) покрыт совпадениями.

**Пороги вердикта:**
| coverage_input | verdict |
|---|---|
| ≥ 0.95 или exact_match | `duplicate` |
| ≥ 0.30 | `highly_similar` |
| ≥ 0.10 | `partially_similar` |
| < 0.10 | `mostly_unique` |

## Схема БД

```
texts:    id, title, source, tags, content, content_hash (UNIQUE),
          word_count, shingle_count, added_at
shingles: shingle_hash, text_id (FK CASCADE), position
```

Индексы по `shingles.shingle_hash` и `shingles.text_id`. Размер: примерно 100 байт на шингл (на 1000-словный текст ≈ 100 КБ записей в shingles).

## Бэкап

База — один файл `db.sqlite`. Скопируй его — это весь бэкап. В git **не коммитить** (тексты могут быть приватные).

## Ограничения

- Только лексический поиск, не семантический. Перефраз "поменял все слова на синонимы" не поймается.
- Окно фиксированное — 5 слов. Подкрученные пороги/окно требуют правки `SHINGLE_N` в `uniq.py` и пересборки базы.
- Один текст = одна запись. Нет авто-разбиения длинных статей на абзацы — длинный текст обрабатывается целиком.
- Нет sync между машинами — каждый держит свою локальную базу.
