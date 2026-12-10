"""ASGI entry point: `uvicorn geofed.server:app` (configured via GEOFED_* env vars)."""
import logging
import os

from .node import create_app

logging.basicConfig(level=os.environ.get("GEOFED_LOG", "INFO").upper(),
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
app = create_app()
