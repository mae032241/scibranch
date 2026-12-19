FROM python:3.11-slim AS wheels
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
RUN echo 'pymatgen==2024.8.9 --hash=sha256:e0ca35d41d5964d063519cd6b8db54c411ec8469382df172fa177ec2a6b3a70a' > /tmp/sources && pip wheel --no-deps --wheel-dir=/wheels -r /tmp/sources

FROM python:3.11-slim AS scid_runtime
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels pip install --no-cache-dir --no-deps /wheels/*.whl
