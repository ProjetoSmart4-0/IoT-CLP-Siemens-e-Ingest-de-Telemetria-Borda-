# iot-service (Grupo 1) — imagem usada no Render
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py broker.py ./
COPY painel-teste ./painel-teste
RUN useradd -m appuser
USER appuser
# O Render injeta a variável PORT. --no-access-log: o app já registra cada chamada, sem o token do WebSocket.
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --workers 1 --no-access-log
