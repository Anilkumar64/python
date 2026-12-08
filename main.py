"""FastAPI entry point for health checks and PDF generation."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from api.generation import authorized, pipeline
from api.lifecycle import lifespan
from services.health import health_log
from settings import VERSION


app = FastAPI(
    title="TCL PDF Generator",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


@app.get("/health")
async def health():
    try:
        snapshot = app.state.health.snapshot
        return JSONResponse(
            snapshot, status_code=200 if snapshot["status"] == "UP" else 503
        )
    except Exception as exc:
        health_log(VERSION, ["CONFIG_INVALID"], [type(exc).__name__])
        return JSONResponse(
            dict(status="DOWN", reasons=["CONFIG_INVALID"]), status_code=503
        )


@app.get("/ready")
async def ready(request: Request):
    if not app.state.key or not authorized(request):
        return JSONResponse({"errorCode": "AUTHENTICATION_FAILED"}, status_code=401)
    health = app.state.health
    return JSONResponse(
        {**health.snapshot, "documentTypes": health.registry,
         "release": app.state.release, "auditEnabled": app.state.sink is not None},
        status_code=200 if health.snapshot["status"] == "UP" else 503,
    )


@app.post("/generate-pdf")
def generate_pdf(request: Request):
    return pipeline(request, False)


@app.post("/generate-pdf-base64")
def generate_pdf_base64(request: Request):
    return pipeline(request, True)
