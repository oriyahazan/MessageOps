from fastapi import FastAPI

from app.health import router as health_router

app = FastAPI(title="MessageOps", version="0.1.0")
app.include_router(health_router)


@app.get("/")
def root() -> dict[str, str]:
    return {"name": app.title, "version": app.version}
