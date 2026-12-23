"""Checks that a new task gets its folder right away.
Run: .venv/bin/python -m unittest discover tests
"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.schemas.task_schemas import TaskCreate
from app.services import task_service
from app.services.ontap_client import OntapError

user = SimpleNamespace(user_id=1, username="ofektest")


class CreateTaskFolderTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        # like the real database: the id exists only after a flush
        self.db.flush.side_effect = lambda: setattr(self.db.add.call_args.args[0], "task_id", 7)

    def test_new_task_gets_a_folder_before_it_is_saved(self):
        def check(task, owner):
            self.assertEqual(task.task_id, 7)
            self.assertIs(owner, user)
            self.db.commit.assert_not_called()

        with patch.object(task_service, "ensure_task_folder", side_effect=check) as folder:
            task_service.create_task(self.db, user, TaskCreate(task_title="permissions"))
        folder.assert_called_once()
        self.db.commit.assert_called_once()

    def test_subtask_does_not_get_its_own_folder(self):
        with patch.object(task_service, "ensure_task_folder") as folder, \
             patch.object(task_service, "get_task", return_value=SimpleNamespace(owner_id=1)):
            task_service.create_task(self.db, user, TaskCreate(task_title="child", parent_task_id=3))
        folder.assert_not_called()
        self.db.commit.assert_called_once()

    def test_task_is_not_saved_when_ontap_fails(self):
        with patch.object(task_service, "ensure_task_folder", side_effect=OntapError("down")):
            with self.assertRaises(HTTPException) as caught:
                task_service.create_task(self.db, user, TaskCreate(task_title="permissions"))
        self.assertEqual(caught.exception.status_code, 502)
        self.db.rollback.assert_called_once()
        self.db.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
