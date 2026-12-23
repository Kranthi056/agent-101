"""Production Gunicorn configuration for Website, SSL & Domain Renewal Intelligence Agent.

Usage:
    gunicorn -c deploy/gunicorn.conf.py run:app

Notes:
- Keep `workers` bounded so (workers + 4 background workers) * (MYSQL_POOL_SIZE + MYSQL_POOL_MAX_OVERFLOW)
  stays safely below MySQL's `max_connections` limit (default 151).
- Never embed secrets in this file; configure environment variables via your secret manager or prod.env.
- Always run the 4 background workers (`scheduler_worker.py`, `monitoring_worker.py`,
  `chat_worker.py`, `notification_worker.py`) as separate supervised processes.
"""

from __future__ import annotations

import os

bind = f"{os.getenv('FLASK_HOST', '127.0.0.1')}:{os.getenv('FLASK_PORT', '5000')}"
workers = max(1, min(int(os.getenv("GUNICORN_WORKERS", "2")), 4))
worker_class = "sync"
timeout = int(os.getenv("GUNICORN_TIMEOUT", "60"))
graceful_timeout = 30
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
preload_app = False  # Each worker initializes its own clean MySQL connection pool

accesslog = "-"
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info").lower()
forwarded_allow_ips = os.getenv("GUNICORN_FORWARDED_ALLOW_IPS", "127.0.0.1")
