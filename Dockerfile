# ------------------------------------------------------------------------------
# atengk-mcp-server-rdbms: 官方多阶段非 root 安全容器镜像
# ------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS builder

WORKDIR /build

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy

# 仅在构建阶段安装编译与 C 扩展头文件依赖（不会进入最终运行镜像）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    libpq-dev \
    unixodbc-dev \
    && rm -rf /var/lib/apt/lists/*

# 复制 uv 包管理器
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# 拷贝构建元数据与源码
COPY pyproject.toml README.md ./
COPY src/ ./src/

# 创建独立虚拟环境并显式安装服务及全部驱动扩展（不静默吞错）
RUN uv venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-cache ".[all]"


# ------------------------------------------------------------------------------
# 极简运行时镜像（无编译工具链，非 root 用户运行）
# ------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    MCP_RDBMS_TRANSPORT=sse \
    MCP_RDBMS_SERVER_HOST=0.0.0.0 \
    MCP_RDBMS_SERVER_PORT=8000

# 仅保留必要的动态运行库并创建专用非 root 运行用户
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    unixodbc \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 appgroup \
    && useradd --uid 1000 --gid appgroup --shell /usr/sbin/nologin --create-home appuser \
    && chown -R appuser:appgroup /app

COPY --from=builder --chown=appuser:appgroup /opt/venv /opt/venv

USER appuser

# 暴露 SSE / Streamable-HTTP 传输端口
EXPOSE 8000

# 容器启动入口（支持无参启动）
ENTRYPOINT ["atengk-mcp-server-rdbms"]
