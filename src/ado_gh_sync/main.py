from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import get_settings
from .sync_engine import SyncEngine
from .webhooks import router

settings = get_settings()
engine = SyncEngine(settings)

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)
logger = logging.getLogger(__name__)


class ReconcileWorker:
    def __init__(self, sync_engine: SyncEngine, interval_seconds: int):
        self.sync_engine = sync_engine
        self.interval_seconds = interval_seconds
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name='reconcile-worker', daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=max(5, self.interval_seconds))

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.sync_engine.reconcile_all()
            except Exception:
                logger.exception('Periodic reconciliation failed')
            self.stop_event.wait(self.interval_seconds)


worker = ReconcileWorker(engine, settings.reconcile_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine.init_db()
    if os.environ.get('DISABLE_RECONCILE_WORKER', '').lower() not in {'1', 'true', 'yes'}:
        worker.start()
    yield
    if worker.thread.is_alive():
        worker.stop()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(router)


@app.get('/healthz')
async def healthz() -> dict[str, bool]:
    # Pure async + no IO so this never gets dispatched to the threadpool. Stays answerable
    # even if every threadpool worker is busy with webhook handlers or other sync work --
    # which is the whole point of a kubelet liveness probe.
    return {'ok': True}
