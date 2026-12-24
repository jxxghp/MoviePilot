# Lite 仅发布标准 CPython，固定两种架构共用的镜像索引。
ARG PYTHON_BASE=python:3.14.7-alpine3.24@sha256:9e9fde4d32eedce0b661d9ab91e826b62dddf28e928c230ec55f1866cac66b01
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM ${PYTHON_BASE} AS base

# 构建工具仅用于生成运行环境，不在启动时安装系统包。
FROM base AS prepare_venv
RUN apk add --no-cache build-base linux-headers libffi-dev openssl-dev
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /input
COPY pyproject.toml uv.lock ./
ENV VENV_PATH=/opt/venv UV_NO_MANAGED_PYTHON=1 UV_LINK_MODE=copy UV_NO_CACHE=1
RUN python3 -m venv --without-pip ${VENV_PATH} \
    && UV_PROJECT_ENVIRONMENT=${VENV_PATH} uv sync --locked --no-default-groups --group runtime-standard --no-install-project \
    && find /opt/venv -type f \( -name '*.so' -o -name '*.so.*' \) -exec strip --strip-unneeded {} + \
    && site_packages="$(${VENV_PATH}/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
    && echo '/app/' > "${site_packages}/app.pth" \
    && chmod -R a+rX /opt/venv
COPY app/doctor/dependencies.py /checks/dependencies.py
RUN /opt/venv/bin/python -B /checks/dependencies.py --full

# 旧数据库的还原需要 16 版客户端；仅保留两组备份命令。
FROM base AS prepare_postgres
RUN apk add --no-cache postgresql16-client postgresql18-client \
    && for major in 16 18; do \
        dest="/tools/usr/lib/postgresql/$major/bin"; mkdir -p "$dest"; \
        cp /usr/libexec/postgresql$major/pg_dump /usr/libexec/postgresql$major/pg_restore "$dest/" || exit 1; \
    done

FROM base AS prepare_package
ENV LANG=C.UTF-8 TZ=Asia/Shanghai HOME=/moviepilot CONFIG_DIR=/config TERM=xterm \
    PUID=0 PGID=0 UMASK=000 PYTHON_THREAD_INHERIT_CONTEXT=0 PYTHONDONTWRITEBYTECODE=1 \
    VENV_PATH=/opt/venv UV_NO_MANAGED_PYTHON=1
ENV PATH="${VENV_PATH}/bin:/usr/lib/postgresql/18/bin:${PATH}"
COPY --from=prepare_postgres /tools/ /
RUN apk add --no-cache nginx gettext-envsubst shadow su-exec tini bash curl jemalloc libpq lz4-libs zstd-libs libstdc++ ca-certificates tzdata openssl \
    && ln -s /sbin/su-exec /usr/bin/gosu \
    && python -m pip install --no-cache-dir --no-compile --disable-pip-version-check supervisor==4.3.0 \
    && ln -s /usr/local/bin/supervisord /usr/bin/supervisord \
    && ln -s /usr/local/bin/supervisorctl /usr/bin/supervisorctl \
    && supervisord --version && supervisorctl --help >/dev/null \
    && for tool in /usr/lib/postgresql/*/bin/pg_*; do "$tool" --version || exit 1; done \
    && mkdir -p "$HOME" /var/lib/nginx /var/log/nginx \
    && groupadd -r moviepilot -g 918 \
    && useradd -r moviepilot -g moviepilot -d "$HOME" -s /bin/bash -u 918

FROM base AS prepare_backend
WORKDIR /app
COPY app/ app/
COPY database/ database/
COPY docker/ docker/
COPY config/category.yaml config/category.yaml
COPY version.py pyproject.toml uv.lock ./
RUN chmod -R a+rX /app && chmod go-w /app /app/docker /app/docker/*.sh

# 发布任务将两个已固定提交的载荷作为独立的 BuildKit 输入。
FROM base AS prepare_frontend
ARG MOVIEPILOT_FRONTEND_SHA256
ARG MOVIEPILOT_FRONTEND_REVISION
COPY version.py /input/version.py
COPY --from=lite_frontend /dist-lite.zip /input/dist-lite.zip
WORKDIR /input
RUN set -eu; \
    echo "${MOVIEPILOT_FRONTEND_SHA256}  dist-lite.zip" | sha256sum -c -; \
    python -m zipfile -e dist-lite.zip .; \
    test -s dist/index.html; \
    test "$(cat dist/edition.txt)" = lite; \
    test "$(cat dist/revision.txt)" = "${MOVIEPILOT_FRONTEND_REVISION}"; \
    test "$(cat dist/version.txt)" = "$(python -c 'import version; print(version.FRONTEND_VERSION)')"; \
    mv dist /public; chmod -R a+rX /public

FROM base AS prepare_resources
COPY --from=lite_resources /resources.v3/user.sites.v3.bin /resources/user.sites.v3.bin
COPY --from=lite_resources /resources.v3/sites.cpython-314-*-linux-musl.so /input/
RUN set -eu; \
    sites="sites$(python -c 'import sysconfig; print(sysconfig.get_config_var("EXT_SUFFIX"))')"; \
    test -s /resources/user.sites.v3.bin; test -s "/input/$sites"; \
    cp "/input/$sites" /resources/; chmod 644 /resources/*

FROM base AS prepare_payload
RUN apk add --no-cache bash
# 准备容器控制面
FROM prepare_payload AS prepare_control

WORKDIR /control

COPY docker/ ./
RUN mkdir -p \
    /bundle/rootfs/etc/nginx \
    /bundle/rootfs/usr/local/bin \
    /bundle/rootfs/usr/local/lib/moviepilot/control \
    && find . -maxdepth 1 -type f -name '*.sh' ! -name 'launcher.sh' \
    -exec cp -f {} /bundle/rootfs/usr/local/lib/moviepilot/control/ \; \
    && cp -f launcher.sh /bundle/rootfs/entrypoint.sh \
    && cp -f nginx.common.conf /bundle/rootfs/etc/nginx/common.conf \
    && cp -f nginx.template.conf /bundle/rootfs/etc/nginx/nginx.template.conf \
    && mkdir -p /bundle/rootfs/etc/supervisor \
    && cp -f supervisord.conf /bundle/rootfs/etc/supervisor/supervisord.conf \
    && printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' 'cd /app' 'exec "${VENV_PATH:-/opt/venv}/bin/python3" -m app.cli "$@"' > /bundle/rootfs/usr/local/bin/moviepilot \
    && bash -n /bundle/rootfs/entrypoint.sh \
    && for control_script in /bundle/rootfs/usr/local/lib/moviepilot/control/*.sh; do bash -n "${control_script}" || exit 1; done \
    && chmod 644 /bundle/rootfs/etc/nginx/*.conf /bundle/rootfs/etc/supervisor/*.conf \
    && chmod 755 /bundle/rootfs/entrypoint.sh /bundle/rootfs/usr/local/bin/moviepilot \
    && chmod 500 /bundle/rootfs/usr/local/lib/moviepilot/control/*.sh

FROM prepare_package AS final
ENV LD_PRELOAD="/usr/lib/libjemalloc.so.2" \
    MALLOC_CONF="narenas:8,dirty_decay_ms:5000,muzzy_decay_ms:0" \
    MOVIEPILOT_DOCKER_SUPERVISOR="true"
COPY --from=prepare_venv --chmod=777 ${VENV_PATH} ${VENV_PATH}
COPY --from=uv /uv /usr/local/bin/uv
COPY --link --from=prepare_control /bundle/rootfs/ /

# 系统包只在构建阶段刷新。保留更新基线，让旧容器拒绝不兼容的应用更新。
ARG MOVIEPILOT_SYSTEM_REFRESH_ID=""
COPY docker/system-baseline /etc/moviepilot/system-baseline
RUN set -eu; \
    echo "System refresh: ${MOVIEPILOT_SYSTEM_REFRESH_ID:-unset}"; \
    apk --no-cache upgrade; \
    uv --version

WORKDIR /app
COPY --link --from=prepare_frontend /public /public
COPY --link --from=prepare_resources /resources /app/app/application/site
COPY --link --from=prepare_backend /app /app

EXPOSE 3000
VOLUME [ "${CONFIG_DIR}" ]
# 让 curl 在 Docker 超时前自行退出，使用 exec 避免强制终止 shell 后留下子进程。
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD exec /usr/bin/curl -fsS --connect-timeout 2 --max-time 3 "http://127.0.0.1:${PORT:-3001}/health/ready" >/dev/null
ENTRYPOINT [ "/sbin/tini", "-g", "--", "/entrypoint.sh" ]
