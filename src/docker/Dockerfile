FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM public.ecr.aws/lambda/python:3.15@sha256:ff118eaa5fb0e4a322ae28c5b8a7337f5396eaca5f34d613b904b444f8a32dc0

# Copy uv from the official image
COPY --from=uv /uv /bin/uv

# Enable bytecode compilation for better cold-start performance
ENV UV_COMPILE_BYTECODE=1
ENV UV_NO_INSTALLER_METADATA=1
ENV UV_LINK_MODE=copy

# Install layer dependencies (slack_bolt, aws-lambda-powertools)
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=layer/uv.lock,target=/tmp/layer/uv.lock \
    --mount=type=bind,source=layer/pyproject.toml,target=/tmp/layer/pyproject.toml \
    cd /tmp/layer && \
    uv export --frozen --no-emit-workspace --no-dev --no-editable -o requirements.txt && \
    uv pip install --system -r requirements.txt

# Install source dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=src/uv.lock,target=/tmp/src/uv.lock \
    --mount=type=bind,source=src/pyproject.toml,target=/tmp/src/pyproject.toml \
    cd /tmp/src && \
    uv export --frozen --no-emit-workspace --no-dev --no-editable -o requirements.txt && \
    uv pip install --system -r requirements.txt

# Copy function code with proper ownership for non-root user
COPY --chown=1000:1000 src/ ${LAMBDA_TASK_ROOT}/

# Run as non-root user for security
USER 1000

CMD ["main.lambda_handler"]
