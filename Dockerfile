FROM python:3.12-slim
ENV TZ=Europe/Vienna STATE_FILE=/data/state.json PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY staatsoper_watcher.py .
VOLUME /data
CMD ["sh", "-c", "while true; do python staatsoper_watcher.py; sleep 60; done"]
