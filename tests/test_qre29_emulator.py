import copy
import tempfile
import unittest
from pathlib import Path

from devtool import qualification_emulator as q
from devtool import qualification_emulator_hosted as hosted


def output():
    fields = f"INSTRUMENTATION_STATUS: class={q.CASE.split('#')[0]}\nINSTRUMENTATION_STATUS: test=testTarget\nINSTRUMENTATION_STATUS: numtests=1\n"
    return fields + "INSTRUMENTATION_STATUS_CODE: 1\n" + fields + "INSTRUMENTATION_STATUS_CODE: 0\nINSTRUMENTATION_CODE: -1"


def guest(api=29):
    return {"api": str(api), "abi": "x86_64", "size": "Physical size: 480x800", "density": "Physical density: 160",
            "locale": "en-US", "timezone": "UTC", "font_scale": "1.0", "orientation": "0", "accessibility": "null",
            "fingerprint": "fixture", "boot_id": "a"*36}


def records():
    review = {"schema": q.SCHEMA, "source": {"commit": "a"*40}, "api": 29,
              "abi": "x86_64", "roster": [q.CASE], "network": "host-loopback-only",
              "tag": "google_apis", "profile": q.PROFILE, "snapshot": "none", "gradle": "not-used", "image_revision": "1",
              "components": {k: "a"*64 for k in ("image", "emulator", "platform_tools", "build_tools", "platform", "cmdline", "java")},
              "apks": {"app": {"sha256": "a"*64}, "test": {"sha256": "b"*64}}}
    receipt = {"schema": q.SCHEMA, "review_sha256": q.digest(q.canonical(review)),
               "source": review["source"], "status": "passed", "cleanup": "owned-process-stopped-private-avd-removed",
               "serial": "emulator-5554", "transport": "1", "guest": guest(),
               "network": "host-loopback-only", "reuse_eligible": False, "physical_qualified": False,
               "release_qualified": False, "installed": {"app": "a"*64, "test": "b"*64},
               "initial_packages": [], "argv": ["am", "instrument", "-w", "-r", "-e", "class", q.CASE, q.RUNNER],
               "output": output()}
    return review, receipt


class EmulatorTests(unittest.TestCase):
    def test_expected_receipt(self):
        q.verify(*records())

    def test_receipt_mutations(self):
        for key, value in (("review_sha256", "0"*64), ("serial", "physical"), ("transport", ""),
                           ("status", "failed"), ("cleanup", "unknown"), ("reuse_eligible", True),
                           ("release_qualified", True), ("physical_qualified", True),
                           ("network", "public"), ("initial_packages", ["package:" + q.PACKAGE]),
                           ("installed", {}), ("argv", []), ("guest", guest(36)),
                           ("source", {})):
            with self.subTest(key=key):
                r, e = records()
                e[key] = value
                with self.assertRaises(q.Refusal):
                    q.verify(r, e)

    def test_output_mutations(self):
        for raw in ("", output().replace("CODE: 0", "CODE: -2"), output().replace("CODE: -1", "CODE: 0"),
                    output().replace("numtests=1", "numtests=2"), output().replace("testTarget", "other"),
                    output() + "\nINSTRUMENTATION_ABORTED", output() + "\nINSTRUMENTATION_STATUS_CODE: 0"):
            with self.subTest(raw=raw), self.assertRaises(q.Refusal):
                q.output_passed(raw)

    def test_install_output(self):
        q.install_passed("Success")
        q.install_passed("Performing Streamed Install\nSuccess")
        for raw in ("", "Failure", "Success\nFailure", "Success\nSuccess"):
            with self.assertRaises(q.Refusal):
                q.install_passed(raw)

    def test_instrumentation_component(self):
        for component in (q.RUNNER, q.TEST + "/.Probe"):
            q.instrumentation_present(f"instrumentation:{component} (target={q.PACKAGE})")
        for raw in ("", f"instrumentation:{q.TEST}/.Other (target={q.PACKAGE})",
                    f"instrumentation:{q.RUNNER} (target=wrong)",
                    (f"instrumentation:{q.RUNNER} (target={q.PACKAGE})\n" * 2)):
            with self.assertRaises(q.Refusal):
                q.instrumentation_present(raw)

    def test_transport(self):
        self.assertEqual(q.transport([["emulator-5554","device","transport_id:3"]]), "3")
        for rows in ([], [["physical","device","transport_id:3"]], [["emulator-5554","offline"]],
                     [["emulator-5554","device"]], [["emulator-5554","device","transport_id:3"],["x","device"]]):
            with self.subTest(rows=rows), self.assertRaises(q.Refusal):
                q.transport(rows)

    def test_component_drift_and_external_symlink(self):
        with tempfile.TemporaryDirectory() as outer:
            root = Path(outer) / "component"
            root.mkdir()
            (root / "file").write_bytes(b"a")
            pin = q.component(root)
            (root / "file").write_bytes(b"b")
            self.assertNotEqual(pin, q.component(root))
            target = Path(outer) / "system-file"
            target.write_bytes(b"first")
            (root / "external").symlink_to(target)
            with self.assertRaises(q.Refusal):
                q.component(root)
            before = q.component(root, external_roots=(Path(outer),))
            target.write_bytes(b"changed")
            self.assertNotEqual(before, q.component(root, external_roots=(Path(outer),)))
            (root / "link").symlink_to(Path(outer))
            with self.assertRaises(q.Refusal):
                q.component(root)

    def test_image_allowlist(self):
        for api in (28, 35, "29", True):
            with self.assertRaises(q.Refusal):
                q.image_path(Path("/sdk"), api)
        self.assertEqual(q.image_path(Path("/sdk"), 36).name, "x86_64")


if __name__ == "__main__":
    unittest.main()

class ProviderTests(unittest.TestCase):
    def test_exact_provider_observation_and_refusals(self):
        import contextlib
        from unittest.mock import patch
        from zipfile import ZipFile

        slug = "Mikeyphw/devtool"
        commit, tree = "a"*40, "b"*40
        workflow = b"reviewed workflow"
        source = {"commit": commit, "tree": tree, "workflow_sha256": q.digest(workflow)}
        run = {"id": 7, "run_attempt": 1, "head_sha": commit, "workflow_id": 4, "path": q.WORKFLOW,
               "status": "completed", "conclusion": "success", "head_repository": {"id": 3},
               "repository": {"id": 3}, "event": "pull_request"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths, artifacts, jobs = {}, [], []
            for api in q.APIS:
                r, e = records()
                r["api"], r["source"] = api, source
                r["apks"] = {role: {"sha256": q.digest(role.encode())} for role in ("app", "test")}
                e.update(source=source, guest=guest(api),
                         review_sha256=q.digest(q.canonical(r)),
                         installed={role: r["apks"][role]["sha256"] for role in ("app", "test")})
                members = {"review.json": q.canonical(r), "receipt.json": q.canonical(e),
                           "app.apk": b"app", "test.apk": b"test"}
                name = f"QRE29 API {api}"
                bind = {"repository": slug, "repository_id": 3, "run_id": 7, "attempt": 1,
                        "job": "emulator", "job_id": api, "job_name": name, "api": api,
                        "source": source, "members": {n: q.digest(v) for n, v in members.items()}}
                path = root / f"{api}.zip"
                with ZipFile(path, "w") as zip_file:
                    for n, v in {**members, "binding.json": q.canonical(bind)}.items():
                        zip_file.writestr(n, v)
                paths[api] = path
                artifacts.append({"id": api, "name": f"devtool-qre29-api-{api}-7-1", "expired": False,
                                  "created_at": "2026-12-17T10:05:00Z", "size_in_bytes": path.stat().st_size,
                                  "digest": "sha256:" + q.file_hash(path), "workflow_run": {"id": 7, "head_sha": commit}})
                jobs.append({"id": api, "name": name, "run_attempt": 1, "run_id": 7, "head_sha": commit,
                             "status": "completed", "conclusion": "success", "steps": [
                         {"name": step, "status": "completed", "conclusion": "success",
                          "started_at": "2026-12-17T10:00:00Z", "completed_at": "2026-12-17T10:10:00Z"}
                         for step in hosted.STEPS]})
            jobs.append({"id": 88, "name": "QRE29 independent provider observation", "run_attempt": 1, "run_id": 7,
                         "head_sha": commit, "status": "completed", "conclusion": "success"})
            class Client:
                def repository(self, slug): return {"id": 3, "full_name": slug}
                def workflow(self, slug, name): return {"id": 4, "path": q.WORKFLOW}
                def get_run(self, *args): return copy.deepcopy(run)
                def get_run_attempt(self, *args): return copy.deepcopy(run)
                def run_attempt_jobs(self, *args): return copy.deepcopy(jobs)
                def run_artifacts(self, *args): return copy.deepcopy(artifacts)
                def get_artifact(self, slug, aid): return copy.deepcopy(next(a for a in artifacts if a["id"] == aid))

            @contextlib.contextmanager
            def recovered(client, slug, meta, expected):
                path = paths[meta["id"]]
                q.require(q.file_hash(path) == expected, "digest mismatch")
                yield path

            def inspect(sdk, app, test):
                return {"app": {"sha256": q.file_hash(app)}, "test": {"sha256": q.file_hash(test)}}

            with patch.object(hosted.reuse, "commit_identity", return_value=(tree, [])), \
                 patch.object(hosted.reuse, "blob", return_value=workflow), \
                 patch.object(q, "command", return_value=tree), \
                 patch.object(hosted, "recovered_proof_archive", recovered), \
                 patch.object(q, "apk_pair", inspect):
                def observe(): return hosted.observe(root, Client(), slug, commit, 7, 1, root)
                self.assertEqual(observe()["status"], "HOSTED_EMULATOR_EXECUTED_VERIFIED")
                for row, key, value in ((run, "head_sha", "c"*40), (run, "run_attempt", 2),
                                        (run, "conclusion", "failure"), (jobs[0], "id", 999),
                                        (jobs[0], "head_sha", "d"*40), (jobs[0], "run_attempt", 2),
                                        (jobs[0]["steps"][2], "conclusion", "skipped"),
                                        (artifacts[0], "created_at", "2026-12-17T09:00:00Z"),
                                        (artifacts[0], "digest", "sha256:"+"0"*64)):
                    previous = row[key]
                    row[key] = value
                    with self.subTest(key=key), self.assertRaises(q.Refusal):
                        observe()
                    row[key] = previous
