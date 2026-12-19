FROM python:3.11-slim AS wheels
RUN apt-get update && apt-get install -y --no-install-recommends gcc libhdf5-dev
RUN pip install --no-cache-dir numpy==1.26.4 Cython==3.0.11 pkgconfig==1.5.5 setuptools==75.8.0 wheel==0.45.1
RUN echo 'h5py==3.11.0 --hash=sha256:7b7e8f78072a2edec87c9836f25f34203fd492a4475709a18b417a33cfb21fa9' > /tmp/sources && pip wheel --no-build-isolation --no-deps --wheel-dir=/wheels -r /tmp/sources

FROM python:3.11-slim AS scid_runtime
RUN apt-get update && apt-get install -y --no-install-recommends libhdf5-hl-310 && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels pip install --no-cache-dir --no-deps /wheels/*.whl
