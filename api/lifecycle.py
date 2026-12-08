"""Initialize worker resources and monitor readiness until shutdown."""

import asyncio
from contextlib import asynccontextmanager
import hmac
import math
import os
import re
import signal
import threading

from services.audit import configured_sink
from services.health import Health, health_log
from services.template_manager import TemplateManager
from settings import VERSION


@asynccontextmanager
async def lifespan(app):
    state = app.state
    state.release = (
        os.getenv("PDF_SERVICE_RELEASE") or os.getenv("RENDER_GIT_COMMIT") or VERSION
    )
    try:
        env = os.getenv("APP_ENV", "production")
        key = os.getenv("PDF_API_KEY", "")
        if env not in ("development", "production") or (
            not key
            and not (
                env == "development" and os.getenv("ALLOW_UNAUTHENTICATED_DEV") == "1"
            )
        ):
            raise ValueError("PDF_API_KEY")
        if key and (not key.isascii() or not key.isprintable() or key.strip() != key):
            raise ValueError("PDF_API_KEY")
        state.key = key.encode()
        audit_mode = os.getenv("PDF_AUDIT_ENABLED", "1" if env == "production" else "0")
        if audit_mode not in {"0", "1"} or (env == "production" and audit_mode != "1"):
            raise ValueError("PDF_AUDIT_ENABLED")
        state.sink = state.audit_key_id = state.audit_secret = None
        if audit_mode == "1":
            secret = os.getenv("PDF_AUDIT_HMAC_KEY", "").encode()
            if env == "production" and (
                len(secret) < 32 or hmac.compare_digest(secret, state.key)
            ):
                raise ValueError("PDF_AUDIT_HMAC_KEY")
            state.audit_secret = secret or os.urandom(32)
            state.audit_key_id = os.getenv("PDF_AUDIT_KEY_ID", "v1")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", state.audit_key_id):
                raise ValueError("PDF_AUDIT_KEY_ID")
            state.sink = configured_sink(env == "production")
        interval = float(os.getenv("HEALTH_REFRESH_SECONDS", "5"))
        if not math.isfinite(interval) or not 0.1 <= interval <= 60:
            raise ValueError("HEALTH_REFRESH_SECONDS")
        state.templates = TemplateManager()
        state.templates.preload()
        state.health = Health(state.templates, state.sink, state.release, interval)
        state.health.refresh()
    except Exception as exc:
        reason = (
            "CONFIG_INVALID"
            if isinstance(exc, (ValueError, RuntimeError))
            else "AUDIT_STORE_UNWRITABLE"
        )
        health_log(state.release, [reason], [type(exc).__name__])
        raise RuntimeError("Worker startup configuration failed.") from None

    stopped = asyncio.Event()

    async def refresh():
        loop = asyncio.get_running_loop()
        due = loop.time() + (
            interval / 2 if state.health.snapshot["reasons"] else interval
        )
        while not stopped.is_set():
            try:
                async with asyncio.timeout_at(due):
                    await stopped.wait()
            except TimeoutError:
                recovering = bool(state.health.base)
                started = loop.time()
                await asyncio.to_thread(state.health.refresh)
                delay = interval
                if state.health.base:
                    delay -= interval / 2
                elif recovering:
                    # Balance the shorter recovery poll when a dependency flaps.
                    delay += interval / 2
                due = max(started + delay, loop.time() + 0.01)

    monitor = asyncio.create_task(refresh(), name="health-refresher")
    state.health.refresher_alive = lambda: not monitor.done() or state.health.stopping
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGTERM)
    install = threading.current_thread() is threading.main_thread() and callable(
        previous
    )

    def drain(signum, frame):
        if not state.health.stopping:
            state.health.stopping = True
            loop.call_soon_threadsafe(lambda: state.health.snapshot)
            loop.call_later(min(interval, 1), previous, signum, frame)

    if install:
        signal.signal(signal.SIGTERM, drain)
    try:
        yield
    finally:
        if install:
            signal.signal(signal.SIGTERM, previous)
        stopped.set()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        state.health.stopping = True
        state.health.refresh()
