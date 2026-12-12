FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir -U "yt-dlp[default]"

WORKDIR /app
COPY server.py /app/server.py

ENV PORT=7860
ENV DOWNLOAD_DIR=/tmp/downloads
EXPOSE 7860

CMD ["python", "server.py", "--host", "0.0.0.0"]
