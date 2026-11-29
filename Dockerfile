FROM python:3.12-slim-bookworm

ARG INSTALL_WHISPER=0
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright DENO_INSTALL=/usr/local
WORKDIR /app

# ffmpeg for the montage, fonts for captions and labels, Xvfb for a visible
# browser when BROWSER_HEADFUL=1, Deno for yt-dlp's YouTube player code.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg fonts-inter fonts-dejavu-core xvfb xauth curl ca-certificates unzip git \
    && arch="$(uname -m)" \
    && case "$arch" in x86_64) d=x86_64-unknown-linux-gnu ;; aarch64) d=aarch64-unknown-linux-gnu ;; *) d="" ;; esac \
    && if [ -n "$d" ]; then curl -fsSL -o /tmp/deno.zip "https://github.com/denoland/deno/releases/latest/download/deno-$d.zip" \
         && unzip -q /tmp/deno.zip -d /usr/local/bin && rm /tmp/deno.zip; fi \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && if [ "$INSTALL_WHISPER" = "1" ]; then pip install "faster-whisper>=1.0"; fi \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R o+rx /ms-playwright

COPY app ./app
COPY web ./web
COPY VERSION CHANGELOG.md CHANGELOG.en.md ./
COPY deploy/entrypoint.sh /entrypoint.sh

RUN useradd --uid 10001 --user-group --create-home app \
 && mkdir -p /app/data && chown app:app /app/data \
 && chmod 755 /entrypoint.sh

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", \
     "--forwarded-allow-ips", "127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7"]
