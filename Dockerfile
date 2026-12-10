FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# the package itself (its dependencies are pinned above): gives the geofed command, also for
# `docker compose exec <service> geofed admin set-password --data /data`
COPY pyproject.toml README.md /src/
COPY geofed /src/geofed
RUN pip install --no-cache-dir --no-deps /src && rm -rf /src
COPY regions ./regions
ENV GEOFED_DATA_DIR=/data
# the commit it was built from, shown to the operator on Instellingen → Systeem
ARG GEOFED_COMMIT=""
ENV GEOFED_COMMIT=$GEOFED_COMMIT
VOLUME /data
EXPOSE 8000
CMD ["geofed", "serve", "--host", "0.0.0.0", "--port", "8000"]
