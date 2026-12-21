"""
Keeps TennisEdge's results database safe while the app runs on Streamlit Community Cloud.

Streamlit's servers don't keep files when the app restarts or wakes from sleep, so the database
is saved into your own GitHub repository, on a separate branch called "data", every few minutes,
and loaded back when the app starts. The separate branch matters: saving to the branch Streamlit
deploys from would make Streamlit restart the app on every save.
"""
import base64
import hashlib
import os
import sqlite3
import time

import requests

API = "https://api.github.com"


class Store:
    def __init__(self, token, repo, branch="data", path="tennis_edge.db"):
        self.token, self.repo, self.branch, self.path = token, repo, branch, path
        self.sha = None              # GitHub's id of the saved file, needed to overwrite it
        self.last_hash = None
        self.last_backup = None
        self.last_error = ""

    @classmethod
    def from_secrets(cls, secrets):
        try:
            token = secrets.get("GITHUB_TOKEN")
            repo = secrets.get("GITHUB_REPO")
        except Exception:
            return None
        if not token or not repo:
            return None
        return cls(token, repo, secrets.get("DATA_BRANCH", "data"))

    def _h(self, raw=False):
        return {"Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def ensure_branch(self):
        r = requests.get(f"{API}/repos/{self.repo}/branches/{self.branch}", headers=self._h(), timeout=30)
        if r.status_code == 200:
            return
        if r.status_code != 404:
            raise RuntimeError(f"GitHub answered {r.status_code} checking the '{self.branch}' branch: {r.text[:150]}")
        repo = requests.get(f"{API}/repos/{self.repo}", headers=self._h(), timeout=30)
        repo.raise_for_status()
        default = repo.json()["default_branch"]
        ref = requests.get(f"{API}/repos/{self.repo}/git/ref/heads/{default}", headers=self._h(), timeout=30)
        ref.raise_for_status()
        made = requests.post(f"{API}/repos/{self.repo}/git/refs", headers=self._h(), timeout=30,
                             json={"ref": f"refs/heads/{self.branch}", "sha": ref.json()["object"]["sha"]})
        if made.status_code not in (200, 201, 422):    # 422 = someone created it at the same moment
            raise RuntimeError(f"could not create the '{self.branch}' branch: {made.status_code} {made.text[:150]}")

    def restore(self, dest):
        """Download the saved database. Returns a message for the activity log."""
        self.ensure_branch()
        url = f"{API}/repos/{self.repo}/contents/{self.path}"
        meta = requests.get(url, params={"ref": self.branch}, headers=self._h(), timeout=30)
        if meta.status_code == 404:
            return "No saved results in GitHub yet - starting a fresh paper test."
        meta.raise_for_status()
        self.sha = meta.json()["sha"]
        raw = requests.get(url, params={"ref": self.branch}, headers=self._h(raw=True), timeout=60)
        raw.raise_for_status()
        with open(dest, "wb") as f:
            f.write(raw.content)
        self.last_hash = hashlib.sha256(raw.content).hexdigest()
        return f"Loaded saved results from GitHub ({len(raw.content) / 1024:.0f} KB)."

    def save(self, data):
        h = hashlib.sha256(data).hexdigest()
        if h == self.last_hash:
            return False
        url = f"{API}/repos/{self.repo}/contents/{self.path}"
        body = {"message": "TennisEdge results backup", "branch": self.branch,
                "content": base64.b64encode(data).decode()}
        for attempt in range(2):
            if self.sha:
                body["sha"] = self.sha
            r = requests.put(url, headers=self._h(), json=body, timeout=60)
            if r.status_code in (200, 201):
                self.sha = r.json()["content"]["sha"]
                self.last_hash, self.last_backup = h, time.time()
                return True
            if r.status_code in (409, 422) and attempt == 0:     # our copy of the file id is stale: refresh it
                m = requests.get(url, params={"ref": self.branch}, headers=self._h(), timeout=30)
                self.sha = m.json().get("sha") if m.status_code == 200 else None
                continue
            raise RuntimeError(f"GitHub backup failed: {r.status_code} {r.text[:150]}")
        return False


def snapshot(conn, lock, db_path):
    """A consistent copy of the live database, as bytes."""
    tmp = db_path + ".snapshot"
    with lock:
        dst = sqlite3.connect(tmp)
        conn.backup(dst)
        dst.close()
    with open(tmp, "rb") as f:
        data = f.read()
    os.remove(tmp)
    return data


def backup_loop(store, get_conn, lock, db_path, log, every=600):
    while True:
        time.sleep(every)
        try:
            if store.save(snapshot(get_conn(), lock, db_path)):
                store.last_error = ""
        except Exception as e:
            store.last_error = str(e)
            log(f"results backup to GitHub failed (will retry): {e}", "warn")
