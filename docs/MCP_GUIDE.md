# Руководство по MCP-серверу баз чатов

`mcp_db_server.py` даёт Claude доступ только на чтение к SQLite-базам чатов из `databases/`. С его помощью можно задавать вопросы по переписке обычным языком: Claude сам составляет SQL, выполняет его через сервер и разбирает результат.

## Содержание

1. [Два способа подключения](#1-два-способа-подключения)
2. [Локальное подключение](#2-локальное-подключение)
3. [Удалённое подключение по ссылке](#3-удалённое-подключение-по-ссылке)
4. [Инструменты сервера](#4-инструменты-сервера)
5. [Структура базы](#5-структура-базы)
6. [Как формулировать запросы к Claude](#6-как-формулировать-запросы-к-claude)
7. [Примеры SQL](#7-примеры-sql)
8. [Полнотекстовый поиск](#8-полнотекстовый-поиск)
9. [Ограничения и защита](#9-ограничения-и-защита)
10. [Проверка без Claude через curl](#10-проверка-без-claude-через-curl)
11. [Администрирование удалённого сервера](#11-администрирование-удалённого-сервера)
12. [Решение проблем](#12-решение-проблем)

---

## 1. Два способа подключения

| | Локальный | Удалённый |
|---|---|---|
| Имя в Claude Code | `chatgeist-db` | `chatgeist-db-remote` |
| Транспорт | stdio (дочерний процесс) | HTTPS |
| Адрес | нет | `https://64-227-118-253.sslip.io/mcp` |
| Какие базы читает | `databases/` на вашем компьютере | `databases/` на сервере, обновляются cron каждые 4 часа |
| Авторизация | не нужна | токен в заголовке `Authorization: Bearer` |
| Где работает | только в каталоге проекта | с любой машины, где есть токен |

Оба варианта дают одни и те же три инструмента. Если нужны свежие данные, используйте удалённый: локальные базы обновляются, только когда вы сами запускаете `update_manager.py`.

Когда подключены оба сервера, уточняйте в запросе, какой использовать: «через remote» или «в локальной базе». Иначе Claude выберет сам.

---

## 2. Локальное подключение

Настраивать ничего не нужно. В корне проекта лежит `.mcp.json`:

```json
{
  "mcpServers": {
    "chatgeist-db": {
      "command": "uv",
      "args": ["run", "--quiet", "--script", "mcp_db_server.py"]
    }
  }
}
```

Порядок работы:

1. Перейдите в каталог проекта и запустите `claude`.
2. При первом запуске Claude Code спросит, доверять ли серверу из `.mcp.json`. Согласитесь.
3. Проверьте состояние командой `/mcp` внутри Claude Code или `claude mcp list` в терминале. Напротив `chatgeist-db` должно стоять `Connected`.

Требования: установленный `uv` и хотя бы одна база в `databases/`. Зависимости сервера `uv` ставит сам по шапке файла `mcp_db_server.py`.

---

## 3. Удалённое подключение по ссылке

### Получить токен

Токен хранится на сервере в `/etc/chatgeist-mcp.env`, файл читается только от root:

```bash
ssh -i ~/.ssh/id_ed25519_remote root@64.227.118.253 cat /etc/chatgeist-mcp.env
```

Нужное значение стоит в строке `MCP_HTTP_TOKEN=`.

### Подключить в Claude Code

```bash
claude mcp add --transport http chatgeist-db-remote https://64-227-118-253.sslip.io/mcp \
  --header "Authorization: Bearer ТОКЕН"
```

По умолчанию запись действует только для каталога, в котором выполнена команда. Чтобы сервер был доступен во всех проектах, добавьте `--scope user`.

Проверка и удаление:

```bash
claude mcp list                        # должно быть: chatgeist-db-remote ... Connected
claude mcp remove chatgeist-db-remote
```

### Другие клиенты

Подойдёт любой MCP-клиент, который умеет транспорт streamable HTTP и позволяет задать свой заголовок запроса. Укажите адрес `https://64-227-118-253.sslip.io/mcp` и заголовок `Authorization: Bearer ТОКЕН`.

Коннекторы claude.ai статический токен не принимают, им нужен OAuth. Сервер его не поддерживает.

### Обращение с токеном

Токен даёт доступ ко всей переписке во всех базах вместе с именами авторов. Не кладите его в git, не пересылайте в чатах. Если токен мог утечь, смените его по инструкции из [раздела 11](#11-администрирование-удалённого-сервера).

---

## 4. Инструменты сервера

### `list_databases()`

Возвращает список баз: имя, размер в мегабайтах, число сообщений.

```json
[{"name": "vlcgrupo", "size_mb": 69.1, "messages": 67557}, ...]
```

Имя базы совпадает с алиасом чата из `targets.json`. Сейчас баз четыре: `rozmovyvalencia`, `uaitinvalencia`, `ukrainciuvalencii`, `vlcgrupo`.

### `get_schema(database)`

Возвращает `CREATE`-выражения таблиц, индексов и триггеров базы. Служебные таблицы FTS скрыты.

### `query(database, sql, max_rows=100)`

Выполняет один SQL-запрос на чтение в одной базе.

| Параметр | Значение |
|---|---|
| `database` | имя базы без `.db` |
| `sql` | `SELECT` или `WITH ... SELECT` |
| `max_rows` | сколько строк вернуть, от 1 до 500, по умолчанию 100 |

Ответ при успехе:

```json
{"rows": [{"колонка": "значение"}, ...], "truncated": false}
```

`truncated: true` значит, что строк было больше, чем `max_rows`, и хвост отброшен.

Ответ при ошибке:

```json
{"error": "текст ошибки SQLite"}
```

---

## 5. Структура базы

Все базы устроены одинаково.

### Таблица `messages`

| Колонка | Тип | Содержимое |
|---|---|---|
| `id` | INTEGER | номер сообщения в чате, первичный ключ |
| `timestamp` | INTEGER | время в секундах Unix |
| `date_iso` | TEXT | время в UTC, например `2026-10-15T20:32:44+00:00` |
| `message` | TEXT | текст; пустой у сообщений только с медиа |
| `sender_id` | INTEGER | числовой идентификатор автора в Telegram |
| `sender_username` | TEXT | `@username` без собаки; у многих авторов пустой |
| `sender_display_name` | TEXT | отображаемое имя |
| `reply_to_msg_id` | INTEGER | `id` сообщения, на которое это отвечает |
| `reactions_count` | INTEGER | общее число реакций |
| `reactions_detail` | TEXT | разбивка, например `👍 (3), ❤ (1)` |
| `views` | INTEGER | просмотры; заполнено у каналов, в группах пусто |
| `forwards` | INTEGER | пересылки; заполнено у каналов, в группах пусто |
| `permalink` | TEXT | ссылка вида `https://t.me/...` |
| `media_path` | TEXT | путь к скачанному вложению, если есть |
| `is_service` | INTEGER | 1 для служебных сообщений (вступил, закрепил и т. п.) |

Индексы есть по `date_iso`, `sender_username` и `reactions_count`.

На что обратить внимание:

- **Группируйте авторов по `sender_id`.** `sender_username` пуст примерно у 40% сообщений, а `sender_display_name` люди меняют.
- **Время хранится в UTC.** Валенсия живёт по UTC+1 зимой и UTC+2 летом; для местного времени используйте `datetime(timestamp, 'unixepoch', '+1 hour')`.
- **Отсекайте служебные сообщения** условием `is_service = 0`, когда считаете активность.

### Таблица `messages_fts`

Полнотекстовый индекс FTS5 по колонкам `message` и `sender_display_name`. Его `rowid` равен `messages.id`. Подробности в [разделе 8](#8-полнотекстовый-поиск).

### Таблица `metadata`

Пары ключ–значение о состоянии базы:

| Ключ | Значение |
|---|---|
| `last_updated` | время последнего обновления |
| `last_id` | `id` последнего скачанного сообщения |
| `total_messages` | число сообщений |

---

## 6. Как формулировать запросы к Claude

Пишите задачу словами и называйте базу. SQL знать не обязательно.

Поиск по теме:

> Найди в `vlcgrupo` сообщения про аренду квартир за октябрь 2026 и перескажи, какие цены называли.

Статистика:

> Кто самые активные авторы в `uaitinvalencia` за этот год? Покажи топ-15.

Популярное:

> Покажи 10 сообщений с наибольшим числом реакций в `rozmovyvalencia` за последний месяц, со ссылками.

Обсуждение целиком:

> Найди в `ukrainciuvalencii` обсуждение про NIE и покажи всю ветку ответов.

Сравнение чатов:

> В каком из четырёх чатов чаще обсуждают врачей? Сравни по числу сообщений за 2026 год.

Свежесть данных:

> Когда последний раз обновлялись базы на сервере?

Советы:

- **Называйте период.** «За октябрь 2026» вместо «недавно»: запрос получится точнее и быстрее.
- **Просите ссылки**, если хотите открыть сообщения в Telegram: они лежат в `permalink`.
- **Давайте варианты слов.** Индекс не знает словоформ, поэтому «аренда, снять, сдаётся, alquiler» найдёт больше, чем одно слово.
- **Большие выборки просите агрегировать.** Сервер отдаёт не больше 500 строк за запрос, поэтому «посчитай по месяцам» работает лучше, чем «покажи все сообщения».
- **Сравнение чатов идёт отдельными запросами.** Один запрос работает с одной базой, Claude сводит результаты сам.

---

## 7. Примеры SQL

Эти запросы можно попросить выполнить как есть или взять за основу.

Самые активные авторы:

```sql
SELECT sender_id,
       max(sender_display_name) AS name,
       count(*) AS n
FROM messages
WHERE is_service = 0
GROUP BY sender_id
ORDER BY n DESC
LIMIT 20
```

Сообщения по месяцам:

```sql
SELECT substr(date_iso, 1, 7) AS month, count(*) AS n
FROM messages
WHERE is_service = 0 AND date_iso >= '2026-01-01'
GROUP BY month
ORDER BY month
```

Самые популярные сообщения за период:

```sql
SELECT date_iso, sender_display_name, reactions_count, reactions_detail,
       substr(message, 1, 300) AS text, permalink
FROM messages
WHERE date_iso >= '2026-10-01' AND date_iso < '2026-11-01'
ORDER BY reactions_count DESC
LIMIT 10
```

Активность по часам местного времени (зимой):

```sql
SELECT strftime('%H', timestamp, 'unixepoch', '+1 hour') AS hour, count(*) AS n
FROM messages
WHERE is_service = 0
GROUP BY hour
ORDER BY hour
```

Сообщение и все ответы на него, до 20 уровней вглубь:

```sql
WITH RECURSIVE thread(id, depth) AS (
    SELECT 191052, 0
    UNION ALL
    SELECT m.id, t.depth + 1
    FROM messages m JOIN thread t ON m.reply_to_msg_id = t.id
    WHERE t.depth < 20
)
SELECT t.depth, m.date_iso, m.sender_display_name, m.message
FROM thread t JOIN messages m ON m.id = t.id
ORDER BY m.id
```

Сообщения одного автора:

```sql
SELECT date_iso, substr(message, 1, 300) AS text, permalink
FROM messages
WHERE sender_username = 'username'
ORDER BY date_iso DESC
LIMIT 50
```

Когда обновлялась база:

```sql
SELECT key, value FROM metadata
```

---

## 8. Полнотекстовый поиск

Искать по тексту нужно через `messages_fts MATCH`, а не через `LIKE '%слово%'`: `LIKE` перебирает всю таблицу и на больших базах может упереться в таймаут.

Базовый шаблон:

```sql
SELECT m.date_iso, m.sender_display_name, m.message, m.permalink
FROM messages_fts
JOIN messages m ON m.id = messages_fts.rowid
WHERE messages_fts MATCH 'аренда'
ORDER BY m.date_iso DESC
LIMIT 50
```

### Синтаксис выражения в MATCH

| Выражение | Что находит |
|---|---|
| `аренда квартира` | оба слова в одном сообщении |
| `аренда OR alquiler` | любое из слов |
| `аренда NOT продажа` | первое без второго |
| `"снять квартиру"` | точную фразу |
| `аренд*` | слова с таким началом: аренда, аренду, арендовать |
| `message:аренда` | только в тексте сообщения |
| `sender_display_name:Олег` | только в имени автора |
| `NEAR(квартира центр, 5)` | слова не дальше 5 слов друг от друга |

Операторы `OR`, `NOT`, `NEAR` пишутся заглавными буквами.

### Особенности

- **Словоформы не учитываются.** «аренда» не найдёт «аренду». Используйте префикс со звёздочкой: `аренд*`.
- **Регистр не важен.** «Аренда» и «аренда» равнозначны.
- **Спецсимволы ломают запрос.** Дефис, двоеточие, кавычки и скобки внутри слова дают ошибку `fts5: syntax error` или `no such column` (так `e-mail` читается как «`e` без колонки `mail`»). Заключайте такие слова в двойные кавычки: `"e-mail"`.

### Сортировка по релевантности и фрагменты

`ORDER BY rank` ставит наиболее подходящие сообщения первыми, `snippet()` вырезает кусок текста вокруг найденного слова:

```sql
SELECT m.date_iso,
       snippet(messages_fts, 0, '[', ']', '…', 12) AS fragment,
       m.permalink
FROM messages_fts
JOIN messages m ON m.id = messages_fts.rowid
WHERE messages_fts MATCH 'аренд* NOT продаж*'
ORDER BY rank
LIMIT 20
```

Поиск вместе с фильтром по дате:

```sql
SELECT m.date_iso, m.sender_display_name, m.message
FROM messages_fts
JOIN messages m ON m.id = messages_fts.rowid
WHERE messages_fts MATCH 'врач OR médico OR доктор'
  AND m.date_iso >= '2026-01-01'
ORDER BY m.date_iso DESC
LIMIT 100
```

---

## 9. Ограничения и защита

| Ограничение | Значение |
|---|---|
| Строк в ответе | по умолчанию 100, максимум 500 |
| Время выполнения | 30 секунд, затем запрос прерывается |
| Баз в одном запросе | одна; `ATTACH` запрещён |
| Запись | запрещена полностью |

Только чтение обеспечивает сам SQLite, в три слоя:

1. Файл базы открывается в режиме `mode=ro`.
2. На соединении включён `PRAGMA query_only`.
3. Авторизатор разрешает только `SELECT`, чтение колонок, вызовы функций и рекурсивные CTE. `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ATTACH` и любые `PRAGMA` получают ошибку `not authorized`.

Текст запроса при этом не фильтруется, поэтому слова вроде `update` или `delete` в поисковой строке ничего не ломают.

Имя базы проверяется: открыть можно только файл `*.db`, лежащий прямо в `databases/`.

У удалённого сервера дополнительно:

- **Токен обязателен.** Без верного `Authorization: Bearer` любой запрос получает 401. Без заданного токена сервер не запускается.
- **Только HTTPS.** Обращение по HTTP перенаправляется на HTTPS, порт сервера 8766 снаружи закрыт.
- **Проверка заголовка Host.** Принимаются только запросы на `64-227-118-253.sslip.io`.

---

## 10. Проверка без Claude через curl

Удобно, чтобы убедиться, что сервер жив и токен верный.

```bash
URL=https://64-227-118-253.sslip.io/mcp
TOKEN=...   # значение MCP_HTTP_TOKEN
```

Без токена должен вернуться код 401:

```bash
curl -s -o /dev/null -w '%{http_code}\n' "$URL"
```

Список инструментов:

```bash
curl -s "$URL" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Вызов инструмента:

```bash
curl -s "$URL" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"query","arguments":{"database":"vlcgrupo","sql":"SELECT count(*) AS n FROM messages"}}}'
```

Ответ приходит в формате событий: строка `event: message`, затем `data: {...}` с результатом в JSON.

Оба заголовка, `Content-Type` и `Accept`, обязательны: без `Accept` сервер отвечает 406, без `Content-Type` — 400.

---

## 11. Администрирование удалённого сервера

Все команды выполняются на сервере от root:

```bash
ssh -i ~/.ssh/id_ed25519_remote root@64.227.118.253
```

### Что где лежит

| Что | Где |
|---|---|
| Код | `/home/bot/chatgeist/mcp_db_server.py` |
| Сервис | `chatgeist-mcp` (`/etc/systemd/system/chatgeist-mcp.service`) |
| Токен и домен | `/etc/chatgeist-mcp.env` |
| Сайт nginx | `/etc/nginx/sites-available/mcp-chatgeist` |
| Сертификат | `/etc/letsencrypt/live/64-227-118-253.sslip.io/` |
| Порт | `127.0.0.1:8766` |

Исходники файла сервиса и конфига nginx лежат в репозитории в `deploy/`.

### Состояние и логи

```bash
systemctl status chatgeist-mcp
journalctl -u chatgeist-mcp -n 50 --no-pager
journalctl -u chatgeist-mcp -f
```

### Перезапуск

```bash
systemctl restart chatgeist-mcp
```

Нужен после обновления кода (`git pull`) и после правки `/etc/chatgeist-mcp.env`. После обновления баз перезапуск не нужен: сервер открывает файл заново на каждый запрос.

### Смена токена

```bash
NEW=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
sed -i "s|^MCP_HTTP_TOKEN=.*|MCP_HTTP_TOKEN=$NEW|" /etc/chatgeist-mcp.env
systemctl restart chatgeist-mcp
```

Старый токен перестаёт работать сразу. У каждого клиента сервер нужно подключить заново:

```bash
claude mcp remove chatgeist-db-remote
claude mcp add --transport http chatgeist-db-remote https://64-227-118-253.sslip.io/mcp \
  --header "Authorization: Bearer НОВЫЙ_ТОКЕН"
```

Токен должен быть не короче 32 символов, иначе сервис не запустится.

### Сертификат

Продлевается автоматически через `certbot.timer`. Проверить вручную:

```bash
certbot certificates
certbot renew --dry-run --cert-name 64-227-118-253.sslip.io
```

Пробное продление в неинтерактивном режиме выдерживает случайную паузу до нескольких минут, это нормально.

### Отключить удалённый доступ

```bash
systemctl disable --now chatgeist-mcp
rm /etc/nginx/sites-enabled/mcp-chatgeist
nginx -t && systemctl reload nginx
```

Локальный вариант и бот от этого не зависят.

Полная установка с нуля описана в `SERVER_OPS.md`, раздел «MCP-сервер по HTTP».

---

## 12. Решение проблем

| Симптом | Причина и решение |
|---|---|
| `401 unauthorized` | Токен неверный или не передан. Сверьте его с `/etc/chatgeist-mcp.env` и подключите сервер заново. |
| `421 Invalid Host header` | `MCP_PUBLIC_HOST` в env-файле не совпадает с `server_name` в конфиге nginx. |
| `502 Bad Gateway` | Сервис не запущен. Смотрите `systemctl status chatgeist-mcp` и логи. |
| Сервис падает сразу после старта | Не задан `MCP_HTTP_TOKEN` или он короче 32 символов; причина написана в `journalctl`. |
| `claude mcp list` показывает `Failed to connect` | Для удалённого: проверьте curl-ом из [раздела 10](#10-проверка-без-claude-через-curl). Для локального: выполните `uv run --script mcp_db_server.py` в каталоге проекта и посмотрите на ошибку. |
| `База '...' не найдена` | Опечатка в имени. В тексте ошибки перечислены доступные базы. |
| `{"error": "not authorized"}` | Запрос пытается что-то изменить либо использует `ATTACH` или `PRAGMA`. Сервер только читает. |
| `{"error": "Таймаут 30 с"}` | Запрос слишком тяжёлый. Замените `LIKE '%...%'` на `MATCH`, сузьте период по `date_iso`. |
| `fts5: syntax error` или `no such column` при поиске | В выражении `MATCH` есть спецсимвол. Заключите слово в двойные кавычки. |
| `truncated: true` | Результат обрезан по `max_rows`. Увеличьте его до 500, добавьте `LIMIT ... OFFSET` или агрегируйте. |
| Поиск ничего не находит | Индекс не знает словоформ. Используйте префикс (`аренд*`) и синонимы через `OR`. |
| Данные устарели | Локальные базы обновляются только вручную. На сервере проверьте `tail /home/bot/chatgeist/logs/update.log`. |
