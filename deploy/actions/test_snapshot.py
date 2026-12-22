"""Exercise the real Compose parser and Astro build without starting services."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import release


class ArtifactTests(unittest.TestCase):
    def test_build_excludes_ignored_route_and_asset(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            checkout = work / "checkout"
            repo = Path(__file__).resolve().parents[2]
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(["git", "fetch", "-q", "--no-tags", "--depth=1", str(repo), sha],
                           cwd=checkout, check=True)
            subprocess.run(["git", "checkout", "-q", "--detach", sha], cwd=checkout, check=True)
            release.APP = checkout
            markers = ("src/pages/target/local-probe.ts", "public/target/local-marker.txt")
            for name in markers:
                path = checkout / name
                path.parent.mkdir(exist_ok=True)
                path.write_text('export const GET = () => new Response("ignored-test-input");')
            self.assertFalse(release.git("status", "--porcelain"))
            source = work / "source"
            release.snapshot(sha, source)
            for name in markers:
                self.assertFalse((source / name).exists())
            self.check_compose(work, source, sha)

            subprocess.run(["pnpm", "install", "--offline", "--frozen-lockfile"],
                           cwd=source, check=True)
            subprocess.run(["pnpm", "build:frontend"], cwd=source, check=True)
            dist = source / "dist"
            self.assertTrue((dist / "server/entry.mjs").is_file())
            self.assertFalse((dist / "client/target/local-marker.txt").exists())
            for path in (dist / "server").rglob("*.mjs"):
                self.assertNotIn(b"local-probe", path.read_bytes(), path.name)
            for name in markers:
                self.assertTrue((checkout / name).is_file())

    def check_compose(self, work, source, sha):
        layout = dict(data=str(work / "media"), keys=str(work / "protected"))
        overlay = work / "overlay.json"
        overlay.write_text(json.dumps(release.overlay(sha, layout)))
        # No engine, real host configuration, profiles or local Compose files.
        env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"],
                   SPEAIVE_DB_PASSWORD="fixture", SPEAIVE_ADMIN_PASSWORD_HASH="fixture",
                   SPEAIVE_DATA_DIR=layout["data"], SPEAIVE_CONTENT_SECRET_DIR=layout["keys"],
                   SPEAIVE_RUNTIME_UID="1200", SPEAIVE_RUNTIME_GID="1201", SPEAIVE_PORT="12345")
        raw = subprocess.check_output([
            "docker", "compose", "--project-name", "speaive-blog", "--project-directory", str(source),
            "--env-file", os.devnull, "-f", "docker-compose.yml", "-f", "docker-compose.override.yml",
            "-f", str(overlay), "config", "--format", "json",
        ], cwd=source, env=env)
        config = json.loads(raw)
        self.assertEqual(config["name"], "speaive-blog")
        services = config["services"]
        self.assertEqual(set(services), {"backend", "frontend", "postgres"})
        for app in release.APPS:
            self.assertEqual(services[app]["build"]["context"], str(source))
            self.assertEqual(services[app]["image"], f"speaive-blog-{app}:{sha}")
        volume = config["volumes"]["postgres_data"]
        self.assertEqual(volume["name"], "speaive-blog_postgres_data")
        self.assertTrue(volume["external"])
        self.assertEqual(services["postgres"]["volumes"][0]["source"], "postgres_data")
        backend = services["backend"]
        self.assertEqual(backend["user"], "1200:1201")
        self.assertEqual({v["target"]: v["source"] for v in backend["volumes"]},
                         {"/data": layout["data"], "/run/content-secrets": layout["keys"]})
        for mount in backend["volumes"]:
            self.assertFalse(mount.get("bind", {}).get("create_host_path", False))
            self.assertEqual(mount.get("read_only", False), mount["target"] == "/run/content-secrets")
        port = services["frontend"]["ports"][0]
        self.assertEqual((port["host_ip"], str(port["published"])), ("127.0.0.1", "12345"))


if __name__ == "__main__":
    unittest.main()
