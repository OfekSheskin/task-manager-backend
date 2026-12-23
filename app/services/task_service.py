from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from datetime import date
from app import models
from app.schemas.task_schemas import TaskCreate, TaskResponse, TaskUpdate
from app.schemas.label_schemas import LabelResponse
from app.core.status import TaskStatus
from app.services.ontap_client import OntapError
from app.services.storage_service import ensure_task_folder, snapshot_done_task


def get_owned_task(db: Session, user: models.User, task_id: int) -> models.Task:

    task = db.execute(
        select(models.Task).where(
            models.Task.task_id == task_id,
            models.Task.owner_id == user.user_id,
        )
    ).scalars().first()

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found",
        )

    return task

def get_task(db: Session, user: models.User, task_id: int) -> models.Task:
    chosen_task = db.get(models.Task, task_id)
    if chosen_task is None:
                raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found",
        )
    if chosen_task.owner_id == user.user_id: # return the task without checking anything if the user is the owner
        return chosen_task

    root = _find_root(db,chosen_task)
  

    task_share = _get_share(db, root.task_id, user.user_id)
    
    if task_share is None:
         raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The task isn't shared with you",
        )
    return chosen_task


    


def get_tasks(db: Session, user: models.User) -> list[models.Task]:


    shared_tasks_root_ids = db.execute(
        select(models.TaskShare.shared_task_id).where(
            models.TaskShare.shared_user_id == user.user_id
        )
    ).scalars().all()

    owned_tasks = db.execute( # query for all the tasks the user owns
        select(models.Task).where(
            models.Task.owner_id == user.user_id)

    ).scalars().all()

    shared_tasks = db.execute( # query for all the tasks shared with the user
        select(models.Task).where(
            models.Task.task_id.in_(shared_tasks_root_ids))
    ).scalars().all()

    descendants = []
    frontier = shared_tasks_root_ids

    while frontier: #walk and query through the subtasks tree to find all the root task's subtasks
        children = db.execute(
            select(models.Task).where(models.Task.parent_task_id.in_(frontier))
        ).scalars().all()
        descendants.extend(children)#adds every item from the children list
        frontier = [c.task_id for c in children]




    # merge the lists by task_id so nothing shows up twice. 
    by_id = {t.task_id: t for t in owned_tasks}
    by_id.update({t.task_id: t for t in shared_tasks})
    by_id.update({t.task_id: t for t in descendants})


    return list(by_id.values())



def create_task(db: Session, user: models.User, task: TaskCreate) -> models.Task:
    owner_id = user.user_id  # a task with no parent belongs to whoever created it

    if task.parent_task_id is not None:
        # Called as a guard: raises 404 if the parent is missing, 403 if it is
        # neither owned by this user nor shared with them.
        parent_task = get_task(db, user, task.parent_task_id)

        owner_id = parent_task.owner_id

    new_task = models.Task(
        task_title=task.task_title,
        task_info=task.task_info,
        owner_id=owner_id,
        parent_task_id=task.parent_task_id,
    )
    db.add(new_task)
    db.flush()  # assigns new_task.task_id (the folder's name) without ending the transaction

    if new_task.parent_task_id is None:  # a subtask lives inside its root task's folder
        try:
            ensure_task_folder(new_task, user)# create the task's volume + share on ONTAP, the creator gets full control
        except OntapError as e:
            db.rollback()  # no folder means no task
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"storage error: {e}",
            )

    db.commit()
    db.refresh(new_task)
    return new_task


def update_task(
    db: Session, user: models.User, task_id: int, task: TaskUpdate) -> models.Task:
    existing = get_task(db, user, task_id) 
    data = task.model_dump(exclude_unset=True)
    becomes_done = data.get("status") == TaskStatus.DONE and existing.status != TaskStatus.DONE

    if "status" in data:
        _apply_status_change(db, existing, data["status"])


    for field, value in data.items():
        setattr(existing, field, value)

    # A cancel reason only means anything on a cancelled task. Enforced here,
    # after the fields are applied, so it holds whatever order they arrived in
    # and whether or not the caller thought to clear it.
    if existing.status != TaskStatus.CANCELLED:
        existing.cancel_reason = None

    if becomes_done:
        try:
            snapshot_done_task(_find_root(db, existing), existing)# freeze the task's folder on ONTAP
        except OntapError as e:
            db.rollback()  # the task stays open if its folder couldn't be frozen
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"storage error: {e}",
            )

    db.commit()
    return existing


def delete_task(db: Session, user: models.User, task_id: int) -> None:

    task = get_task(db, user, task_id)

    #check if the user isnt the owner of the task and the chosen task isnt a sub task.
    #if so then delete the user from the share rather then deleting the task.
    if task.owner_id != user.user_id and task.parent_task_id is None:
        task_share =  _get_share(db,task.task_id, user.user_id)
        db.delete(task_share)
        db.commit()
        return

    #otherwise(user is owner or task is a subtask) just delete the task
    db.delete(task)
    db.commit()


    









def is_blocked(db: Session, task: models.Task) -> bool:
    # "Blocked" is never stored — it is derived on every read, so finishing a
    # dependency unblocks everything downstream with no writes at all.
    #
    # A task is blocked if it has a dependency that is still To Do, or if any
    # ancestor is blocked. Climbing the parent chain covers that second half:
    # asking upwards is what makes blocked state propagate down to subtasks.
    #
    # Done and Cancelled dependencies do not block — both are finished states,
    # matching the subtask check in _apply_status_change.
    current = task
    while True:
        if any(blocker.status == TaskStatus.TO_DO for blocker in current.blockers):
            return True

        if current.parent_task_id is None:
            return False

        current = db.get(models.Task, current.parent_task_id)


def get_blockers(db: Session, user: models.User, task_id: int) -> list[models.Task]:
    task = get_task(db, user, task_id)  # 404 if missing, 403 if not visible to this user
    return task.blockers


def add_blocker(
    db: Session, user: models.User, task_id: int, blocker_id: int
) -> models.Task:
    task = get_task(db, user, task_id)
    blocker = get_task(db, user, blocker_id)


    if task.task_id == blocker.task_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A task cannot block itself",
        )

    if any(existing.task_id == blocker.task_id for existing in task.blockers):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This task is already blocked by that task",
        )

#check to prevent 2 tasks blocking each other and getting blocked forever
    if _blocks_transitively(task, blocker):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That task is already blocked by this one, so this would create a cycle",
        )

  #check an ancestor cannot block its own descendant. The subtask

    if _is_ancestor(db, blocker, task):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A task cannot be blocked by one of its own parent tasks",
        )

  #and the mirror of that check: a subtask cannot block a task above it either.
  #blocked propagates down, so the subtask would inherit the block it created and
  #could never be set to done - leaving both tasks stuck for good.

    if _is_ancestor(db, task, blocker):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A task cannot be blocked by one of its own subtasks",
        )

  #and the same rule going the other way: an unfinished dependency added to a
  #task that is already done -- or that has a done subtask under it -- would
  #leave that task done and blocked at once.

    if blocker.status == TaskStatus.TO_DO:
        already_done = (
            task
            if task.status == TaskStatus.DONE
            else _find_descendant_with_status(db, task, TaskStatus.DONE)
        )
        if already_done is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"'{already_done.task_title}' is already done, so it cannot "
                    "be given an unfinished dependency"
                ),
            )

    task.blockers.append(blocker)
    db.commit()
    return task


def remove_blocker(
    db: Session, user: models.User, task_id: int, blocker_id: int
) -> models.Task:
    task = get_task(db, user, task_id)

    blocker = next(
        (existing for existing in task.blockers if existing.task_id == blocker_id),
        None,
    )
    if blocker is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This task is not blocked by that task",
        )


    task.blockers.remove(blocker)
    db.commit()
    return task


#----------------------------------------------------------------------------------------------------------------
#helper functions --------------------------------------------------------


def _apply_status_change(
    db: Session,  task: models.Task, new_status: str   
)-> None:
    if new_status is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="a status cannot be null"
        )
    if new_status == TaskStatus.DONE:
  
        if is_blocked(db, task):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A blocked task cannot be set to done"
            )

        #check the whole subtree, not just the direct children: a cancelled
        #child can sit between this task and a subtask that is still to do,
        #and that subtask is just as unfinished for being one level further down.
        unfinished = _find_descendant_with_status(db, task, TaskStatus.TO_DO)
        if unfinished is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A task cannot be set to done if one of its children is not done"
            )
        task.done_date = date.today()
        return

    if new_status == TaskStatus.TO_DO:
        #the whole chain, not just the immediate parent: a cancelled parent can
        #sit between this task and an ancestor that is already done.
        if _find_done_ancestor(db, task) is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A task cannot be set to to do if a task above it is already done"
            )

        #reopening this task re-blocks everything that depends on it, and being
        #blocked runs down the subtask tree. Refusing here is what keeps the
        #rule "a blocked task is never done" true after the fact and not just at
        #the moment done is set.
        dependent = _find_done_dependent(db, task)
        if dependent is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"'{dependent.task_title}' is done and depends on this task; "
                    "reopen it first"
                ),
            )

        task.done_date = None
        return  



    if new_status == TaskStatus.CANCELLED:
        task.done_date = None
        _cascade_cancel(db, task)
        return


def _cascade_cancel(db: Session, task: models.Task) -> None:
    children = db.execute(
        select(models.Task).where(models.Task.parent_task_id == task.task_id)
    ).scalars().all()

    for child in children:
        child.status = TaskStatus.CANCELLED
        child.done_date = None
        _cascade_cancel(db, child)


#finds the root task of a chosen task
def _find_root(db: Session, task: models.Task) ->models.Task:
    root = task
    while root.parent_task_id is not None:
        root = db.get(models.Task, root.parent_task_id)

    return root



def _blocks_transitively(task: models.Task, target: models.Task) -> bool:
    seen = {task.task_id}
    frontier = [task]

    while frontier:
        current = frontier.pop()
        for blocked in current.blocking:
            if blocked.task_id == target.task_id:
                return True
            if blocked.task_id not in seen:
                seen.add(blocked.task_id)
                frontier.append(blocked)

    return False


#walks the subtask tree under `task` and returns the first task found with
#`target` status, or None. One walk serves both directions of the done rule:
#looking for a to do descendant before completing, and for a done one before
#blocking or reopening.
def _find_descendant_with_status(
    db: Session, task: models.Task, target: TaskStatus
) -> models.Task | None:
    frontier = [task.task_id]

    while frontier:
        children = db.execute(
            select(models.Task).where(models.Task.parent_task_id.in_(frontier))
        ).scalars().all()

        for child in children:
            if child.status == target:
                return child

        frontier = [child.task_id for child in children]

    return None


#the nearest done task above `task`, or None if nothing above it is done.
def _find_done_ancestor(db: Session, task: models.Task) -> models.Task | None:
    current = task

    while current.parent_task_id is not None:
        current = db.get(models.Task, current.parent_task_id)
        if current.status == TaskStatus.DONE:
            return current

    return None


#a done task that would be blocked if `task` went back to to do: either one
#that depends on it directly, or a done task underneath one, since a blocked
#task passes the block down to its subtasks.
def _find_done_dependent(db: Session, task: models.Task) -> models.Task | None:
    for dependent in task.blocking:
        if dependent.status == TaskStatus.DONE:
            return dependent

        done_descendant = _find_descendant_with_status(db, dependent, TaskStatus.DONE)
        if done_descendant is not None:
            return done_descendant

    return None


#does `candidate` sit somewhere above `task` in the subtask tree?
def _is_ancestor(db: Session, candidate: models.Task, task: models.Task) -> bool:
    current = task
    while current.parent_task_id is not None:
        if current.parent_task_id == candidate.task_id:
            return True
        current = db.get(models.Task, current.parent_task_id)

    return False


#try to find the task share the user have for a chosen task
def _get_share(db:Session, root_id: int, user_id: int) -> models.TaskShare | None:
     task_share = db.execute( 
        select(models.TaskShare).where(
            models.TaskShare.shared_task_id == root_id,
            models.TaskShare.shared_user_id == user_id
                

        )).scalars().first()

     return task_share


def to_task_response(db: Session, task: models.Task, user: models.User) -> TaskResponse:
    #Serialise a task for one specific user.

    #Labels are personal: two users sharing a task each label it for themselves,
    #so the response only ever carries the labels the caller owns. The filtering
    #appens on the response object, never on task.labels itself — removing an
    #item from the relationship would delete the row from task_labels on commit.
    

    response = TaskResponse.model_validate(task)
    response.labels = [
        LabelResponse.model_validate(label)
        for label in task.labels
        if label.user_id == user.user_id
    ]

    #is_blocked is derived, so it is computed here rather than read off the row.
    response.is_blocked = is_blocked(db, task)
    return response
