"""Run with python3 tests/installRelease.py. Requires ojob. No upstream network calls."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fixture-token-do-not-log"
MC = "RELEASE.2025-08-13T08-35-41Z"
BINARY = b"\x7fELF\x00\xfffixture"
STABLE = {"draft": False, "prerelease": False, "tag_name": "v1.2.3"}
JOBS = {"helm": "kube/getHelm", "nerdctl": "kube/getNerdCtl",
        "docker-compose": "docker/compose", "mc": "s3/getMC"}


def archive(name):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        entry = tarfile.TarInfo(name)
        entry.size = len(BINARY)
        tar.addfile(entry, io.BytesIO(BINARY))
    return data.getvalue()


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/api/"):
            code, headers, body = self.server.responses.pop(0)
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
        elif self.path == self.server.asset:
            code, headers, body = 200, {}, self.server.payload
        else:
            code, headers, body = 404, {}, b"unexpected URL"
        self.send_response(code)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test(work, server):
    # Rewrite origins only in temporary test copies. No configurable credential destination.
    origin = "http://127.0.0.1:" + str(server.server_port)
    helper = (ROOT / "git/hub/_installRelease.yaml").read_text()
    helper = helper.replace("https://api.github.com", origin + "/api")
    helper = helper.replace("https://github.com", origin + "/github")
    helper = helper.replace("https://get.helm.sh", origin + "/helm")
    (work / "helper.yaml").write_text(helper)
    shutil.copy(ROOT / "docker/_common.yaml", work / "docker.yaml")
    for tool, job in JOBS.items():
        text = (ROOT / (job + ".yaml")).read_text()
        text = text.replace("ojob.io/git/hub/_installRelease", "helper.yaml")
        text = text.replace("ojob.io/docker/_common", "docker.yaml")
        (work / (tool + ".yaml")).write_text(text)
    (work / "docker").write_text("#!/bin/sh\nexit 0\n")
    (work / "docker").chmod(0o755)
    env = dict(os.environ, GITHUB_TOKEN=TOKEN, PATH=str(work) + os.pathsep + os.environ["PATH"])
    dest = work / "bin"
    dest.mkdir()

    def run(tool, responses, asset="", payload=BINARY, arch="amd64", version=None, error=None):
        target = dest / tool
        target.write_bytes(b"keep")
        server.calls, server.responses = [], list(responses)
        server.asset, server.payload = asset, payload
        command = ["ojob", tool + ".yaml", "path=bin", "os=linux", "arch=" + arch]
        if version is not None:
            command.append("version=" + version)
        result = subprocess.run(command, cwd=work, env=env, text=True, timeout=90,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.stdout
        assert TOKEN not in output, "credential logged"
        assert not server.responses, output
        assert all(auth == ("Bearer " + TOKEN if url.startswith("/api/") else None)
                   for url, auth in server.calls), "misdirected credential"
        assert len(server.calls) == len(responses) + int(bool(asset)), output
        if error:
            assert result.returncode != 0 and error in output, output
            assert target.read_bytes() == b"keep", output
        else:
            assert result.returncode == 0 and target.read_bytes() == BINARY, output
            assert os.access(target, os.X_OK), output
        assert not list(dest.glob(".*.part")), output

    # Exercise the actual CLI, architecture mapping, explicit overrides and tar paths.
    ok = (200, {}, [dict(STABLE, prerelease=True, tag_name="v9.0.0"), STABLE])
    for arch, compose in [("amd64", "x86_64"), ("arm64", "aarch64")]:
        platform = "linux-" + arch
        run("helm", [ok], "/helm/helm-v1.2.3-" + platform + ".tar.gz",
            archive(platform + "/helm"), compose)
        run("nerdctl", [], "/github/containerd/nerdctl/releases/download/v1.2.3/nerdctl-1.2.3-"
            + platform + ".tar.gz", archive("./nerdctl"), compose, "1.2.3")
        run("docker-compose", [ok], "/github/docker/compose/releases/download/v1.2.3/docker-compose-linux-"
            + compose, arch=arch)
        run("mc", [], "/github/minio/mc/releases/download/" + MC + "/mc." + platform + "." + MC, arch=arch)

    # Invalid release data must fail before any asset request.
    for body, error in [(b"{", "Invalid GitHub"), ({"message": "failure"}, "Expected a GitHub"),
                        ({"message": "API rate limit exceeded"}, "rate limited"),
                        ([], "No valid"), ([None, {}], "No valid"),
                        ([dict(STABLE, prerelease=True)], "No valid"),
                        ([dict(STABLE, draft=True)], "No valid"),
                        ([dict(STABLE, tag_name="../bad")], "No valid")]:
        run("docker-compose", [(200, {}, body)], error=error)
    for tool in JOBS:
        run(tool, [], version="bad/tag", error="Invalid")
    run("helm", [ok], "/helm/helm-v1.2.3-linux-amd64.tar.gz", archive("../helm"), error="Missing helm")
    run("mc", [], "/github/minio/mc/releases/download/" + MC + "/mc.linux-amd64." + MC,
        b"<html>not an executable</html>", error="Invalid executable")

    # Respect quota signals, distinguish forbidden requests and cap attempts.
    limit = (429, {"Retry-After": "0"}, {"message": "rate limit exceeded"})
    run("nerdctl", [limit] * 3, error="rate limited")
    run("helm", [(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4102444800"},
                   {"message": "rate limit exceeded"})], error="rate limited")
    run("helm", [(403, {"X-RateLimit-Remaining": "9"}, {"message": TOKEN})], error="HTTP 403 (attempt 1)")
    run("helm", [(302, {"Location": origin + "/unexpected"}, {})], error="HTTP 302")
    run("helm", [(503, {"Retry-After": "0"}, {}), limit, ok],
        "/helm/helm-v1.2.3-linux-amd64.tar.gz", archive("linux-amd64/helm"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            test(Path(folder), server)
            print("Release installer tests passed")
        finally:
            server.shutdown()
