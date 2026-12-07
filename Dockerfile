FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    JM_DOWNLOAD_DIR=/app/downloads \
    JM_OUTPUT_DIR=/app/downloads/output \
    KMOE_OUTPUT_DIR=/app/downloads/output \
    ZLIB_OUTPUT_DIR=/app/downloads/output/zlib \
    IDLE_TIMEOUT_MINUTES=5

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
RUN mkdir -p /app/downloads/output /app/downloads/output/zlib /app/downloads/images /app/downloads/work

EXPOSE 8000

# 常驻的是只依赖标准库的轻量守护进程，空闲时自动停掉后端省内存
CMD ["python", "-m", "app.supervisor"]
