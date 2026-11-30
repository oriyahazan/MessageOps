from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.auth import router as auth_router

from app.health import router as health_router
from app.users import router as users_router

app = FastAPI(title="MessageOps", version="0.1.0")
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(users_router)


@app.exception_handler(RequestValidationError)
async def request_validation_failed(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    # Validation errors can contain submitted passwords or malformed request bodies.
    details = [
        {key: item[key] for key in ("loc", "msg", "type")}
        for item in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


@app.get("/")
def root() -> dict[str, str]:
    return {"name": app.title, "version": app.version}
