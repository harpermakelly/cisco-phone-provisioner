FROM python:3.13-alpine
WORKDIR /srv
COPY . .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME ["/data", "/tftpboot"]
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO /dev/null "http://127.0.0.1:${UI_PORT:-8042}/healthz" || exit 1
CMD ["python3", "-m", "app.server"]
