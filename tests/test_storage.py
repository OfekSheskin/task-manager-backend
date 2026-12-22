"""Checks the ONTAP share logic without a real cluster: ONTAP is replaced by a fake
that records every REST call. Run: .venv/bin/python -m unittest discover tests
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.core.config import settings
from app.services import storage_service
from app.services.ontap_client import OntapClient, OntapError

MB = 1024 * 1024


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeOntap:
    """Pretends to be the cluster: keeps volumes, shares and ACLs in memory."""

    def __init__(self):
        self.volumes, self.shares, self.calls = set(), {}, []
        self.snapshots = {}  # volume -> list of snapshot names
        self.sizes, self.used = {}, {}  # volume -> bytes
        self.volume_bodies = {}  # volume -> the json it was created with

    def request(self, method, url, params=None, json=None, timeout=None):
        path = url.split("/api", 1)[1]
        self.calls.append((method, path))
        params = params or {}
        if path == "/svm/svms":
            return FakeResponse(body={"records": [{"uuid": "svm-uuid"}]})
        if path == "/storage/volumes" and method == "GET":
            name = params["name"]
            found = name in self.volumes
            record = {"uuid": "uuid-" + name}
            if found and "space" in params.get("fields", ""):
                size = self.sizes.get(name, 500 * MB)
                usable = size * 95 // 100  # 5% snapshot reserve
                used = self.used.get(name, 0)
                record["space"] = {"size": size, "used": used, "available": usable - used}
            return FakeResponse(body={"num_records": int(found), "records": [record] if found else []})
        if path == "/storage/volumes" and method == "POST":
            self.volumes.add(json["name"])
            self.sizes[json["name"]] = json["size"]
            self.volume_bodies[json["name"]] = json
            return FakeResponse(201)
        if path.startswith("/storage/volumes/uuid-"):
            volume = path.split("/")[3].removeprefix("uuid-")
            if path.endswith("/snapshots") and method == "POST":
                self.snapshots.setdefault(volume, []).append(json["name"])
                return FakeResponse(201)
            if path.endswith("/snapshots") and method == "GET":
                names = self.snapshots.get(volume, [])
                return FakeResponse(body={"records": [{"name": n, "create_time": f"2026-12-22T10:00:0{i}+02:00"} for i, n in enumerate(names)]})
            if method == "PATCH":
                self.sizes[volume] = json["size"]
                return FakeResponse(200)
        if path == "/protocols/cifs/shares" and method == "GET":
            return FakeResponse(body={"num_records": int(params["name"] in self.shares)})
        if path == "/protocols/cifs/shares" and method == "POST":
            acls = {a["user_or_group"]: a["permission"] for a in json["acls"]}
            acls["Everyone"] = "full_control"  # what ONTAP adds by default
            self.shares[json["name"]] = acls
            return FakeResponse(201)
        if "/acls" in path:
            parts = path.split("/")  # /protocols/cifs/shares/<svm>/<share>/acls[/<user>/windows]
            share = parts[5]
            acls = self.shares[share]
            if method == "POST":
                acls[json["user_or_group"]] = json["permission"]
                return FakeResponse(201)
            user = parts[7].replace("%5C", "\\")
            if user not in acls:
                return FakeResponse(404)
            if method == "DELETE":
                del acls[user]
            return FakeResponse(200)
        raise AssertionError(f"unexpected call {method} {path}")


def make_client(fake: FakeOntap) -> OntapClient:
    client = OntapClient("lab", "admin", "pw")
    client.session.request = fake.request
    return client


owner = SimpleNamespace(user_id=1, username="ofek")
friend = SimpleNamespace(user_id=2, username="shmuel")
task = SimpleNamespace(task_id=7)


@patch.object(settings, "ontap_enabled", True)
class ShareFolderTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOntap()
        self.client = make_client(self.fake)

    def test_first_share_creates_volume_and_share_with_right_acl(self):
        storage_service.grant_participant(task, owner, friend, self.client)
        self.assertIn("task_7", self.fake.volumes)
        self.assertEqual(self.fake.shares["task_7"], {
            "OFEKLAB\\ofek": "full_control",
            "OFEKLAB\\shmuel": "change",
        })  # Everyone is gone

    def test_second_share_does_not_recreate_folder(self):
        storage_service.grant_participant(task, owner, friend, self.client)
        other = SimpleNamespace(user_id=3, username="snir")
        storage_service.grant_participant(task, owner, other, self.client)
        self.assertEqual(sum(1 for c in self.fake.calls if c == ("POST", "/storage/volumes")), 1)
        self.assertEqual(self.fake.shares["task_7"]["OFEKLAB\\snir"], "change")

    def test_unshare_removes_only_that_participant(self):
        storage_service.grant_participant(task, owner, friend, self.client)
        storage_service.revoke_participant(task, friend, self.client)
        self.assertEqual(self.fake.shares["task_7"], {"OFEKLAB\\ofek": "full_control"})

    def test_ontap_error_is_raised(self):
        self.client.session.request = lambda *a, **k: FakeResponse(500, {"error": "boom"})
        with self.assertRaises(OntapError):
            storage_service.grant_participant(task, owner, friend, self.client)


@patch.object(settings, "ontap_enabled", True)
class SnapshotOnDoneTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOntap()
        self.client = make_client(self.fake)

    def test_done_task_snapshots_its_folder(self):
        storage_service.grant_participant(task, owner, friend, self.client)
        name = storage_service.snapshot_done_task(task, task, self.client)
        self.assertEqual(self.fake.snapshots["task_7"], [name])
        self.assertTrue(name.startswith("done_task7_"))

    def test_done_subtask_snapshots_the_root_folder(self):
        storage_service.grant_participant(task, owner, friend, self.client)
        subtask = SimpleNamespace(task_id=12)
        name = storage_service.snapshot_done_task(task, subtask, self.client)
        self.assertEqual(self.fake.snapshots["task_7"], [name])
        self.assertTrue(name.startswith("done_task12_"))

    def test_task_without_folder_is_skipped(self):
        self.assertIsNone(storage_service.snapshot_done_task(task, task, self.client))
        self.assertEqual(self.fake.snapshots, {})


class DashboardTests(unittest.TestCase):
    def setUp(self):
        enabled = patch.object(settings, "ontap_enabled", True)  # a class decorator wouldn't cover setUp
        enabled.start()
        self.addCleanup(enabled.stop)
        self.fake = FakeOntap()
        self.client = make_client(self.fake)
        task.task_title = "Kitchen"
        storage_service.grant_participant(task, owner, friend, self.client)

    def test_card_shows_limit_usage_and_snapshots(self):
        self.fake.used["task_7"] = 95 * MB
        storage_service.snapshot_done_task(task, task, self.client)
        card = storage_service.task_storage(task, self.client)
        self.assertEqual(card["limit_mb"], 500)
        self.assertEqual(card["used_mb"], 95.0)
        self.assertEqual(card["percent_used"], 20.0)  # 95 of the 475 usable
        self.assertEqual(card["level"], "ok")
        self.assertEqual(len(card["snapshots"]), 1)
        self.assertEqual(card["share_path"], "\\\\SVM1.ofeklab.local\\task_7")

    def test_alert_levels(self):
        self.fake.used["task_7"] = 400 * MB
        self.assertEqual(storage_service.task_storage(task, self.client)["level"], "warning")
        self.fake.used["task_7"] = 460 * MB
        self.assertEqual(storage_service.task_storage(task, self.client)["level"], "critical")

    def test_new_volume_has_a_hard_limit(self):
        self.assertEqual(self.fake.volume_bodies["task_7"]["autosize"], {"mode": "off"})

    def test_raising_the_limit_resizes_the_volume(self):
        storage_service.set_task_limit(task, 1000, self.client)
        self.assertEqual(storage_service.task_storage(task, self.client)["limit_mb"], 1000)

    def test_task_without_folder_has_no_card(self):
        other = SimpleNamespace(task_id=99, task_title="never shared")
        self.assertIsNone(storage_service.task_storage(other, self.client))


class DisabledTests(unittest.TestCase):
    def test_nothing_is_called_when_ontap_is_off(self):
        with patch.object(settings, "ontap_enabled", False):
            fake = FakeOntap()
            storage_service.grant_participant(task, owner, friend, make_client(fake))
            self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
