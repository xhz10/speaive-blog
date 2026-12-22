#!/usr/bin/python3 -I
"""Install outside the checkout. SSH supplies only a deployment request on stdin."""
import fcntl
import http.client
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

APP = Path("/srv/speaive-blog/app")
STATE = Path("/var/lib/speaive-deploy")
REPO = "xhz10/speaive-blog"
REPO_ID = 1320277344
WORKFLOW_ID = 464081607
UP = "/usr/local/libexec/speaive-up"
CONFIG = APP / ".env"
PROJECT = "speaive-blog"
VOLUME = PROJECT + "_postgres_data"
APPS = ("backend", "frontend")
# Pin the reviewed service definitions, including their build contexts and mounts.
COMPOSE_BLOBS = {
    "docker-compose.yml": "29da0e5bdae0608bfb779b9814d9b14c4a1013d7",
    "docker-compose.override.yml": "09ccc837a10a3e6a66e96703c7c6c05c28b4810e",
}
ORIGIN = f"https://github.com/{REPO}.git"
SHA = r"[0-9a-f]{40}"
REQUEST = re.compile(rf"deploy ({SHA}) ([1-9][0-9]{{0,19}}) ([1-9][0-9]{{0,8}})")
CHECKS = {"Frontend", "Backend", "Deployment rehearsal", "Release gate"}


class Refused(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def github(path):
    connection = http.client.HTTPSConnection("api.github.com", timeout=15)
    try:
        connection.request("GET", f"/repos/{REPO}/actions/runs/{path}", headers={
            "User-Agent": "speaive-release",
            "X-GitHub-Api-Version": "2022-11-28",
            "Cache-Control": "no-cache",
            "Accept": "application/vnd.github+json",
        })
        response = connection.getresponse()
        require(response.status == 200, "GitHub run verification unavailable")
        return json.loads(response.read(2_000_000))
    finally:
        connection.close()


def verify_run(sha, run, attempt):
    path = f"{run}/attempts/{attempt}"
    info = github(path)
    event = info.get("event")
    require(info.get("id") == int(run) and info.get("run_attempt") == int(attempt)
            and info.get("repository", {}).get("id") == REPO_ID
            and info.get("head_repository", {}).get("id") == REPO_ID
            and info.get("workflow_id") == WORKFLOW_ID
            and info.get("path") == ".github/workflows/ci.yml"
            and event in ("push", "workflow_dispatch")
            and info.get("head_branch") == "main" and info.get("head_sha") == sha
            and info.get("status") == "in_progress" and info.get("conclusion", False) is None,
            "wrong or inactive run")
    data = github(path + "/jobs")
    jobs = data.get("jobs", [])
    deployment = f"Deploy production ({event} refs/heads/main)"
    require(data.get("total_count") == len(jobs) == len(CHECKS) + 1
            and {job.get("name") for job in jobs} == CHECKS | {deployment},
            "unexpected jobs, rerun all jobs")
    for job in jobs:
        require(job.get("head_sha") == sha and job.get("run_id") == int(run)
                and job.get("head_branch") == "main" and job.get("run_attempt") == int(attempt),
                "wrong job revision")
        if job["name"] in CHECKS:
            require(job.get("status") == "completed" and job.get("conclusion") == "success",
                    "checks not successful")
        else:
            require(job.get("status") == "in_progress" and job.get("conclusion", False) is None,
                    "deployment job not running")


def execute(*command, timeout=120):
    # Never forward arbitrary git, build or Compose output to the SSH client.
    result = subprocess.run(command, cwd=APP, stdin=subprocess.DEVNULL, timeout=timeout,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    require(result.returncode == 0, f"{command[0]} failed")
    return result.stdout.decode().strip()


def git(*args):
    return execute("git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=", *args)


def safe_tree(sha):
    require(re.fullmatch(SHA, sha), "invalid commit")
    entries = git("ls-tree", "-z", "--name-only", sha).split("\0")
    require(not {".env", ".secrets", ".data"}.intersection(entries)
            and all(not name.startswith(".env.") or name == ".env.example" for name in entries),
            "protected host path in commit")


def checkout_head():
    metadata = APP / ".git"
    require(APP.resolve() == APP and metadata.is_dir() and not metadata.is_symlink()
            and git("rev-parse", "--show-toplevel") == str(APP)
            and git("symbolic-ref", "HEAD") == "refs/heads/main", "wrong checkout")
    require(git("remote", "get-url", "origin") == ORIGIN, "unexpected origin")
    head = git("rev-parse", "HEAD")
    safe_tree(head)
    require(not any((metadata / item).exists() for item in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge",
        "sequencer", "index.lock")), "Git operation in progress")
    # status alone can hide edits under assume-unchanged or skip-worktree.
    require(all(entry.startswith("H ") for entry in git("ls-files", "-v", "-z").split("\0")
                if entry), "hidden index entries")
    require(not git("status", "--porcelain=v1", "-z", "--untracked-files=normal",
                    "--ignore-submodules=none"), "dirty checkout")
    return head


def main_tip():
    git("fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
        ORIGIN, "refs/heads/main:refs/speaive/verified-main")
    return git("rev-parse", "--verify", "refs/speaive/verified-main^{commit}")


def snapshot(sha, root):
    """Write only regular Git blobs, without worktree filters or archive attributes."""
    safe_tree(sha)
    entries = {}
    for entry in git("ls-tree", "-r", "-z", sha).split("\0"):
        if not entry:
            continue
        spec, name = entry.split("\t", 1)
        mode, kind, oid = spec.split()
        require(mode in ("100644", "100755") and kind == "blob"
                and not name.startswith("/") and ".." not in Path(name).parts,
                "unsafe build input")
        entries[name] = (mode, oid)
    for name, expected in COMPOSE_BLOBS.items():
        require(name in entries and entries[name][1] == expected, "unreviewed Compose definition")

    # One batch for the whole tree, including binary assets. Never run git checkout.
    ids = "".join(oid + "\n" for _, oid in entries.values()).encode()
    batch = subprocess.run(["git", "cat-file", "--batch"], input=ids, cwd=APP, timeout=120,
                           stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True)
    blobs = io.BytesIO(batch.stdout)
    root.mkdir(mode=0o700)
    for name, (mode, oid) in entries.items():
        actual, kind, size = blobs.readline().decode().split()
        content = blobs.read(int(size))
        require(actual == oid and kind == "blob" and len(content) == int(size)
                and blobs.read(1) == b"\n", "incomplete build input")
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(content)
        path.chmod(0o755 if mode == "100755" else 0o644)


def inspect(container, field):
    # Never request full container metadata, which includes environment values.
    return json.loads(execute("docker", "container", "inspect", "--format",
                              "{{json ." + field + "}}", container))


def host_layout(expected=None, recovery=False, images=None):
    rows = execute("docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}",
                   "--format", '{{.Label "com.docker.compose.service"}} {{.ID}}').splitlines()
    containers = dict(row.split() for row in rows)
    require(len(containers) == len(rows) and "postgres" in containers
            and set(containers) <= {"postgres", *APPS}
            and (recovery or len(containers) == 3), "wrong Compose services")
    db = containers["postgres"]
    volumes = inspect(db, "Mounts")
    require(len(volumes) == 1 and volumes[0]["Type"] == "volume"
            and volumes[0]["Name"] == VOLUME and volumes[0]["RW"] is True
            and volumes[0]["Destination"] == "/var/lib/postgresql/data"
            and inspect(db, "State.Health.Status") == "healthy", "wrong database or unhealthy")

    layout = dict(expected or {})
    if "backend" in containers:
        backend = containers["backend"]
        mounts = inspect(backend, "Mounts")
        require(len(mounts) == 2, "wrong backend mounts")
        for key, dest, writable in (("data", "/data", True), ("keys", "/run/content-secrets", False)):
            matches = [m for m in mounts if m["Type"] == "bind" and m["Destination"] == dest
                       and m["RW"] is writable]
            require(len(matches) == 1, "wrong bind mount")
            layout[key] = matches[0]["Source"]
        layout["user"] = inspect(backend, "Config.User")
    if "frontend" in containers:
        ports = inspect(containers["frontend"], "HostConfig.PortBindings")
        require(set(ports) == {"4321/tcp"} and len(ports["4321/tcp"]) == 1
                and ports["4321/tcp"][0]["HostIp"] == "127.0.0.1", "unexpected frontend binding")
        layout["port"] = ports["4321/tcp"][0]["HostPort"]
    require(re.fullmatch(r"[1-9][0-9]{0,4}", layout["port"]) and int(layout["port"]) <= 65535
            and re.fullmatch(r"[0-9]+:[0-9]+", layout["user"]), "unexpected runtime settings")
    for key in ("data", "keys"):
        path = Path(layout[key])
        require(re.fullmatch(r"/[A-Za-z0-9._/-]+", layout[key])
                and str(path) == layout[key] and ".." not in path.parts
                and path not in (APP, STATE) and STATE not in path.parents
                and path not in APP.parents and path not in STATE.parents, "unsafe host path")
    data, keys = Path(layout["data"]), Path(layout["keys"])
    require(data != keys and data not in keys.parents and keys not in data.parents
            and (expected is None or layout == expected),
            "host layout changed")
    if images:
        for service in APPS:
            require(inspect(containers[service], "Image") == images[service]
                    and inspect(containers[service], "State.Health.Status") == "healthy",
                    "running image mismatch")
    return layout


def overlay(sha, layout):
    services = {
        service: {"image": f"{PROJECT}-{service}:{sha}",
                  "build": {"labels": {"org.opencontainers.image.revision": sha}}}
        for service in APPS
    }
    services["backend"]["volumes"] = [
        {"type": "bind", "source": layout[key], "target": dest, "read_only": key == "keys",
         "bind": {"create_host_path": False}}
        for key, dest in (("data", "/data"), ("keys", "/run/content-secrets"))
    ]
    return {"services": services, "volumes": {"postgres_data": {"external": True, "name": VOLUME}}}


def compose(root, layout, phase):
    uid, gid = layout["user"].split(":")
    env = dict(os.environ, SPEAIVE_DEPLOY_CONFIG=str(CONFIG),
               SPEAIVE_DEPLOY_OVERLAY=str(root.parent / "release.json"),
               SPEAIVE_DATA_DIR=layout["data"], SPEAIVE_CONTENT_SECRET_DIR=layout["keys"],
               SPEAIVE_RUNTIME_UID=uid, SPEAIVE_RUNTIME_GID=gid, SPEAIVE_PORT=layout["port"])
    with subprocess.Popen([UP, "--release", phase], cwd=root, env=env, start_new_session=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as child:
        try:
            require(child.wait(timeout=1800 if phase == "build" else 360) == 0, "Compose failed")
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            raise Refused("Compose failed") from None


def healthy(port):
    for retry in range(6):
        connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
        try:
            connection.request("GET", "/api/health")
            response = connection.getresponse()
            if response.status == 200 and json.loads(response.read(4096)) == {"status": "ok"}:
                return
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            connection.close()
        if retry < 5:
            time.sleep(2)
    raise Refused("health check failed")


def record(state):
    temporary = STATE / "release.tmp"
    with temporary.open("w") as file:
        json.dump(state, file)
        file.write("\n")
        file.flush()
        os.fsync(file)
    temporary.replace(STATE / "release.json")


def authorize(target, run, attempt):
    verify_run(target, run, attempt)
    require(target == main_tip(), "stale revision")


def apply(state, target, request=None):
    rollback = request is None
    layout = state["layout"]
    current = None if rollback else state["images"]
    host_layout(layout, recovery=rollback, images=current)
    with tempfile.TemporaryDirectory(dir=STATE) as temp:
        root = Path(temp) / "source"
        snapshot(target, root)
        config = overlay(target, layout)
        (root.parent / "release.json").write_text(json.dumps(config))
        compose(root, layout, "build")
        images = {}
        for service in APPS:
            tag = config["services"][service]["image"]
            images[service] = execute("docker", "image", "inspect", "--format", "{{.Id}}", tag)
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", images[service]), "missing built image")

        # Final admission under the same lock. Never switch on a stale build.
        host_layout(layout, recovery=rollback, images=current)
        if request:
            authorize(*request)
        require(checkout_head() == state["checkout"], "checkout changed during build")
        state.update(previous=None if rollback else state["head"], head=target,
                     latest=state["latest"] if rollback else target, images=images,
                     phase="rolling-back" if rollback else "pending")
        record(state)
        compose(root, layout, "start")
        host_layout(layout, images=images)
        healthy(layout["port"])
        require(checkout_head() == state["checkout"], "checkout changed during startup")
        record(dict(state, phase="healthy"))


def release(args, request):
    match = REQUEST.fullmatch(request)
    require(args or match, "invalid deployment request")
    source = checkout_head()
    state_file = STATE / "release.json"
    if args == ["init", source]:
        require(not state_file.exists(), "already initialized")
        git("merge-base", "--is-ancestor", source, main_tip())
        with tempfile.TemporaryDirectory(dir=STATE) as temp:
            snapshot(source, Path(temp) / "source")  # Ensure a rollback can use this tree.
        layout = host_layout()
        healthy(layout["port"])
        record(dict(checkout=source, layout=layout, head=source, latest=source,
                    previous=None, phase="healthy", images=None))
        return source

    require(state_file.is_file(), "initialize on the host first")
    state = json.loads(state_file.read_text())
    head, latest = state["head"], state["latest"]
    require(state["checkout"] == source and re.fullmatch(SHA, latest)
            and re.fullmatch(SHA, head), "state mismatch")
    if args:
        # Only the local operator can supply argv. Never accept a rollback via SSH.
        require(len(args) == 3 and args[0] == "rollback" and args[1] == latest
                and re.fullmatch(SHA, args[2]), "invalid local operation")
        target = args[2]
        if state["phase"] == "rolling-back":
            require(target == head, "wrong rollback retry")
        else:
            require(head == latest and target == state["previous"]
                    and state["phase"] in ("pending", "healthy"), "not the previous release")
        git("merge-base", "--is-ancestor", target, latest)
        apply(state, target)
        return target

    require(state["phase"] == "healthy", "unresolved release")
    target, run, attempt = match.groups()
    require(target != latest or head == latest, "reverted revision")
    authorize(target, run, attempt)
    git("merge-base", "--is-ancestor", latest, target)
    if target == head:
        host_layout(state["layout"], images=state["images"])
        healthy(state["layout"]["port"])
    else:
        apply(state, target, match.groups())
    return target


def locked_release(args, request):
    with (STATE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("release busy") from None
        return release(args, request)


def main():
    os.umask(0o077)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", HOME="/var/lib/blog-app", LC_ALL="C.UTF-8",
                      GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                      GIT_CONFIG_GLOBAL="/dev/null", GIT_NO_REPLACE_OBJECTS="1")
    try:
        args = sys.argv[1:]
        request = "" if args else sys.stdin.buffer.read(96).decode("ascii")
        sha = locked_release(args, request)
    except Refused as error:
        sys.exit(str(error))
    except (OSError, subprocess.SubprocessError, ValueError, http.client.HTTPException,
            TypeError, KeyError, AttributeError):
        sys.exit("release verification or host failure")
    print(f"healthy {sha}")


if __name__ == "__main__":
    main()
