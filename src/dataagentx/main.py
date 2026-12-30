import logging
import os
from contextlib import asynccontextmanager, nullcontext

from fastapi import APIRouter, FastAPI, HTTPException, status

from dataagentx.config import load_settings
from dataagentx.logging_config import configure_logging
from dataagentx.schemas import ItemCreate, ItemRead
from dataagentx.service import ItemService

configure_logging()
logger = logging.getLogger(__name__)

router = APIRouter()
service = ItemService()


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/items", response_model=ItemRead, status_code=status.HTTP_201_CREATED)
def create_item(payload: ItemCreate) -> ItemRead:
    item = service.create(payload.name)
    return ItemRead(id=item.id, name=item.name, created_at=item.created_at)


@router.get("/items/{item_id}", response_model=ItemRead)
def get_item(item_id: int) -> ItemRead:
    item = service.get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item not found")
    return ItemRead(id=item.id, name=item.name, created_at=item.created_at)


def create_app(runtime=None, *, auto_run=True):
    from .investigation_http import mount
    from .investigation_runtime import InvestigationRuntime

    configured = runtime is not None
    runtime = runtime or InvestigationRuntime()

    @asynccontextmanager
    async def lifespan(application):
        enabled = auto_run and (configured or os.getenv("DAX_AUTH_FILE"))
        with runtime.lifespan() if enabled else nullcontext():
            yield

    application = FastAPI(title="DataAgentX", lifespan=lifespan)
    application.include_router(router)
    application.state.runtime = runtime
    mount(application, runtime)
    return application


def create_mock_app():
    """部署端显式选择有界模拟调查，客户端不能覆盖执行模式。"""
    from .agent_provider import MockProvider
    from .investigation_runtime import InvestigationRuntime

    return create_app(InvestigationRuntime(provider=MockProvider()))


app = create_app()


def run() -> None:
    import uvicorn

    settings = load_settings()
    uvicorn.run("dataagentx.main:app", host=settings.host, port=settings.port, reload=not bool(os.getenv("DAX_AUTH_FILE")))
