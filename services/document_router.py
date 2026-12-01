import pymupdf
from models.kfs_schema import KfsRequest
from services.kfs_filler import fill_kfs
from services.pdf_filler import fill_pdf
from services.errors import DocumentError


def route_and_generate(req, templates):
    try:
        if isinstance(req, KfsRequest):
            return fill_kfs(req, templates)
        if req.formType != "TW_APPLICATION_FORM":
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type."
            )
        source, mapping = templates.resolve(req.formType, req.language)
        return fill_pdf(source, mapping, req.data)
    finally:
        # MuPDF's process-wide store retains fonts and display resources from
        # request-local documents. This runs on the single PDF thread.
        pymupdf.TOOLS.store_shrink(100)
