FROM python:3.10-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 APP_ENV=production HOST=0.0.0.0 PORT=8000
WORKDIR /app
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir -r requirements.lock
COPY main.py server.py settings.py ./
COPY models/ ./models/
COPY services/ ./services/
COPY config/ ./config/
COPY templates/ ./templates/
USER 10001:10001
EXPOSE 8000
CMD ["python", "server.py"]
