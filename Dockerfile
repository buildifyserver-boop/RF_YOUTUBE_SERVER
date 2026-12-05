FROM python:3.11-slim

# ffmpeg is required by yt-dlp to merge separate video+audio streams.
# curl + unzip are only needed to install Deno below.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl unzip \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp now needs an external JS runtime to solve YouTube's signature/anti-bot
# challenge (since yt-dlp 2025.11.12) - without this, extraction fails with
# "Failed to extract any player response" or similar. Deno is yt-dlp's
# recommended / default-enabled runtime.
RUN curl -fsSL https://deno.land/install.sh | sh
ENV DENO_INSTALL="/root/.deno"
ENV PATH="${DENO_INSTALL}/bin:${PATH}"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Render injects $PORT at runtime
ENV PORT=8000
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT}"]
