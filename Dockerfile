FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY announcer.py render_cards.py render_png.py /app/
RUN useradd --system --uid 10001 --home-dir /nonexistent announcer \
    && mkdir -p /state /generated \
    && chown announcer:announcer /state /generated
USER announcer
CMD ["python", "/app/announcer.py", "serve"]
