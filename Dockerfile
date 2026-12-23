# Stage 1: generate the 30s Left (440Hz) -> Right (660Hz) -> Both (523Hz) stereo MP3
FROM alpine:3.21 AS audio

RUN apk add --no-cache ffmpeg \
    && mkdir -p /audio \
    && ffmpeg -hide_banner -loglevel error \
      -f lavfi -i "sine=frequency=440:duration=10" \
      -f lavfi -i "sine=frequency=660:duration=10" \
      -f lavfi -i "sine=frequency=523:duration=10" \
      -filter_complex "[0:a]pan=stereo|c0=c0|c1=0*c0[L];[1:a]pan=stereo|c0=0*c0|c1=c0[R];[2:a]pan=stereo|c0=c0|c1=c0[B];[L][R][B]concat=n=3:v=0:a=1[out]" \
      -map "[out]" -c:a libmp3lame -b:a 128k -ar 44100 /audio/test.mp3

# Stage 2: minimal zero-dependency Python runtime
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    BIND_HOST=0.0.0.0 \
    PORT=8080 \
    AUDIO_FILE=/app/audio/test.mp3

WORKDIR /app

COPY server.py ./
COPY --from=audio /audio/test.mp3 /app/audio/test.mp3

RUN adduser -D -u 1000 appuser && chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"

CMD ["python3", "-u", "server.py"]
