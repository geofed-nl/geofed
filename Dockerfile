# Where the geofed wheel comes from:
#   wheel-src (default): built here from the checkout, for docker compose up --build
#   wheel-ci: dist/*.whl, the wheel CI's package job built, the same file that goes to PyPI
# Only the stage chosen is built, so a local build needs no dist/.
ARG WHEEL_FROM=wheel-src

FROM python:3.12-slim AS wheel-src
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY geofed ./geofed
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /dist .

FROM scratch AS wheel-ci
COPY dist/*.whl /dist/

FROM ${WHEEL_FROM} AS wheel

FROM python:3.12-slim
WORKDIR /app
# the dependencies pinned (requirements.txt), then the package without its own looser ranges
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# the geofed command, also for `docker compose exec <service> geofed admin set-password --data /data`
# (a COPY, not a bind mount: every builder caches it by the wheel's contents)
COPY --from=wheel /dist/ /tmp/dist/
RUN pip install --no-cache-dir --no-deps /tmp/dist/*.whl
COPY regions ./regions
ENV GEOFED_DATA_DIR=/data
# the commit it was built from, shown to the operator on Instellingen → Systeem
ARG GEOFED_COMMIT=""
ENV GEOFED_COMMIT=$GEOFED_COMMIT
VOLUME /data
EXPOSE 8000
CMD ["geofed", "serve", "--host", "0.0.0.0", "--port", "8000"]
