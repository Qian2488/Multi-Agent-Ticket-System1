# 企业级多智能体客服与工单自动化平台 · 单镜像多角色
#
# 同一个镜像承载 FastAPI 对话服务与三个 Streamlit 前端：
#   api         : python run_api.py
#   user-ui     : python -m streamlit run app.py      --server.port 8501
#   service-ui  : python -m streamlit run service_app.py --server.port 8502
#   backstage-ui: python -m streamlit run back_stage_app.py --server.port 8503
#
# 密钥一律不写入镜像：构建时只装依赖与代码，运行期通过 .env / compose 注入。
FROM python:3.12-slim

# 构建标识：build args 缺省时也能构建；compose 会注入 CS_VERSION / CS_BUILD_SHA /
# CS_BUILD_TIME。ARG -> ENV 后，运行中的容器（健康检查与启动日志）也能读到同一份值。
ARG CS_VERSION=dev
ARG CS_BUILD_SHA=unknown
ARG CS_BUILD_TIME=
ENV CS_VERSION=${CS_VERSION} \
    CS_BUILD_SHA=${CS_BUILD_SHA} \
    CS_BUILD_TIME=${CS_BUILD_TIME}
LABEL org.opencontainers.image.version="${CS_VERSION}" \
      org.opencontainers.image.revision="${CS_BUILD_SHA}" \
      org.opencontainers.image.created="${CS_BUILD_TIME}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# MySQL 官方镜像只在数据目录为空时执行 /docker-entrypoint-initdb.d/*.sql。
# 00/01/03 来自仓库的 docker/mysql-init，02 直接复用客服侧正式建表脚本，避免两份 DDL 漂移。
# 同一镜像也用于 API / Streamlit，这些文件在运行期不会被读取。
COPY docker/mysql-init/ /docker-entrypoint-initdb.d/
COPY mysql/schema_agent_tables.sql /docker-entrypoint-initdb.d/02_agent_tables.sql

# tzdata 让容器内 NOW()/日志时间与业务时区一致；其余依赖全部来自 wheel，不装编译链
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# 只用运行期依赖（不含测试与评测包），见 docker/requirements.runtime.txt
COPY docker/requirements.runtime.txt /tmp/requirements.runtime.txt
RUN pip install --upgrade pip \
    && pip install -r /tmp/requirements.runtime.txt

# 应用代码、配置、RAG 知识文件与已构建的 Chroma 目录一起进镜像。
# chroma_db 在 compose 中挂到具名 volume，首次创建空卷时 Docker 会把镜像内容复制进去。
COPY . .

# 非 root 运行：日志卷与 Chroma 目录必须可写，其余代码保持只读语义。
RUN useradd -m -u 10001 appuser \
    && mkdir -p /app/logs /app/chroma_db \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000 8501 8502 8503

# 默认按 api 角色启动；三个 Streamlit 服务通过 compose 的 command 覆盖参数，
# 并把 CS_CONTAINER_ROLE 设为 ui，entrypoint 只做“等待 MySQL + 初始化 + exec”。
ENTRYPOINT ["python", "scripts/docker_entrypoint.py"]
