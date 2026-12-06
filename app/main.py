"""FastAPI HTTP layer for the handoff-disk verification service.

Run with ``uvicorn app.main:app`` (or via Docker Compose).

The database is opened and the schema created at application startup, not at
import time, so importing this module has no side effects.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .db import Database
from .domain import DomainError, Service

DEFAULT_DB_PATH = "data/diskverify.sqlite3"


class FileEntry(BaseModel):
    rel_path: str
    sha256: str


class RoundCreate(BaseModel):
    card_number: str
    round_no: int = Field(ge=1)
    files: list[FileEntry]


class TicketCreate(BaseModel):
    card_number: str
    round_no: int = Field(ge=1)
    disk_id: str


class ManifestSubmit(BaseModel):
    files: list[FileEntry]


class DiskReturn(BaseModel):
    card_number: str
    round_no: int = Field(ge=1)
    disk_id: str
    note: str | None = None


class PermitCreate(BaseModel):
    card_number: str
    round_no: int = Field(ge=1)
    disks: list[str] | None = None


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("DISKVERIFY_DB", DEFAULT_DB_PATH)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = Database(path)
        database.initialise()
        app.state.service = Service(database)
        yield

    app = FastAPI(
        title="Handoff disk verification",
        description=(
            "Track camera-card rounds across two handoff disks, verify manifests "
            "by SHA-256, and issue wipe permits only after two distinct disks "
            "each verify a complete copy."
        ),
        lifespan=lifespan,
    )

    def service(request: Request) -> Service:
        return request.app.state.service

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.detail}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request body failed validation",
                    "details": exc.errors(),
                }
            },
        )

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    # -- rounds ---------------------------------------------------------
    @app.post("/rounds", status_code=201)
    def create_round(body: RoundCreate, request: Request):
        return service(request).register_round(
            body.card_number, body.round_no, [f.model_dump() for f in body.files]
        )

    # -- tickets and manifests ------------------------------------------
    @app.post("/tickets", status_code=201)
    def create_ticket(body: TicketCreate, request: Request):
        return service(request).issue_ticket(
            body.card_number, body.round_no, body.disk_id
        )

    @app.post("/tickets/{ticket_id}/manifest")
    def submit_manifest(ticket_id: str, body: ManifestSubmit, request: Request):
        return service(request).submit_manifest(
            ticket_id, [f.model_dump() for f in body.files]
        )

    # -- disk return ----------------------------------------------------
    @app.post("/returns")
    def return_disk(body: DiskReturn, request: Request):
        return service(request).return_disk(
            body.card_number, body.round_no, body.disk_id, body.note
        )

    # -- inspection -----------------------------------------------------
    @app.get("/cards/{card_number}")
    def inspect_card(card_number: str, request: Request):
        return service(request).inspect_card(card_number)

    @app.get("/cards/{card_number}/rounds/{round_no}")
    def inspect_round(card_number: str, round_no: int, request: Request):
        return service(request).inspect_round(card_number, round_no)

    # -- permits --------------------------------------------------------
    @app.post("/permits", status_code=201)
    def create_permit(body: PermitCreate, request: Request):
        return service(request).issue_permit(
            body.card_number, body.round_no, body.disks
        )

    @app.get("/permits/{permit_id}")
    def read_permit(permit_id: str, request: Request):
        return service(request).get_permit(permit_id)

    return app


app = create_app()
