import os
import uvicorn
from dotenv import load_dotenv

if __name__ == "__main__":
    load_dotenv(override=False)
    from settings import positive

    uvicorn.run(
        "main:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=positive("PORT", 8000),
        workers=positive("UVICORN_WORKERS", 1),
        backlog=positive("TCP_BACKLOG", 64),
        limit_concurrency=positive("UVICORN_LIMIT_CONCURRENCY", 64),
        timeout_graceful_shutdown=positive("GRACEFUL_SHUTDOWN_SECONDS", 45),
        access_log=False,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
    )
