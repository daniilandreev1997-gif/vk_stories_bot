# ── stage 1: builder ──────────────────────────────────────────────
FROM python:3.11-slim AS builder

# Системные пакеты для сборки (yt-dlp и зависимостей)
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc \
        git \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# Копируем только requirements.txt для кэширования слоя
COPY requirements.txt .

# Обновляем pip и устанавливаем зависимости в /install
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
 && pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── stage 2: runtime ─────────────────────────────────────────────
FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.title="VK Stories Bot"
LABEL org.opencontainers.image.description="Telegram-бот для мониторинга историй ВК и записей TikTok"
LABEL org.opencontainers.image.source="https://github.com/daniilandreev1997-gif/vk_stories_bot"
LABEL org.opencontainers.image.licenses="MIT"

# ffmpeg нужен yt-dlp для склейки video+audio в mp4
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
        tini \
        procps \
    && rm -rf /var/lib/apt/lists/*

# Копируем установленные Python-пакеты из builder
COPY --from=builder /install /usr/local

# Non-root пользователь
RUN groupadd -r vkbot && useradd -r -g vkbot -d /app -s /sbin/nologin vkbot

# Bothost may bind-mount its checkout over /app at runtime.
WORKDIR /opt/vk-stories-bot
ENV DATA_DIR=/app/data PYTHONDONTWRITEBYTECODE=1

# Копируем исходный код проекта
COPY main.py .
COPY bot/ ./bot/
COPY core/ ./core/
COPY utils/ ./utils/

# Создаём директории для данных и логов
RUN mkdir -p /app/data \
 && chown vkbot:vkbot /app/data

USER vkbot
RUN python -c "import main"

# Тома: БД, медиа, логи
VOLUME ["/app/data"]

# Healthcheck: проверяем наличие процесса python
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD pgrep -f '[p]ython.*main[.]py' > /dev/null 2>&1 || exit 1

# tini — корректная обработка SIGTERM/SIGINT (graceful shutdown)
ENTRYPOINT ["tini", "--"]

CMD ["python", "-u", "/opt/vk-stories-bot/main.py"]
