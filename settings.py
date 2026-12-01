import os


def positive(name, default, minimum=1):
    value = int(os.getenv(name, default))
    if value < minimum:
        raise ValueError(f"Invalid setting {name}")
    return value


MAX_REQUEST_BYTES = positive("MAX_REQUEST_BYTES", 1048576)
MAX_PDF_BYTES = positive("MAX_PDF_BYTES", 1048576)
MAX_DATA_KEYS = positive("MAX_DATA_KEYS", 500)
MAX_KFS_ROWS = positive("MAX_KFS_ROWS", 120)
MAX_QUEUE = positive("MAX_QUEUED_REQUESTS", 2, 0)
TIMEOUT = positive("GENERATION_TIMEOUT_SECONDS", 30)
