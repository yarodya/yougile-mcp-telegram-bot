# Хранение и эксплуатация

PUBLIC_INTAKE=true открывает личный чат всем пользователям; false включает ALLOWED_TELEGRAM_IDS.
/health остаётся административной командой. /status и подтверждения ограничены владельцем обращения.
Профили и обращения хранятся в SQLite /data/journal.sqlite3, на постоянном томе bot-data.
Для одного процесса SQLite достаточно; PostgreSQL нужен при переходе к нескольким репликам.
Существующая база обновляется без удаления обращений. Профили заполняются при следующем сообщении.
Резервную копию работающей базы делайте через sqlite3.Connection.backup(), а не копированием одного файла без WAL.
При восстановлении остановите бот, восстановите базу вместе с каталогом вложений и запустите снова.

## Изображения

Фото и документы image/* до 10 МБ сохраняются в /data/images; уменьшенные JPEG — в базе.
До 10 изображений на обращение. Модель получает изображения и исходный текст.
Отправьте фото с подписью или сначала фото, затем описание. Фото без текста остаётся в ожидании контекста после перезапуска.
После созданной задачи фото можно подтвердить как дополнение к последней задаче; перед записью показывается ссылка назначения.
Файлы передаются в чат YouGile с пометкой «Проявление проблемы», описание существующей задачи не перезаписывается.
Оригинал остаётся в базе файлов бота, в YouGile отправляется уменьшенная копия в пределах inline-лимита MCP.
Если создание карточки удалось, а отправка файла завершилась неоднозначно, бот сохраняет ссылку и uncertain; автоматического повторного создания нет.

## Конвенции без релиза бота

На сервере нужен отдельный clone npvpn/telegram_bot с read-only deploy key и доступом к origin.
Не используйте рабочий checkout разработчика. Обновлятор делает fetch, не переключает ветку и не меняет файлы clone.

Первичная публикация (из каталога mcp-yougile):

```sh
uv run --frozen python -m yougile_bot.context_sync /srv/telegram-bot-context /srv/yougile-context
```

В .env бота:

```dotenv
EXTERNAL_DOCS_HOST=/srv/yougile-context
RULES_ROOT=/context/current
RULES_ENTRY=.claude/skills/task-writing/SKILL.md
```

Монтируется родительский каталог, поэтому атомарная замена симлинка current видна уже работающему контейнеру.
Каждое планирование фиксирует снимок, bridge читает тот же снимок; изменение правил во время подготовки отклоняет предложение.
Старые снимки не удаляются автоматически: активные запросы могут ещё читать их. REVISION содержит git SHA и хеш правил.
При отсутствующей зависимости Markdown новая версия не публикуется, предыдущая продолжает работать.

В GitHub repository variables задайте CONTEXT_SOURCE_DIR и CONTEXT_PUBLISH_DIR этими путями.
Workflow «Refresh task-writing conventions» обновляет их каждые 15 минут и запускается вручную независимо от релиза бота.
Нужен runner с labels self-hosted, yougile-bot; расписание GitHub может задерживаться.
Первое подключение нового mount требует пересоздания контейнера через ./refresh.sh; последующие обновления правил — без перезапуска.
Сбой виден красным workflow; проверка текущей версии: cat /srv/yougile-context/current/REVISION.
Откат — повторная публикация с --ref <commit SHA> (fetch origin SHA требует поддержки со стороны origin).
После настройки выполните /health и пробное обращение без подтверждения записи.

### Обновление через systemd без GitHub runner

Альтернатива GitHub workflow: `deploy/yougile-context.service` и `.timer`.
В `/etc/yougile-context.env` задайте `PYTHONPATH=/absolute/path/to/yougile-mcp-telegram-bot/src`,
`CONTEXT_SOURCE_DIR=/srv/telegram-bot-context` и `CONTEXT_PUBLISH_DIR=/srv/yougile-context`.
Используется системный Python 3.12+; обновлятор не требует установки Python-зависимостей бота.
Установите unit-файлы в `/etc/systemd/system/`, выполните `systemctl daemon-reload`,
`systemctl start yougile-context.service`, затем `systemctl enable --now yougile-context.timer`.
Настраивайте один механизм расписания. Статус: `systemctl status yougile-context.timer`;
ошибки: `journalctl -u yougile-context.service`.
Источник должен иметь постоянный read-only доступ к origin под пользователем service.
GitHub push для ручного деплоя не обязателен: feature-ветку можно доставить через git bundle,
сохранив SHA коммитов. Перед заменой контейнера сохраните прежний образ и backup SQLite.
