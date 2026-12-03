# TODO

Список известных багов, дефектов и архитектурных задач перед добавлением пользовательского интерфейса (GUI / TUI / Web).

## Баги и дефекты (высокий приоритет)

- [x] **#1. `pause()` / `resume()` / `cancel()` после завершения передачи `aria2`** (`music_download/queue.py`)
  - `Aria2Engine.download()` удаляет GID из `aria2` (`removeDownloadResult`) сразу после скачивания аудио, но во время загрузки обложки/текста и записи тегов `job.state` остаётся `RUNNING`, а `job.gid` хранит старый GID. Вызов `pause`/`cancel` в этот момент отправляет RPC к удалённому GID и падает с `Aria2Error`.
  - Решение: отслеживать активную передачу по статусу `job.progress.status not in {"complete", "error", "removed"}` и не отправлять RPC-команды после её завершения (при сохранении `job.gid` для инспекции).

- [x] **#2. Ошибка загрузки обложки или текста песни срывает скачивание трека** (`music_download/service.py`)
  - В `DownloadService._fetch_metadata()` ошибки `YandexMusicError` / `OSError` при получении обложки или текста не перехватываются, из-за чего уже скачанный MP3 удаляется и задание падает.
  - Решение: независимо перехватывать `(YandexMusicError, OSError)` для обложки и текста, логировать `WARNING` без тела ответа API и продолжать запись тегов без отсутствующего метаданных-поля; проверять `check_cancelled` между этапами.

- [x] **#3. Несогласованность идентичности файла: `select_target_path()` игнорирует `album_id`** (`music_download/paths.py`)
  - `LibraryIndex` различает файлы по паре `(track_id, album_id)`, а `select_target_path()` проверяет только `read_track_id(target)`. Из-за этого другое издание того же трека пропускается (или перезаписывает чужое издание при `--overwrite`).
  - Решение: проверять пару `(track_id, album_id)` через `read_track_source()`, при коллизии использовать суффиксы `[track_id]` и `[track_id-album_id]`.

- [x] **#4. Потеря `album_id` в плейлистах и N+1 HTTP-запросов в `resolve_playlist()`** (`music_download/providers/yandex.py`, `downloader_app/application.py`)
  - `PlaylistEntry` не сохраняет `TrackShort.album_id`, и `populate_queue()` передаёт `source.album_id` (`None` для плейлистов), теряя выбранное издание трека.
  - При `item.track is None` треки догружаются по одному (`self.track(item.track_id)`), вместо пакетного `client.tracks(batch)`.
  - Решение: добавить `album_id` в `PlaylistEntry`, учитывать его в `populate_queue()` (с изоляцией `ValueError` по отдельной записи) и загружать недостающие треки плейлиста батчами по 100 ID за один `POST /tracks` с fallback на поштучную загрузку при `BadRequestError`.

- [x] **#5. Отсутствие проверки `track.available` для отдельных треков в альбомах** (`music_download/providers/yandex.py`)
  - В `resolve_source()` для альбомов не проверяется `track.available` у каждого трека (в отличие от плейлистов), из-за чего недоступные треки попадают в очередь и падают позже с ошибкой API.
  - Решение: проверять треки альбома через `_require_available()` в `resolve_source()` и возвращать `PlaylistEntry(..., error=ResourceError(..., "недоступен"))`.

- [x] **#6. Дублирование ID3-фреймов `WOAF` и `USLT` при записи тегов** (`music_download/tags.py`)
  - В `_write_mp3()` очищается только `APIC`, но не `WOAF` и `USLT`. Если исходный MP3 уже содержит эти фреймы с другим URL/языком, `mutagen` добавит дубликаты, и `read_track_source()` прочитает первый (старый) `WOAF`.
  - Решение: вызывать `audio.tags.delall("WOAF")` и `audio.tags.delall("USLT")` перед добавлением.

- [x] **#7. Падение `select_target_path()` на повреждённых MP3, каталогах и симлинках** (`music_download/paths.py`)
  - `read_track_id()` ловит только `ID3NoHeaderError`; при повреждённом MP3 (`MutagenError`) или каталоге с тем же именем (`IsADirectoryError`) загрузка падает вместо подбора суффикса `[ID]`.
  - Решение: безопасно проверять тип пути (обычный файл, не симлинк/каталог) и перехватывать `(OSError, MutagenError)` при чтении тегов, трактуя такой путь как занятый чужим объектом.

- [ ] **#8. (Отложено — не трогаем сейчас) Аварийное закрытие `aria2` в `finally` останавливает всю оставшуюся очередь** (`music_download/engine.py`, `music_download/queue.py`)
  - При `Aria2Error` во время cleanup незавершённой передачи `Aria2Engine.download()` вызывает `self.close()`, после чего остальные задания очереди падают, так как движок не перезапускается.

## Дефекты среднего приоритета и UX

- [x] **#9. `describe_error()` скрывает санитизированные тексты ошибок и отбрасывается `errorCode` aria2** (`downloader_app/output.py`, `music_download/engine.py`)
  - `Aria2Error` теперь выводит свой санитизированный текст в `describe_error()`, а `errorCode` из `tellStatus` сохраняется в `DownloadProgress.error_code` / `Aria2Error.error_code` и логируется (произвольные `ValueError`/`OSError` по-прежнему скрыты ради безопасности, `stderr=DEVNULL` оставлен для защиты от deadlock буфера).
- [x] **#10. Несогласованность `version` трека/альбома в путях и тегах** (`music_download/paths.py`, `music_download/tags.py`)
  - В тегах используется `full_title()` (с `(version)`), а в шаблонах путей — голые `track.title` / `album.title`.
- [x] **#11. Хранение токена в `./.env` (текущий рабочий каталог) и накопление дубликатов** (`downloader_app/main.py`, `downloader_app/auth.py`)
  - Перенесено хранение токена в пользовательский каталог конфигурации (`~/.config/yamget/.env` / XDG с fallback на чтение `./.env`), запись сделана атомарной с обновлением строки без дубликатов (`0600`), добавлена подсказка при `UnauthorizedError` (поддержка системного keyring остаётся опциональным улучшением под UI).
- [x] **#12. Мелкие дефекты**
  - [x] Привести `Source.from_url()` к единообразию (`playlist | playlists` для трека в плейлисте пользователя) и уточнить эвристику `playlist_key` (`"-" in value` в `Source.parse()`).
  - [x] Убирать пустые вновь созданные каталоги после отмены или ошибки загрузки/переноса.
  - [x] Добавить понятную `RelocationError` на файловых системах без поддержки hard links (FAT32 / exFAT / SMB / FUSE).
  - [x] Убрать потерянный pre-logging `debug`-лог в `arguments.py` и логировать параметры после `configure_logging()`.
  - [x] Починить 3 ошибки сортировки импортов Ruff (`I001`) в `tests/test_engine.py`, `tests/test_engine_integration.py`, `tests/test_yandex_provider.py`.

## Архитектурные задачи перед добавлением интерфейса (UI)

- [ ] **Потокобезопасность ядра** (`queue.py`, `engine.py`, `index.py`)
  - Добавить синхронизацию (`threading.Lock`) в `DownloadQueue` и `Aria2Engine`, решить ограничение `sqlite3.connect(":memory:")` (`check_same_thread=True`) для работы из фонового потока UI.
- [ ] **Событийная модель и наблюдаемость прогресса** (`queue.py`, `service.py`, `index.py`)
  - Ввести события/подписку (`JobAdded`, `JobStateChanged`, `JobProgress`, `JobCompleted`, `ScanProgress`) и разделить этапы задания (`RESOLVING`, `DOWNLOADING`, `TAGGING`, `RELOCATING`).
- [ ] **Долгоживущий контроллер очереди** (`queue.py`, `engine.py`)
  - Не гасить `aria2c` и воркер при каждом опустошении очереди; добавить `retry(job)`, `remove(job)`, `pause_all()`, `cancel_all()`, очистку истории; при переходе к параллельным загрузкам защитить `select_target_path()` от TOCTOU-гонки.
- [ ] **Персистентный инкрементальный индекс библиотеки** (`index.py`, `service.py`)
  - Заменить одноразовый `:memory:`-индекс на персистентную SQLite-базу с инкрементальным пересканированием по `(size, modified_ns)` и возможностью смены каталога загрузки в UI.
- [ ] **Единый прикладной слой и авторизация без привязки к CLI** (`downloader_app/auth.py`, `downloader_app/application.py`)
  - Вынести OAuth Device Flow (через callback/события с поддержкой отмены), настройки и иерархию доменных ошибок с кодами/причинами из `downloader_app` в общий слой, переиспользуемый CLI и UI.
- [x] **Консолидация сетевых вызовов API в `YandexProvider` (Вариант A)** (`providers/yandex.py`, `service.py`, `formats.py`)
  - Перенесены `get_download_info`, `get_direct_link`, `download_cover`, `fetch_lyrics` в `YandexProvider`, `DownloadService.provider` задействован, `select_download_info()` стала чистой функцией.
- [ ] **Расширение `YandexProvider` для UI** (`providers/yandex.py`)
  - Добавить метаданные альбомов/плейлистов (для предпросмотра в UI), поиск и «Мне нравится».

## Прочие запланированные улучшения

- [ ] Поддержка загрузки и индексирования `FLAC` и `M4A` (`music_download/formats.py`, `music_download/service.py`, `music_download/index.py`, `music_download/tags.py`).
- [ ] Заменить `track_url()` в `music_download/tags.py` методом `yandex_music`, когда библиотека начнёт возвращать ссылку на страницу трека с учётом выбранного альбома.
