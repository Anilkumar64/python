import os
import sys
from dotenv import load_dotenv

if __name__ == "__main__":
    load_dotenv(override=False)
    from settings import TIMEOUT, positive

    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--no-control-socket",
            "-c",
            "python:services.health_supervisor",
            "-k",
            "uvicorn.workers.UvicornWorker",
            "--bind",
            f"{os.getenv('HOST', '0.0.0.0')}:{positive('PORT', 8000, maximum=65535)}",
            "--workers",
            str(positive("WEB_CONCURRENCY", 1)),
            "--max-requests",
            str(positive("MAX_REQUESTS", 500)),
            "--max-requests-jitter",
            str(positive("MAX_REQUESTS_JITTER", 50, 0)),
            "--timeout",
            str(TIMEOUT + 30),
            "--graceful-timeout",
            str(positive("GRACEFUL_SHUTDOWN_SECONDS", 45)),
            "main:app",
        ],
    )
