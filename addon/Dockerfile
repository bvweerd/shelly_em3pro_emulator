FROM python:3.15-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt

COPY src/ ./src/
COPY addon/run.sh /run.sh
RUN chmod +x /run.sh

HEALTHCHECK --interval=30s --timeout=20s --start-period=30s --retries=3 \
  CMD python3 -m src.health || exit 1

CMD ["/run.sh"]
