FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./
COPY core/ ./core/
COPY adapters/ ./adapters/
COPY plugins/ ./plugins/

# 容器以非 root 运行时，源码目录必须全局可读+可遍历（含子包）
RUN chmod -R a+rX /app/core /app/adapters /app/plugins /app/main.py \
    && mkdir -p /app/data /app/config

# config.yaml、data/ 与外部凭据通过挂载传入，不进镜像
ENTRYPOINT ["python", "/app/main.py"]
CMD ["--config", "/app/config/config.yaml", "--once"]
