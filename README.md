# Spotbot

Spotbot позволяет автоматизировать скачивание музыки для связки `Navidrome`+`Teldrive` через `spotdl`. Spotify API ключ не обязателен: без него и прямые Spotify-ссылки, и текстовый поиск работают через анонимный доступ веб-плеера Spotify.

Основной сценарий:

1. В Telegram отправляется Spotify-ссылка или текстовый запрос.
2. Для текста бот показывает найденные альбомы, треки или плейлисты и ждет выбора.
3. Бот скачивает выбранное через `spotdl`, сохраняя треки отдельными файлами.
4. Готовая папка копируется в Teldrive через `rclone copy`.
5. Бот вызывает Quick Scan в Navidrome через Subsonic API.

YouTube-ссылки остаются запасным режимом через `yt-dlp`, в первую очередь для одиночных видео.

## Настройка

Установи Python-зависимости бота:

```bash
pip install -r requirements.txt
```

На сервере также должны быть доступны CLI-команды:

```bash
spotdl
yt-dlp
rclone
ffmpeg
```

Скопируй `.env.example` в свой env-файл для systemd или другого раннера и заполни значения. Минимально нужны:

```env
BOT_TOKEN=...
ALLOWED_USER_IDS=123456789
RCLONE_REMOTE=teldrive:Music
NAVIDROME_URL=http://127.0.0.1:4533
NAVIDROME_USER=...
NAVIDROME_PASSWORD=...
```

`ALLOWED_USER_IDS` принимает несколько Telegram ID через запятую.
`SPOTIFY_CLIENT_ID` и `SPOTIFY_CLIENT_SECRET` необязательны: если они заданы, текстовый поиск идет через официальный Spotify API, если нет — через `spotapi`, ту же библиотеку, которой `spotdl` открывает ссылки.

## Запуск на сервере

Бот читает настройки из переменных окружения:

```bash
python bot.py
```

Для systemd удобно использовать `EnvironmentFile=/path/to/spotbot.env`.

## Запуск в Docker

Если бот запускается в той же Docker network, что `teldrive`, `rclone-mount` и `navidrome`, используй `docker-compose.yml`.

Перед запуском нужны:

- файл `.env` рядом с `docker-compose.yml`;
- уже существующая Docker network `proxy-net` (или поменяй имя сети в `docker-compose.yml` на свое);
- конфиг rclone с remote для Teldrive в `~/.config/rclone` — он монтируется в контейнер только для чтения.

Запуск:

```bash
docker compose up -d
```

При первом запуске образ соберется сам из `Dockerfile`. После обновления кода пересобери его:

```bash
docker compose up -d --build
```

Контейнеру обычно хватает **1.5G RAM** с запасом; в простое бот ~100–200M, на альбоме пик часто 0.8–1.5G.

В `.env` для такого режима обычно нужны адреса контейнеров:

```env
NAVIDROME_URL=http://navidrome:4533
RCLONE_RC_ADDR=http://rclone-mount:5572
RCLONE_REFRESH_DIR=Music
```

В `rclone.conf`, который монтируется в контейнер бота, remote `teldrive` тоже должен указывать на Docker DNS имя сервиса, например `http://teldrive:8080`, а не на `127.0.0.1`.

## Поведение

Бот позволяет скачивать по отдельности треки, целиком альбомы либо плейлисты. В случае с плейлистами в Navidrome они импортируются в виде треков, пока что функционал полного переноса плейлистов именно как плейлистов не реализован.

Перед скачиванием Spotify-ссылки бот сверяет список треков с тем, что уже лежит в Teldrive:

- все треки на месте — скачивание пропускается;
- есть часть — качаются только недостающие;
- ничего нет — обычное полное скачивание.

Если `spotdl` упал посреди альбома, уже скачанные треки все равно загружаются в Teldrive, а повторная отправка той же ссылки докачает остальное.

Сверка отключается, если `SPOTDL_OUTPUT_TEMPLATE` использует переменные кроме `{artist}`, `{artists}`, `{album}`, `{title}`, `{track-number}`, `{output-ext}` или в `SPOTDL_EXTRA_ARGS` есть `--output` / `--restrict`.

## Полезные переменные

- `SPOTDL_OUTPUT_TEMPLATE` управляет структурой файлов. По умолчанию:

```text
{artist}/{album}/{track-number} - {title}.{output-ext}
```

- `RCLONE_REMOTE` указывает, куда копировать музыку, например `teldrive:Music`.
- `KEEP_WORKDIR=1` оставляет временную папку после задачи для отладки.
- `MAX_CONCURRENT_JOBS=1` ограничивает одновременные импорты, чтобы не забить сервер.
- `SPOTDL_EXTRA_ARGS=--threads 1` снижает пик ОЗУ на слабых VPS (каждый поток тянет yt-dlp/ffmpeg).
- `DEFAULT_SEARCH_KIND=album` делает обычный текст альбомным поиском. Можно поменять на `track` или `playlist`.
- `SPOTIFY_MARKET=US` опционально ограничивает результаты Spotify Search конкретным рынком. Работает только с API ключом.

## Если перестал работать поиск без ключа

Анонимный доступ неофициальный, и Spotify может его изменить. Скачивание по ссылкам в `spotdl` держится на нем же, поэтому обычно ломается и то и другое. Помогает обновление `spotapi` и `spotdl`. В Docker для этого нужна сборка без кэша, обычный `--build` может оставить старые версии:

```bash
docker compose build --no-cache
docker compose up -d
```

## Если Navidrome не видит новые файлы

Если бот загружает музыку через `rclone copy` прямо в Teldrive, а Navidrome смотрит на отдельный `rclone mount`, mount может держать старый кэш списка папок. В Web GUI Teldrive файлы уже есть, но в примонтированной папке они появятся позже или после сброса кэша.

Запускай контейнер/процесс `rclone mount` с Remote Control:

```bash
rclone mount teldrive: /mnt/teldrive --rc --rc-addr :5572 --rc-user spotbot --rc-pass change-me
```

Затем добавь боту:

```env
RCLONE_RC_ADDR=http://rclone-mount:5572
RCLONE_RC_USER=spotbot
RCLONE_RC_PASS=change-me
RCLONE_REFRESH_DIR=Music
RCLONE_REFRESH_RECURSIVE=1
```

`RCLONE_REFRESH_DIR` считается от корня mount: для `rclone mount teldrive: ...` это `Music`, а если смонтирован сразу `teldrive:Music`, оставь переменную пустой.

Если обновить кэш не получилось, бот все равно запросит скан и напишет об этом в итоговом сообщении.

`RCLONE_RC_ADDR` должен быть адресом rclone mount из окружения бота. Если оба контейнера в одной Docker network, это обычно имя сервиса, например `http://rclone-mount:5572`.
