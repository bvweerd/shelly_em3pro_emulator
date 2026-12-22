FROM python:3.15-slim

# Build arguments for versioning
ARG VERSION=dev
ARG BUILD_DATE
ARG VCS_REF

# OCI Image labels
LABEL org.opencontainers.image.title="Shelly Pro 3EM Emulator"
LABEL org.opencontainers.image.description="Shelly Pro 3EM Emulator for Marstek storage systems"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.created="${BUILD_DATE}"
LABEL org.opencontainers.image.revision="${VCS_REF}"
LABEL org.opencontainers.image.source="https://github.com/bvweerd/shelly_em3pro_emulator"
LABEL org.opencontainers.image.licenses="MIT"

# Set working directory
WORKDIR /app

# Copy requirements first for better caching
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt

# Copy application code
COPY src/ ./src/

# Create config directory (user mounts their config here)
RUN mkdir -p /app/config

# Run without root. The ports below 1024 need this capability; do not combine it
# with no-new-privileges, which makes the kernel ignore it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libcap2-bin \
    && setcap cap_net_bind_service=+ep "$(readlink -f "$(command -v python3)")" \
    && apt-get purge -y --auto-remove libcap2-bin \
    && rm -rf /var/lib/apt/lists/*
USER 1000:1000

# Expose ports
# Modbus TCP
EXPOSE 502
# UDP JSON-RPC (old and new firmware)
EXPOSE 1010/udp
EXPOSE 2220/udp
EXPOSE 22222/udp
# HTTP API
EXPOSE 80

# Environment variables
ENV PYTHONUNBUFFERED=1
ENV CONFIG_PATH=/app/config/config.yaml
ENV VERSION=${VERSION}

# Health check - verifies that every enabled server responds
HEALTHCHECK --interval=30s --timeout=20s --start-period=30s --retries=3 \
    CMD python -m src.health

# Run the emulator
CMD ["python", "-m", "src.main"]
