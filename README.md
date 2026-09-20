# VKStoriesBot — Telegram-бот для мониторинга историй ВК и записей TikTok

Бот на **Python 3.11+ / aiogram 3.x** присылает новые **истории ВКонтакте** 📸
и **записи TikTok** 🎵 пользователям Telegram.

**Механика:** при добавлении пользователя присылаются все доступные истории/записи,
далее — только новые (без дубликатов, через SQLite).

## Возможности

- 📸 Мониторинг историй ВК через официальный API (`stories.get`)
- 🎵 Мониторинг записей TikTok через yt-dlp или веб-парсинг (без API-ключа)
- 🎬 Видео (TikTok и истории ВК) отправляются в чат **файлом (медиа)**, а не ссылкой
- ➕ Команды: `/add`, `/remove`, `/list`, `/clear`, `/sync_vk`, `/status`, `/help`
- TikTok: `/add_tiktok`, `/remove_tiktok`, `/list_tiktok`, `/clear_tiktok`, `/sync_tiktok`
- 🎛️ Главное меню с inline-кнопками
- 🗄️ SQLite: пользователи, списки мониторинга, просмотренные истории (БД `database/bot.db`)

## Требования

- Python 3.11+
- Токен Telegram-бота (от [@BotFather](https://t.me/BotFather))
- Токен ВКонтакте с правом `stories` (от [vkhost.github.io](https://vkhost.github.io/));
  история ВК приходит только для тех пользователей, чьи истории доступны токену
  (нужно быть другом/подписчиком). Без токена ВК работает только TikTok-часть.

## Установка и запуск

```bash
cd vk_stories_bot

# 1. Виртуальное окружение
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
.venv\Scripts\activate           # Windows

# 2. Зависимости
pip install -r requirements.txt

# 3. Настройка
cp .env.example .env              # затем вписать токены в .env

# 4. Запуск
python main.py
```

Логи: `logs/bot.log`. Медиа (скачанные TikTok-видео): `database/media/`.

## Запуск на сервере (Linux + systemd)

```
deploy/vk-stories-bot.service → /etc/systemd/system/
```

```bash
sudo cp deploy/vk-stories-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vk-stories-bot
journalctl -u vk-stories-bot -f
```

## Команды

| Команда | Описание |
|---|---|
| `/start` | Главное меню |
| `/add` | Добавить пользователя ВК (ID или ник) |
| `/remove`, `/list`, `/clear` | Управление списком ВК |
| `/sync_vk` | Проверить истории ВК сейчас |
| `/add_tiktok <ник>` | Добавить пользователя TikTok |
| `/remove_tiktok`, `/list_tiktok`, `/clear_tiktok` | Управление списком TikTok |
| `/sync_tiktok` | Проверить TikTok сейчас |
| `/status` | Статус бота и списков |
| `/help` | Справка |
| `/cancel` | Отмена ввода |

## Важные нюансы

- **Права токена ВК**: `stories` обязателен; доступны только истории, разрешённые токену.
- **Rate limit ВК**: реализованы повторы при ошибках 6/9 (`core/vk_client.py`).
- **TikTok**: приоритетно yt-dlp, fallback — HTML-парсинг (`__UNIVERSAL_DATA_FOR_REHYDRATION__`).
  Если TikTok меняет разметку, работает первая стратегия.
- **Лимиты Telegram**: видео до 45 МБ (больше — отправляется текстом со ссылкой на пост); фото-посты (carousel) отправляются группой до 10 фото.
- **Отправка видео (TikTok, истории ВК)**: бот скачивает медиа и шлёт его файлом через `send_video`, а не ссылкой.
  Если скачивание не удалось (например, у фото-слайдшоу TikTok нет видео-потока) — приходит сообщение со ссылкой на пост.
- **ffmpeg**: рекомендуется для TikTok — используется для склейки видео+аудио в mp4 (`merge_output_format=mp4`), когда TikTok отдаёт потоки раздельно. Без ffmpeg yt-dlp выберет цельный mp4 или формат без звука.

## Структура

```
vk_stories_bot/
├── main.py               # точка входа
├── bot/                  # aiogram: handlers, keyboards, states
├── core/                 # config, database, vk_client, tiktok_client, monitor, media_downloader
├── utils/                # logger, helpers, encoding
├── deploy/               # systemd-юнит
├── .env.example
└── requirements.txt
```