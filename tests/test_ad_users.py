"""Checks user creation in AD without a real domain controller.
Run: .venv/bin/python -m unittest discover tests
"""
import base64
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.core.config import settings
from app.schemas.user_schemas import UserCreate
from app.services import auth_service
from app.services.ad_client import AdError, AdRejected, create_ad_user


class FakeSession:
    """Pretends to be the domain controller: keeps the script and gives a fixed answer."""

    def __init__(self, answer):
        self.answer, self.scripts = answer, []

    def run_ps(self, script):
        self.scripts.append(script)
        return SimpleNamespace(std_out=self.answer.encode() + b"\r\n", std_err=b"")


class CreateAdUserTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(settings, "ad_enabled", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_off_does_nothing(self):
        session = FakeSession("OK")
        with patch.object(settings, "ad_enabled", False):
            create_ad_user("newuser", "Lab12345!", session)
        self.assertEqual(session.scripts, [])

    def test_password_is_never_pasted_as_code(self):
        session = FakeSession("OK")
        password = "Ab1'; Remove-Item C:\\"
        create_ad_user("newuser", password, session)
        script = session.scripts[0]
        self.assertNotIn(password, script)
        self.assertIn(base64.b64encode(password.encode()).decode(), script)
        self.assertIn("$name = 'newuser'", script)

    def test_bad_usernames_never_reach_the_dc(self):
        session = FakeSession("OK")
        for name in ("a'; exit", "with space", "x" * 21, "אופקאופק", "newuser\n"):
            with self.assertRaises(AdRejected):
                create_ad_user(name, "Lab12345!", session)
        self.assertEqual(session.scripts, [])

    def test_answers(self):
        for answer in ("EXISTS", "WEAK"):
            with self.assertRaises(AdRejected):
                create_ad_user("newuser", "Lab12345!", FakeSession(answer))
        for answer in ("ERROR no such group", ""):
            with self.assertRaises(AdError) as caught:
                create_ad_user("newuser", "Lab12345!", FakeSession(answer))
            self.assertNotIsInstance(caught.exception, AdRejected)

    def test_script_fits_the_windows_command_line(self):
        session = FakeSession("OK")
        create_ad_user("x" * 20, "א" * 50, session)
        encoded = base64.b64encode(session.scripts[0].encode("utf_16_le"))
        self.assertLess(len(encoded), 8000)  # cmd.exe stops at 8191


class RegisterTest(unittest.TestCase):
    def register(self, error=None):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.first.return_value = None
        with patch.object(auth_service, "create_ad_user", side_effect=error), \
             patch.object(auth_service, "create_default_labels"):
            try:
                auth_service.register_user(db, UserCreate(username="newuser", password="Lab12345!"))
                return db, None
            except HTTPException as e:
                return db, e.status_code

    def test_saved_only_when_ad_worked(self):
        db, code = self.register()
        self.assertIsNone(code)
        db.commit.assert_called_once()

        for error, expected in ((AdRejected("weak"), 400), (AdError("down"), 502)):
            db, code = self.register(error)
            self.assertEqual(code, expected)
            db.commit.assert_not_called()
            db.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
