from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.deps import CurrentUser
from app.db.session import get_db
from app.schemas.storage_schemas import StorageLimitUpdate, TaskStorageResponse
from app.services.ontap_client import OntapError
from app.services.storage_service import set_task_limit, task_storage
from app.services.task_service import get_owned_task, get_tasks

router = APIRouter(tags=["storage"])


def _storage_error(e: OntapError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"storage error: {e}")


@router.get("/storage", response_model=list[TaskStorageResponse], status_code=status.HTTP_200_OK)
def storage_dashboard(user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    cards = []
    try:
        for task in get_tasks(db, user):
            if task.parent_task_id is not None:  # only root tasks have a folder
                continue
            card = task_storage(task)
            if card is not None:
                cards.append({**card, "is_owner": task.owner_id == user.user_id})
    except OntapError as e:
        raise _storage_error(e)
    return cards


@router.patch("/tasks/{task_id}/storage", response_model=TaskStorageResponse, status_code=status.HTTP_200_OK)
def change_storage_limit(task_id: int, update: StorageLimitUpdate, user: CurrentUser, db: Annotated[Session, Depends(get_db)]):
    if not settings.ontap_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="storage is not enabled")
    task = get_owned_task(db, user, task_id)  # only the owner may change the limit, 404 otherwise
    try:
        card = task_storage(task)
        if card is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="this task has no folder - share it first")
        if update.limit_mb < card["used_mb"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"the folder already uses {card['used_mb']}MB - the limit can't be lower",
            )
        set_task_limit(task, update.limit_mb)
        return {**task_storage(task), "is_owner": True}
    except OntapError as e:
        raise _storage_error(e)
