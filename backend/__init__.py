import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import backend.scheduler as scheduler
from . import state as st
from .models import load_models
from .routes import router


@asynccontextmanager
async def lifespan(app):
    # Fail fast if a checkpoint is missing or doesn't match its schema.
    st.state.solar_model, st.state.wind_model = load_models()

    # Populate state immediately so /status has data before the first
    # POLL_INTERVAL_SECONDS elapses, then hand over to the background loop.
    await scheduler.tick()
    task = asyncio.create_task(scheduler.run_forever())
    try:
        yield
    finally:
        task.cancel()


def create_app():
    app = FastAPI(title="Microgrid Dispatch API", lifespan=lifespan)
    app.include_router(router)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app