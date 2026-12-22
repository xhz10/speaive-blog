#!/usr/bin/python3 -I
"""Install outside the checkout. SSH supplies only a deployment request on stdin."""
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

APP = Path("/srv/speaive-blog/app")
STATE = Path("/var/lib/speaive-deploy")
REPO = "xhz10/speaive-blog"
REPO_ID = 1320277344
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
    require(info["id"] == int(run) and info["run_attempt"] == int(attempt)
            and info["repository"]["id"] == info["head_repository"]["id"] == REPO_ID
            and info["path"] == ".github/workflows/ci.yml"
            and info["event"] in ("push", "workflow_dispatch")
            and info["head_branch"] == "main" and info["head_sha"] == sha
            and info["status"] == "in_progress", "wrong or inactive run")
    data = github(path + "/jobs")
    jobs = data["jobs"]
    require(data["total_count"] == len(jobs) == len(CHECKS) + 1
            and {job["name"] for job in jobs} == CHECKS | {"Deploy production"},
            "unexpected jobs, rerun all jobs")
    for job in jobs:
        require(job["head_sha"] == sha and job["run_id"] == int(run)
                and job["run_attempt"] == int(attempt), "wrong job revision")
        if job["name"] in CHECKS:
            require(job["status"] == "completed" and job["conclusion"] == "success",
                    "checks not successful")
        else:
            require(job["status"] == "in_progress", "deployment job not running")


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
    git("fetch", "--no-tags", "--no-recurse-submodules", ORIGIN, "refs/heads/main")
    return git("rev-parse", "--verify", "FETCH_HEAD^{commit}")


def healthy():
    # Discover the host port, including installations that override SPEAIVE_PORT.
    binding = execute("docker", "compose", "port", "frontend", "4321")
    match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", binding)
    require(match and int(match[1]) <= 65535, "unexpected frontend binding")
    for retry in range(6):
        connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=5)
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


def record(head, latest, previous, phase):
    data = dict(head=head, latest=latest, previous=previous, phase=phase)
    temporary = STATE / "release.tmp"
    with temporary.open("w") as file:
        json.dump(data, file)
        file.write("\n")
        file.flush()
        os.fsync(file)
    temporary.replace(STATE / "release.json")


def apply(head, target, latest, rollback=False):
    safe_tree(target)
    require(checkout_head() == head, "checkout changed")
    # No reset, clean, arbitrary ref or overwriting ignored files. A failure after
    # switching leaves a durable marker and blocks every unattended update.
    git("checkout", "--no-overwrite-ignore", "-B", "main", target, "--")
    phase = "rolling-back" if rollback else "pending"
    record(target, latest, head, phase)
    require(checkout_head() == target, "switch failed")
    result = subprocess.run(["./scripts/docker-up.sh", "--wait-timeout", "240"], cwd=APP,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    require(result.returncode == 0, "Compose failed")
    healthy()
    require(checkout_head() == target, "checkout changed during build")
    record(target, latest, None if rollback else head, "healthy")


def release(args, request):
    match = REQUEST.fullmatch(request)
    require(args or match, "invalid deployment request")
    head = checkout_head()
    state_file = STATE / "release.json"
    if args == ["init", head]:
        require(not state_file.exists(), "already initialized")
        git("merge-base", "--is-ancestor", head, main_tip())
        healthy()
        record(head, head, None, "healthy")
        return head
    require(state_file.is_file(), "initialize on the host first")
    state = json.loads(state_file.read_text())
    latest = state["latest"]
    require(state["head"] == head and re.fullmatch(SHA, latest), "state mismatch")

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
        apply(head, target, latest, rollback=True)
        return target

    require(state["phase"] == "healthy", "unresolved release")
    target, run, attempt = match.groups()
    require(target != latest or head == latest, "reverted revision")
    verify_run(target, run, attempt)
    require(target == main_tip(), "stale revision")
    git("merge-base", "--is-ancestor", latest, target)
    if target == head:
        healthy()
    else:
        apply(head, target, target)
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
            TypeError, KeyError):
        sys.exit("release verification or host failure")
    print(f"healthy {sha}")


if __name__ == "__main__":
    main()
