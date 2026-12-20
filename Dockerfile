FROM python:3.11-slim

# ffmpeg — для аудио (mp3), склейки потоков и вырезки фрагментов
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY video_bot.py .

CMD ["python3", "/app/video_bot.py"]
