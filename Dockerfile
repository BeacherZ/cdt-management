# syntax=docker/dockerfile:1.7

FROM --platform=$BUILDPLATFORM node:22-alpine AS frontend
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --ignore-scripts
COPY web ./
RUN npm run build

# 蓝色玻璃皮肤：第二套完整前端，输出到 ../app/static/glass（base=/glass/）
WORKDIR /src/web-glass
COPY web-glass/package.json web-glass/package-lock.json ./
RUN npm ci --ignore-scripts
COPY web-glass ./
RUN npm run build

# runtime 阶段**不能**写 --platform=$BUILDPLATFORM：那是构建机（amd64）的平台，
# 会在 arm64 构建里塞进 amd64 的 python 镜像，产物标着 arm64 一跑就是
# 「exec failed: Exec format error」。让它跟随 TARGETPLATFORM，arm64 镜像才是真 arm64。
FROM python:3.13-slim AS runtime
ARG VERSION=dev
ARG COMMIT=unknown
ARG BUILT_AT=unknown
# 构建渠道：CI 在 dev 分支传 dev，正式 tag 传空。面板据此显示 dev / v1.8.6
ARG CHANNEL=""

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CDT_DATA_DIR=/data \
    CDT_LISTEN_PORT=8080 \
    CDT_CHANNEL=${CHANNEL} \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY --from=frontend /src/app/static ./app/static
# 流量探针的一键脚本随镜像走，由 /api/v1/probe/install.sh 读出来注入令牌下发。
# 只拷这一个文件，scripts/ 下那一堆开发期测试脚本不进镜像。
COPY scripts/probe-install.sh ./scripts/probe-install.sh
COPY docker-entrypoint.py ./docker-entrypoint.py

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin cdt \
    && mkdir -p /data \
    && chown -R cdt:cdt /data /app

# 故意不写 USER：入口脚本要先以 root 修好 bind mount 目录的属主（宿主机目录通常属于 root），
# 修完立刻 setuid 降权到 10001 再拉起应用。业务进程始终不以 root 运行。
# 想彻底不给容器 root 也可以：docker run --user 10001:10001，脚本会跳过降权那一步。
VOLUME ["/data"]
EXPOSE 8080

LABEL org.opencontainers.image.title="CDT-Management" \
      org.opencontainers.image.description="阿里云 CDT 抢占实例保活与联合换班控制台" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${COMMIT}" \
      org.opencontainers.image.created="${BUILT_AT}" \
      org.opencontainers.image.source="https://github.com/BeacherZ/cdt-management" \
      cn.cdt-management.version="${VERSION}"

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health',timeout=4).status==200 else 1)"]

STOPSIGNAL SIGTERM

ENTRYPOINT ["python", "/app/docker-entrypoint.py"]
