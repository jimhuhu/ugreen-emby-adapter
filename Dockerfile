FROM python:3.11-alpine

LABEL org.opencontainers.image.title="ugreen-emby-adapter" \
      org.opencontainers.image.description="Emby compatibility adapter for UGREEN Video Center (Symedia / MoviePilot)" \
      org.opencontainers.image.version="1.0.0"

WORKDIR /opt/ugreen-emby-adapter
COPY ugreen-emby-adapter.py /opt/ugreen-emby-adapter/ugreen-emby-adapter.py

# 数据目录 /data：配置与日志（挂卷）。空目录首次启动会自动进入 /setup 引导模式。
ENV UGREEN_EMBY_ADAPTER_CONFIG=/data/ugreen-emby-adapter.json \
    UGREEN_EMBY_ADAPTER_LOG=/data/logs/ugreen-emby-adapter.log \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8097

ENTRYPOINT ["python3", "/opt/ugreen-emby-adapter/ugreen-emby-adapter.py"]
