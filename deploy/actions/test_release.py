"""Offline rehearsal. Only temporary Git repos, dummy SSH/Compose and loopback HTTP."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import release

HERE = Path(__file__).resolve().parent
WORKFLOW = HERE.parents[1] / ".github/workflows/ci.yml"


def executable(path, body):
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o755)


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path, text=True,
                                   stderr=subprocess.PIPE).strip()


class Health(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        code, body = self.server.reply
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body)


class HostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = HTTPServer(("127.0.0.1", 0), Health)
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.app = self.root / "app"
        self.origin = self.root / "source"
        self.state = self.root / "state"
        self.state.mkdir()
        self.config = self.root / "dummy-config"
        self.http.requests = []
        self.ok = (200, b'{"status":"ok"}')
        self.http.reply = self.ok
        env = dict(PATH=f"{self.root}:/usr/bin:/bin", HOME=str(self.root),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")
        for context in (patch.dict(os.environ, env, clear=True),
                        patch.multiple(release, APP=self.app, STATE=self.state,
                                       ORIGIN=str(self.origin), CONFIG=self.config,
                                       UP=str(HERE.parents[1] / "scripts/docker-up.sh")),
                        patch.object(release.time, "sleep", return_value=None)):
            context.start()
            self.addCleanup(context.stop)
        git(self.root, "init", "-b", "main", "source")
        for filename in release.COMPOSE_BLOBS:
            (self.origin / filename).write_bytes((HERE.parents[1] / filename).read_bytes())
        (self.origin / ".gitignore").write_text("host-only/\ntarget/\n")
        self.layout = dict(data=str(self.root / "media"), keys=str(self.root / "protected"),
                           user="1200:1201", port=str(self.http.server_port))
        self.live = {
            "postgres": {"State.Health.Status": "healthy", "Mounts": [
                dict(Type="volume", Name="speaive-blog_postgres_data", RW=True,
                     Destination="/var/lib/postgresql/data")]},
            "backend": {"Config.User": self.layout["user"], "Mounts": [
                dict(Type="bind", Source=self.layout["data"], Destination="/data", RW=True),
                dict(Type="bind", Source=self.layout["keys"], Destination="/run/content-secrets",
                     RW=False)]},
            "frontend": {"HostConfig.PortBindings": {"4321/tcp": [
                dict(HostIp="127.0.0.1", HostPort=self.layout["port"])]}},
        }
        for service in release.APPS:
            self.live[service].update({"State.Health.Status": "healthy", "Image": "sha256:" + "1" * 64})
        real_execute = release.execute

        def fake_execute(*args, **kwargs):
            if args[0] != "docker":
                return real_execute(*args, **kwargs)
            if args[1] == "ps":
                self.assertIn("label=com.docker.compose.project=speaive-blog", args)
                return "\n".join(f"{name} {name}" for name in self.live)
            if args[1] == "container":
                field = args[-2][len("{{json ."):-2]
                return json.dumps(self.live[args[-1]][field])
            self.assertEqual(args[1:3], ("image", "inspect"))
            return "sha256:" + "1" * 64

        docker = patch.object(release, "execute", fake_execute)
        docker.start()
        self.addCleanup(docker.stop)
        # Run the installed script's real release branch against a fake Compose CLI.
        executable(self.root / "docker", """
test "$1 $2 $3 $4 $5" = "compose --project-name speaive-blog --project-directory $PWD"
test "$6 $7 $8 $9" = "--env-file $HOME/dummy-config -f docker-compose.yml"
shift 9
test "$1 $2 $3 $4" = "-f docker-compose.override.yml -f $SPEAIVE_DEPLOY_OVERLAY"
shift 4
test "$PWD" != "$HOME/app"
test ! -e .git
test "$SPEAIVE_RUNTIME_UID:$SPEAIVE_RUNTIME_GID" = "1200:1201"
test "$SPEAIVE_DATA_DIR" = "$HOME/media"
test "$SPEAIVE_CONTENT_SECRET_DIR" = "$HOME/protected"
case "$1" in
  build)
    test "$*" = 'build backend frontend'
    echo "$PWD" >> "$HOME/contexts"
    if test -f "$HOME/change"; then echo changed > "$HOME/app/version"; fi
    test ! -e src/pages/target/local-probe.ts
    test ! -e public/target/local-marker.txt
    cat version >> "$HOME/builds"
    test ! -f "$HOME/fail" ;;
  up)
    test "$*" = 'up --no-build --pull never --no-deps --detach --wait --wait-timeout 240 backend frontend'
    cat version >> "$HOME/starts"
    test ! -f "$HOME/fail-start" ;;
  *) exit 1 ;;
esac
""")
        self.base = self.commit("baseline")
        git(self.root, "clone", str(self.origin), "app")
        self.assertEqual(release.locked_release(["init", self.base], ""), self.base)
        self.tip = self.commit("release")

    def commit(self, text):
        (self.origin / "version").write_text(text + "\n")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-m", text)
        return git(self.origin, "rev-parse", "HEAD")

    def status(self):
        return json.loads((self.state / "release.json").read_text())

    def request(self, sha, event="push", run_changes=None, change_job=None):
        repo = {"id": 1320277344}
        run = dict(id=15, run_attempt=2, status="in_progress", conclusion=None, repository=repo,
                   workflow_id=464081607,
                   head_repository=repo, path=".github/workflows/ci.yml",
                   event=event, head_sha=sha, head_branch="main")
        run.update(run_changes or {})
        jobs = [dict(name=name, head_branch="main", head_sha=sha, run_id=15, run_attempt=2, status="completed",
                     conclusion="success") for name in
                ("Frontend", "Backend", "Deployment rehearsal", f"Release gate ({event} refs/heads/main)")]
        jobs.append(dict(name="Deploy production",
                         head_branch="main", head_sha=sha, run_id=15,
                         run_attempt=2, status="in_progress", conclusion=None))
        if change_job:
            change_job(jobs)
        responses = {"15/attempts/2": run,
                     "15/attempts/2/jobs": dict(total_count=len(jobs), jobs=jobs)}
        with patch.object(release, "github", side_effect=responses.__getitem__):
            return release.locked_release([], f"deploy {sha} 15 2")

    def rollback(self):
        return release.locked_release(["rollback", self.tip, self.base], "")

    def test_push_preserves_host_files_and_duplicate_is_idempotent(self):
        private = self.app / "host-only"
        private.mkdir()
        (private / "media").write_text("untouched")
        self.assertEqual(self.request(self.tip), self.tip)
        self.assertEqual(self.request(self.tip, event="workflow_dispatch"), self.tip)
        self.assertEqual((private / "media").read_text(), "untouched")
        self.assertEqual((self.root / "builds").read_text().splitlines(), ["release"])
        self.assertEqual(self.http.requests, ["/api/health"] * 3)
        self.assertEqual(self.status()["previous"], self.base)

    def test_reject_ssh_commands_before_contacting_github(self):
        for cmd in ("", "rollback " + self.base, "init " + self.base, "deploy main 15 2",
                    f"deploy {self.tip} 15 2\n", f"deploy {self.tip} 15 2;id",
                    f"deploy {self.tip[:8]} 15 2", f"deploy {self.tip} -1 2"):
            with self.subTest(cmd=cmd), self.assertRaises(release.Refused):
                release.locked_release([], cmd)

    def test_reject_wrong_run_and_unverified_jobs(self):
        for change in (dict(event="pull_request"), dict(event="pull_request_target"),
                       dict(head_branch="feature"), dict(head_sha=self.base),
                       dict(run_attempt=1), dict(status="completed"), dict(workflow_id=1),
                       dict(path=".github/workflows/ci.yml@main"), dict(repository={"id": 2}),
                       dict(path=".github/workflows/other.yml"), dict(head_repository={"id": 1})):
            with self.subTest(change=change), self.assertRaises(release.Refused):
                self.request(self.tip, run_changes=change)
        for mutate in (lambda jobs: jobs.pop(1),
                       lambda jobs: jobs[0].update(conclusion="failure"),
                       lambda jobs: jobs[1].update(run_attempt=1),
                       lambda jobs: jobs[1].pop("run_attempt"),
                       lambda jobs: jobs[1].update(head_branch="other"),
                       lambda jobs: jobs[1].update(head_sha=self.base),
                       lambda jobs: jobs[3].update(name="Release gate (push refs/tags/main)"),
                       lambda jobs: jobs[3].update(name="Release gate (workflow_dispatch refs/heads/main)"),
                       lambda jobs: jobs[3].update(name="Release gate"),
                       lambda jobs: jobs[-1].update(status="skipped")):
            with self.assertRaises(release.Refused):
                self.request(self.tip, change_job=mutate)
        self.assertFalse((self.root / "builds").exists())

    def test_dirty_untracked_staged_wrong_branch_and_origin(self):
        version = self.app / "version"
        dirty = self.app / "extra"
        dirty.write_text("user work")
        with self.assertRaisesRegex(release.Refused, "dirty"):
            self.request(self.tip)
        dirty.unlink()
        version.write_text("user work")
        with self.assertRaisesRegex(release.Refused, "dirty"):
            self.request(self.tip)
        git(self.app, "add", "version")
        with self.assertRaisesRegex(release.Refused, "dirty"):
            self.request(self.tip)
        self.assertEqual(version.read_text(), "user work")
        git(self.app, "restore", "--staged", "--worktree", "version")
        git(self.app, "switch", "-c", "other")
        with self.assertRaisesRegex(release.Refused, "checkout"):
            self.request(self.tip)
        git(self.app, "switch", "main")
        git(self.app, "remote", "set-url", "origin", str(self.root))
        with self.assertRaisesRegex(release.Refused, "origin"):
            self.request(self.tip)

    def test_stale_and_diverged_tips(self):
        self.commit("newer")
        with self.assertRaisesRegex(release.Refused, "stale"):
            self.request(self.tip)
        git(self.origin, "switch", "--orphan", "unrelated")
        other = self.commit("other")
        git(self.origin, "branch", "-M", "main")
        with self.assertRaises(release.Refused):
            self.request(other)
        self.assertEqual(git(self.app, "rev-parse", "HEAD"), self.base)

    def test_reject_hidden_local_edits(self):
        git(self.app, "update-index", "--assume-unchanged", "version")
        (self.app / "version").write_text("local")
        self.assertEqual(git(self.app, "status", "--porcelain"), "")
        with self.assertRaisesRegex(release.Refused, "hidden index"):
            self.request(self.tip)
        self.assertEqual((self.app / "version").read_text(), "local")

    def test_no_overwrite_of_ignored_files(self):
        for path in (self.app, self.origin):
            (path / "host-only").mkdir()
            (path / "host-only/media").write_text(path.name)
        git(self.origin, "add", "-f", "host-only/media")
        collision = self.commit("collision")
        self.assertEqual(self.request(collision), collision)
        self.assertEqual((self.app / "host-only/media").read_text(), "app")

    def test_reserved_names_never_enter_checkout(self):
        for name in (".env", ".env.production", ".data", ".secrets"):
            with self.subTest(name=name), patch.object(release, "git", return_value=name + "\0"):
                with self.assertRaisesRegex(release.Refused, "protected"):
                    release.safe_tree(self.tip)

    def test_local_only_rollback_of_healthy_release(self):
        self.request(self.tip)
        with self.assertRaises(release.Refused):
            release.locked_release([], f"rollback {self.tip} {self.base}")
        self.assertEqual(self.rollback(), self.base)
        self.assertEqual(self.status()["phase"], "healthy")
        self.assertEqual(self.status()["head"], self.base)
        self.assertEqual(self.status()["latest"], self.tip)
        self.assertIsNone(self.status()["previous"])
        with self.assertRaises(release.Refused):
            self.rollback()

    def test_concurrent_request_cannot_interrupt_active_deploy(self):
        entered, resume = threading.Event(), threading.Event()
        original = release.apply

        def blocked(*args):
            entered.set()
            self.assertTrue(resume.wait(10))
            original(*args)

        with patch.object(release, "apply", blocked), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.request, self.tip)
            self.assertTrue(entered.wait(10))
            try:
                with self.assertRaisesRegex(release.Refused, "busy"):
                    release.locked_release([], f"deploy {self.tip} 15 2")
            finally:
                resume.set()
            self.assertEqual(first.result(), self.tip)

    def test_health_failure_blocks_until_local_rollback_then_rejects_replay(self):
        self.http.reply = (503, b'{"status":"error"}')
        with self.assertRaisesRegex(release.Refused, "health"):
            self.request(self.tip)
        self.assertEqual(self.status()["phase"], "pending")
        with self.assertRaises(release.Refused):
            self.request(self.tip)
        with self.assertRaises(release.Refused):
            release.locked_release(["rollback", self.tip, self.tip], "")
        with self.assertRaisesRegex(release.Refused, "health"):
            self.rollback()
        self.assertEqual(self.status()["phase"], "rolling-back")
        self.http.reply = self.ok
        self.assertEqual(self.rollback(), self.base)
        self.assertEqual(git(self.app, "rev-parse", "HEAD"), self.base)
        with self.assertRaisesRegex(release.Refused, "reverted"):
            self.request(self.tip)
        fixed = self.commit("fix")
        self.assertEqual(self.request(fixed), fixed)
        self.assertEqual(self.status()["previous"], self.base)

    def test_build_failure_never_switches_and_failed_start_can_roll_back(self):
        (self.root / "fail").touch()
        with self.assertRaisesRegex(release.Refused, "Compose"):
            self.request(self.tip)
        self.assertFalse((self.root / "starts").exists())
        self.assertEqual(self.status()["head"], self.base)
        (self.root / "fail").unlink()
        (self.root / "fail-start").touch()
        with self.assertRaisesRegex(release.Refused, "Compose"):
            self.request(self.tip)
        self.assertEqual(self.status()["phase"], "pending")
        (self.root / "fail-start").unlink()
        del self.live["backend"]
        with self.assertRaisesRegex(release.Refused, "services"):
            self.rollback()
        self.assertEqual(self.status()["phase"], "rolling-back")

    def test_worktree_changes_during_build_prevent_start(self):
        (self.root / "change").touch()
        with self.assertRaisesRegex(release.Refused, "dirty"):
            self.request(self.tip)
        self.assertEqual((self.root / "builds").read_text(), "release\n")
        self.assertEqual((self.app / "version").read_text(), "changed\n")
        self.assertFalse((self.root / "starts").exists())
        self.assertEqual(self.status()["head"], self.base)

    def test_recheck_run_and_main_after_build(self):
        original = release.compose

        def advance(*args):
            original(*args)
            self.commit("new main")

        with patch.object(release, "compose", advance), self.assertRaisesRegex(release.Refused, "stale"):
            self.request(self.tip)
        newer = git(self.origin, "rev-parse", "HEAD")
        with patch.object(release, "verify_run", side_effect=[None, release.Refused("inactive")]):
            with self.assertRaisesRegex(release.Refused, "inactive"):
                self.request(newer)
        self.assertFalse((self.root / "starts").exists())
        self.assertEqual(self.status()["head"], self.base)

    def test_ignored_inputs_absent_on_release_and_rollback(self):
        for name in ("src/pages/target/local-probe.ts", "public/target/local-marker.txt"):
            path = self.app / name
            path.parent.mkdir(parents=True)
            path.write_text("ignored")
        self.assertEqual(git(self.app, "status", "--porcelain"), "")
        self.request(self.tip)
        self.rollback()
        self.assertEqual((self.root / "builds").read_text().splitlines(), ["release", "baseline"])
        contexts = (self.root / "contexts").read_text().splitlines()
        self.assertEqual(len(set(contexts)), 2)
        self.assertTrue(all(not Path(path).exists() for path in contexts))
        self.assertEqual((self.app / "version").read_text(), "baseline\n")
        self.assertEqual((self.app / "public/target/local-marker.txt").read_text(), "ignored")

    def test_reject_unreviewed_topology_and_host_drift(self):
        (self.origin / "docker-compose.yml").write_text("services: {}")
        with self.assertRaisesRegex(release.Refused, "unreviewed"):
            self.request(self.commit("change services"))
        with patch.dict(self.live["backend"]["Mounts"][0], Source="/other"):
            with self.assertRaisesRegex(release.Refused, "layout"):
                release.host_layout(self.layout)
        with patch.dict(self.live["postgres"]["Mounts"][0], Name="different"):
            with self.assertRaisesRegex(release.Refused, "database"):
                release.host_layout(self.layout)
        self.assertFalse((self.root / "builds").exists())

    def test_old_running_image_cannot_pass_health(self):
        self.live["backend"]["Image"] = "sha256:" + "2" * 64
        with self.assertRaisesRegex(release.Refused, "image mismatch"):
            self.request(self.tip)
        self.assertEqual(self.status()["phase"], "pending")

    def test_health_rejects_redirect_or_false_success(self):
        for reply in ((302, b""), (200, b"<html>"), (200, b'{"status":"error"}')):
            self.http.reply = reply
            with self.assertRaisesRegex(release.Refused, "health"):
                release.healthy(self.layout["port"])
        self.live["frontend"]["HostConfig.PortBindings"]["4321/tcp"][0]["HostIp"] = "0.0.0.0"
        with self.assertRaisesRegex(release.Refused, "binding"):
            release.host_layout(self.layout)


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use the runner's bundled Ruby YAML parser, without installing dependencies.
        cls.workflow = json.loads(subprocess.check_output([
            "ruby", "-rjson", "-ryaml", "-e", "puts JSON.generate(YAML.safe_load(STDIN.read))"
        ], input=WORKFLOW.read_bytes()))
        cls.jobs = cls.workflow["jobs"]

    def test_job_isolation_and_dependencies(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        for name, job in self.jobs.items():
            if name != "production":
                self.assertNotIn("environment", job)
                self.assertNotIn("secrets.", str(job))
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"^actions/[\w-]+@[0-9a-f]{40}$")
        prod = self.jobs["production"]
        self.assertEqual(prod["permissions"], {})
        self.assertEqual(prod["environment"], "production")
        self.assertFalse(prod["concurrency"]["cancel-in-progress"])
        self.assertEqual(set(prod["needs"]), {"frontend", "backend", "rehearsal", "gate"})
        self.assertIn("needs.gate.outputs.approved == 'true'", prod["if"])
        self.assertNotIn("uses", str(prod["steps"]))

    def test_production_shell_uses_pinned_host_and_requires_exact_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable(root / "ssh", """
printf '%s\\n' "$@" > "$TMPDIR/args"
test -z "${DEPLOY_KEY-}${HOST_KEY-}"
test "$RESPONSE" != failed || { echo 'health check failed' >&2; exit 1; }
echo "$RESPONSE"
""")
            sha = "a" * 40
            env = dict(PATH=f"{tmp}:/usr/bin:/bin", TMPDIR=tmp, GITHUB_SHA=sha,
                       GITHUB_RUN_ID="15", GITHUB_RUN_ATTEMPT="2", PORT="22",
                       HOST="example.invalid", HOST_KEY="z" * 68, DEPLOY_KEY="fixture",
                       RESPONSE=f"healthy {sha}")
            command = ["bash", "-eu", "-c", self.jobs["production"]["steps"][0]["run"]]
            subprocess.run(command, env=env, check=True)
            argv = (root / "args").read_text().splitlines()
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("HostKeyAlias=speaive-production", argv)
            self.assertIn("GlobalKnownHostsFile=/dev/null", argv)
            self.assertEqual(argv[-2:], ["blog-ci@example.invalid", f"deploy {sha} 15 2"])
            self.assertFalse(Path(argv[argv.index("-i") + 1]).exists())
            for change in (dict(RESPONSE="failed"), dict(RESPONSE="healthy other"),
                           dict(RESPONSE=f"unexpected\nhealthy {sha}"),
                           dict(HOST="-oProxyCommand=x"), dict(PORT="22;true"),
                           dict(HOST_KEY="*"), dict(GITHUB_RUN_ID="3;true")):
                with self.subTest(change=change):
                    result = subprocess.run(command, env={**env, **change}, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    if change.get("RESPONSE") == "failed":
                        self.assertIn(b"Health check failed", result.stdout)

    def test_real_gate_shell(self):
        defaults = dict(GITHUB_REPOSITORY="xhz10/speaive-blog", GITHUB_REPOSITORY_ID="1320277344",
                        GITHUB_SHA="a" * 40, GITHUB_REF="refs/heads/main",
                        GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="push", ENABLED="true",
                        AFTER="a" * 40, FORCED="false", DELETED="false", MANUAL="false",
                        TIP="a" * 40, CREATED="false", EVENT_REF="refs/heads/main")
        cases = [
            (True, {}), (True, dict(GITHUB_EVENT_NAME="workflow_dispatch", MANUAL="true")),
            (False, dict(GITHUB_EVENT_NAME="workflow_dispatch")),
            (False, dict(GITHUB_EVENT_NAME="workflow_dispatch", MANUAL="true", GITHUB_REF="refs/tags/main")),
            (False, dict(GITHUB_EVENT_NAME="pull_request", MANUAL="true")),
            (False, dict(GITHUB_EVENT_NAME="pull_request_target")),
            (False, dict(GITHUB_REF="refs/heads/dev")), (False, dict(GITHUB_REF="refs/heads/MAIN")),
            (False, dict(GITHUB_REF_PROTECTED="false")), (False, dict(ENABLED="")),
            (False, dict(ENABLED="TRUE")), (False, dict(GITHUB_REPOSITORY_ID="1")),
            (False, dict(FORCED="true")), (False, dict(DELETED="true")),
            (False, dict(TIP="b" * 40)), (False, dict(CREATED="true")),
            (False, dict(EVENT_REF="refs/heads/dev")),
            (False, dict(AFTER="b" * 40)), (False, dict(GITHUB_SHA="main;exit 0")),
        ]
        for expected, change in cases:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                executable(Path(tmp) / "git", 'test "$1" = ls-remote\necho "$TIP"')
                env = dict(defaults, **change, PATH=f"{tmp}:/usr/bin:/bin", GITHUB_OUTPUT=tmp + "/out",
                           GITHUB_STEP_SUMMARY=tmp + "/summary")
                subprocess.run(["bash", "-eu", "-c", self.jobs["gate"]["steps"][0]["run"]],
                               env=env, check=True)
                self.assertEqual(Path(env["GITHUB_OUTPUT"]).read_text().strip(),
                                 f"approved={str(expected).lower()}")


if __name__ == "__main__":
    unittest.main()
