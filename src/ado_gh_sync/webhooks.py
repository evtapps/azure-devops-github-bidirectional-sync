from __future__ import annotations

import base64
import logging
import time

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as SAQueueTimeoutError
from starlette.concurrency import run_in_threadpool

from .clients_azure import AzureRateLimitedError
from .clients_github import RateLimitedError
from .config import get_settings
from .database import ENGINE
from .sync_engine import SyncEngine
from .utils import verify_github_signature

logger = logging.getLogger(__name__)

router = APIRouter(tags=['webhooks'])
engine = SyncEngine(get_settings())


def _log_pool_status(source: str) -> None:
    # Called when we believe the pool may be under pressure. `pool.status()`
    # returns a one-line summary like "Pool size: 10  Connections in pool: 3
    # Current Overflow: 7  Current Checked out connections: 17", which is
    # enough to tell at a glance whether sessions are being held too long.
    try:
        logger.error('%s pool saturation: %s', source, ENGINE.pool.status())
    except Exception:
        # Never let diagnostic logging mask the original error.
        logger.exception('Failed to read pool status')


def _rate_limited_response(exc: Exception) -> JSONResponse:
    reset = getattr(exc, 'reset_at_epoch', time.time() + 60)
    retry_after = max(1, int(reset - time.time()))
    logger.warning('Webhook returning 503: rate-limited (retry_after=%ds, %s)', retry_after, exc)
    return JSONResponse(
        {'rate_limited': True, 'retry_after': retry_after},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={'Retry-After': str(retry_after)},
    )


def _extract_basic_credentials(authorization: str | None) -> tuple[str, str]:
    if not authorization or not authorization.lower().startswith('basic '):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Missing basic auth')
    try:
        decoded = base64.b64decode(authorization.split(' ', 1)[1]).decode('utf-8')
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid basic auth'
        ) from exc
    username, _, password = decoded.partition(':')
    return username, password


@router.post('/webhooks/github')
async def github_webhook(request: Request) -> JSONResponse:
    settings = get_settings()
    raw_body = await request.body()
    signature = request.headers.get('X-Hub-Signature-256')
    event_name = request.headers.get('X-GitHub-Event')
    delivery_id = request.headers.get('X-GitHub-Delivery')

    if not settings.github_webhook_secret:
        raise HTTPException(status_code=500, detail='GITHUB_WEBHOOK_SECRET is not configured')
    if not verify_github_signature(settings.github_webhook_secret, raw_body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail='Invalid GitHub webhook signature'
        )
    if not event_name or not delivery_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail='Missing GitHub delivery headers'
        )

    payload = await request.json()
    try:
        # `engine.handle_github` does synchronous git/HTTP/DB work. Running it inline in this
        # async handler would block the event loop for the full duration of a git fetch or a
        # slow REST call, freezing /healthz long enough for kubelet's probe to kill the pod.
        # Dispatch to the threadpool so the event loop stays responsive.
        await run_in_threadpool(engine.handle_github, event_name, delivery_id, payload)
    except (RateLimitedError, AzureRateLimitedError) as exc:
        return _rate_limited_response(exc)
    except SAQueueTimeoutError as exc:
        _log_pool_status('GitHub webhook')
        logger.exception('GitHub webhook failed: DB pool exhausted')
        raise HTTPException(status_code=503, detail='Database pool exhausted; retry') from exc
    except Exception as exc:
        logger.exception('GitHub webhook processing failed')
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return JSONResponse({'ok': True})


@router.post('/webhooks/ado')
async def ado_webhook(request: Request) -> JSONResponse:
    settings = get_settings()
    username, password = _extract_basic_credentials(request.headers.get('Authorization'))
    if username != (settings.azdo_webhook_username or '') or password != (
        settings.azdo_webhook_password or ''
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid Azure DevOps webhook credentials',
        )

    shared_header_name = settings.azdo_webhook_shared_secret_header_name
    shared_header_value = settings.azdo_webhook_shared_secret_header_value
    if (
        shared_header_name
        and shared_header_value
        and request.headers.get(shared_header_name) != shared_header_value
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid Azure DevOps shared secret header',
        )

    payload = await request.json()
    delivery_id = str(payload.get('id') or payload.get('eventId') or '')
    if not delivery_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Azure DevOps webhook payload is missing id',
        )

    try:
        # See note in github_webhook: dispatch synchronous engine work to the threadpool so
        # the asyncio event loop (and /healthz) stays responsive while git/HTTP work runs.
        await run_in_threadpool(engine.handle_ado, delivery_id, payload)
    except (RateLimitedError, AzureRateLimitedError) as exc:
        return _rate_limited_response(exc)
    except SAQueueTimeoutError as exc:
        _log_pool_status('Azure DevOps webhook')
        logger.exception('Azure DevOps webhook failed: DB pool exhausted')
        raise HTTPException(status_code=503, detail='Database pool exhausted; retry') from exc
    except Exception as exc:
        logger.exception('Azure DevOps webhook processing failed')
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return JSONResponse({'ok': True})
