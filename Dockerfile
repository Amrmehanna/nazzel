FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && chmod -R a+w /usr/local/lib/python3.12/site-packages /usr/local/bin
COPY app.py .
COPY static ./static
ENV NAZZEL_DOWNLOAD_DIR=/tmp/nazzel
EXPOSE 8000
# Platforms change often: yt-dlp is upgraded on every container start.
CMD pip install -q -U yt-dlp >/dev/null 2>&1; exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips '*'
