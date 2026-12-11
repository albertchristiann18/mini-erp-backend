from core.settings import *  # noqa: F403

ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
CORS_ALLOWED_ORIGINS = ["http://localhost:3000"]
SECURE_SSL_REDIRECT = False
globals()["SECURE_PROXY_SSL_HEADER"] = None
