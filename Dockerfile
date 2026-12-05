FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY geofed ./geofed
COPY regions ./regions
ENV GEOFED_DATA_DIR=/data
# the commit it was built from, shown to the operator on Instellingen → Systeem
ARG GEOFED_COMMIT=""
ENV GEOFED_COMMIT=$GEOFED_COMMIT
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "geofed.server:app", "--host", "0.0.0.0", "--port", "8000"]
