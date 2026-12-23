
import time
from urllib.parse import quote

import requests
import urllib3

from app.core.config import settings


class OntapError(Exception):
    pass


class OntapClient:
    def __init__(self, host: str, user: str, password: str, verify_ssl: bool = False, svm: str = "SVM-1"):
        self.base_url = f"https://{host}/api"
        self.svm = svm
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = verify_ssl
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self._svm_uuid: str | None = None

    # --- low level ---

    def _request(self, method: str, path: str, ok_statuses: tuple[int, ...] = (), **kwargs) -> requests.Response:
        try:
            response = self.session.request(method, self.base_url + path, timeout=30, **kwargs)
        except requests.RequestException as e:
            raise OntapError(f"can't reach ONTAP at {self.base_url}: {e}") from e
        if response.status_code >= 400 and response.status_code not in ok_statuses:
            raise OntapError(f"{method} {path} failed ({response.status_code}): {response.text}")
        return response

    def _wait_for_job(self, response: requests.Response, timeout_seconds: int = 120) -> None:
        # ONTAP answers 202 for slow operations (like volume create) and hands back a job to poll
        if response.status_code != 202:
            return
        job_uuid = response.json()["job"]["uuid"]
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            job = self._request("GET", f"/cluster/jobs/{job_uuid}").json()
            if job["state"] == "success":
                return
            if job["state"] == "failure":
                raise OntapError(f"ONTAP job failed: {job.get('message')}")
            time.sleep(1)
        raise OntapError(f"ONTAP job {job_uuid} did not finish in {timeout_seconds}s")

    def svm_uuid(self) -> str:
        # share ACL urls are keyed by the SVM's uuid, not its name
        if self._svm_uuid is None:
            records = self._request("GET", "/svm/svms", params={"name": self.svm, "fields": "uuid"}).json()["records"]
            if not records:
                raise OntapError(f"SVM {self.svm} not found")
            self._svm_uuid = records[0]["uuid"]
        return self._svm_uuid

    # --- volumes ---

    def volume_exists(self, name: str) -> bool:
        body = self._request("GET", "/storage/volumes", params={"name": name, "svm.name": self.svm}).json()
        return body["num_records"] > 0

    def create_volume(self, name: str, junction_path: str, aggregate: str, size_mb: int) -> None:
        response = self._request("POST", "/storage/volumes", params={"return_timeout": 60}, json={
            "name": name,
            "svm": {"name": self.svm},
            "aggregates": [{"name": aggregate}],
            "size": size_mb * 1024 * 1024,
            "nas": {"path": junction_path, "security_style": "ntfs"},
            "autosize": {"mode": "off"},  # the size is the task's hard limit (quota)
            "guarantee": {"type": "none"},  # thin: takes space only for real files, since every task has a volume
        })
        self._wait_for_job(response)

    def volume_uuid(self, name: str) -> str | None:
        # snapshot urls are keyed by the volume's uuid, not its name
        records = self._request("GET", "/storage/volumes", params={"name": name, "svm.name": self.svm, "fields": "uuid"}).json()["records"]
        return records[0]["uuid"] if records else None

    def volume_space(self, name: str) -> dict | None:
        """size = the limit, used / available = the files' space (ONTAP keeps a
        slice of size as snapshot reserve, so used + available is a bit under size)."""
        records = self._request("GET", "/storage/volumes", params={
            "name": name, "svm.name": self.svm, "fields": "space.size,space.used,space.available",
        }).json()["records"]
        if not records:
            return None
        space = records[0]["space"]
        return {"size": space["size"], "used": space["used"], "available": space["available"]}

    def resize_volume(self, name: str, size_mb: int) -> None:
        uuid = self.volume_uuid(name)
        if uuid is None:
            raise OntapError(f"volume {name} not found")
        response = self._request("PATCH", f"/storage/volumes/{uuid}", params={"return_timeout": 60}, json={"size": size_mb * 1024 * 1024})
        self._wait_for_job(response)

    # --- snapshots ---

    def list_snapshots(self, volume: str) -> list[dict]:
        uuid = self.volume_uuid(volume)
        if uuid is None:
            return []
        records = self._request("GET", f"/storage/volumes/{uuid}/snapshots", params={"fields": "name,create_time"}).json()["records"]
        return [{"name": r["name"], "created_at": r["create_time"]} for r in records]

    def create_snapshot(self, volume: str, snapshot_name: str) -> None:
        uuid = self.volume_uuid(volume)
        if uuid is None:
            raise OntapError(f"volume {volume} not found")
        response = self._request("POST", f"/storage/volumes/{uuid}/snapshots", params={"return_timeout": 60}, json={"name": snapshot_name})
        self._wait_for_job(response)

    # --- cifs shares ---

    def share_exists(self, name: str) -> bool:
        body = self._request("GET", "/protocols/cifs/shares", params={"name": name, "svm.name": self.svm}).json()
        return body["num_records"] > 0

    def create_share(self, name: str, path: str, owner: str) -> None:
        self._request("POST", "/protocols/cifs/shares", json={
            "svm": {"name": self.svm},
            "name": name,
            "path": path,
            "acls": [{"user_or_group": owner, "permission": "full_control", "type": "windows"}],
        })
        # a new share may get the default "Everyone / Full Control" entry - only the owner and participants may stay
        self.remove_share_acl(name, "Everyone")

    def _acl_url(self, share: str, user_or_group: str) -> str:
        return f"/protocols/cifs/shares/{self.svm_uuid()}/{quote(share, safe='')}/acls/{quote(user_or_group, safe='')}/windows"

    def acl_exists(self, share: str, user_or_group: str) -> bool:
        response = self._request("GET", self._acl_url(share, user_or_group), ok_statuses=(404,))
        return response.status_code != 404

    def add_share_acl(self, share: str, user_or_group: str, permission: str) -> None:
        if self.acl_exists(share, user_or_group):
            return
        self._request("POST", f"/protocols/cifs/shares/{self.svm_uuid()}/{quote(share, safe='')}/acls", json={
            "user_or_group": user_or_group,
            "permission": permission,
            "type": "windows",
        })

    def remove_share_acl(self, share: str, user_or_group: str) -> None:
        self._request("DELETE", self._acl_url(share, user_or_group), ok_statuses=(404,))  # already gone is fine


def get_ontap_client() -> OntapClient:
    return OntapClient(
        host=settings.ontap_host,
        user=settings.ontap_user,
        password=settings.ontap_password,
        verify_ssl=settings.ontap_verify_ssl,
        svm=settings.ontap_svm,
    )
