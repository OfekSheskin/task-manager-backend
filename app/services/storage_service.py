"""The task's network folder on ONTAP: one volume + one CIFS share per root task.

Rules (Snir's design):
- the folder is created together with the task, so the owner can work in it right away
- the owner gets Full Control, every participant gets Change, Everyone gets nothing
- unsharing removes the participant from the share
- marking a task Done takes a snapshot of its folder
"""
from datetime import datetime

from app import models
from app.core.config import settings
from app.services.ontap_client import OntapClient, get_ontap_client

OWNER_PERMISSION = "full_control"
PARTICIPANT_PERMISSION = "change"


def task_share_name(task_id: int) -> str:
    return f"task_{task_id}"


def task_junction_path(task_id: int) -> str:
    return f"/tasks/task_{task_id}"  # lives under the "tasks" volume mounted at /tasks


def ad_account(user: models.User) -> str:
    return f"{settings.ontap_domain}\\{user.username}"  # app username = AD username


def task_unc_path(task_id: int) -> str:
    return f"\\\\{settings.ontap_cifs_server}\\{task_share_name(task_id)}"


def ensure_task_folder(task: models.Task, owner: models.User, client: OntapClient | None = None) -> None:
    if not settings.ontap_enabled:
        return
    client = client or get_ontap_client()
    name = task_share_name(task.task_id)
    path = task_junction_path(task.task_id)

    if not client.volume_exists(name):
        client.create_volume(name, path, settings.ontap_aggregate, settings.task_volume_size_mb)
    if not client.share_exists(name):
        client.create_share(name, path, owner=ad_account(owner))


def grant_participant(task: models.Task, owner: models.User, participant: models.User, client: OntapClient | None = None) -> None:
    if not settings.ontap_enabled:
        return
    client = client or get_ontap_client()
    ensure_task_folder(task, owner, client)
    client.add_share_acl(task_share_name(task.task_id), ad_account(participant), PARTICIPANT_PERMISSION)


def snapshot_done_task(root: models.Task, done_task: models.Task, client: OntapClient | None = None) -> str | None:
    """Freeze the task's folder when a task is marked Done. The folder belongs to
    the root task (only root tasks are shared), so a done subtask snapshots it too.
    Returns the snapshot name, or None when there is nothing to snapshot."""
    if not settings.ontap_enabled:
        return None
    client = client or get_ontap_client()
    volume = task_share_name(root.task_id)
    if not client.volume_exists(volume):
        return None  # an old task, from before folders existed
    snapshot_name = f"done_task{done_task.task_id}_{datetime.now():%Y-%m-%d_%H%M%S}"
    client.create_snapshot(volume, snapshot_name)
    return snapshot_name


def revoke_participant(task: models.Task, participant: models.User, client: OntapClient | None = None) -> None:
    if not settings.ontap_enabled:
        return
    client = client or get_ontap_client()
    if client.share_exists(task_share_name(task.task_id)):
        client.remove_share_acl(task_share_name(task.task_id), ad_account(participant))


WARNING_PERCENT = 80  # the folder is filling up - time to raise the limit
CRITICAL_PERCENT = 95  # almost full - writes will start failing soon
MB = 1024 * 1024


def usage_level(percent_used: float) -> str:
    if percent_used >= CRITICAL_PERCENT:
        return "critical"
    if percent_used >= WARNING_PERCENT:
        return "warning"
    return "ok"


def task_storage(task: models.Task, client: OntapClient | None = None) -> dict | None:
    """The storage card of one task: limit, usage, alert level and snapshots.
    None when the task has no folder (it was created before folders existed)."""
    if not settings.ontap_enabled:
        return None
    client = client or get_ontap_client()
    volume = task_share_name(task.task_id)
    space = client.volume_space(volume)
    if space is None:
        return None
    usable = space["used"] + space["available"]
    percent_used = round(space["used"] / usable * 100, 1) if usable else 0.0
    return {
        "task_id": task.task_id,
        "task_title": task.task_title,
        "share_path": task_unc_path(task.task_id),
        "limit_mb": round(space["size"] / MB),
        "used_mb": round(space["used"] / MB, 1),
        "available_mb": round(space["available"] / MB, 1),
        "percent_used": percent_used,
        "level": usage_level(percent_used),
        "snapshots": sorted(client.list_snapshots(volume), key=lambda s: s["created_at"], reverse=True),
    }


def set_task_limit(task: models.Task, limit_mb: int, client: OntapClient | None = None) -> None:
    client = client or get_ontap_client()
    client.resize_volume(task_share_name(task.task_id), limit_mb)
