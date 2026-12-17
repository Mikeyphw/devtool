"""QRE29: fresh, reviewed Android emulator execution, never physical/release proof."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from .actions_android import _inspect_apk
from .qualification_reservations import output_lock
from .xdg import state_dir

SCHEMA = "devtool.qre29.emulator.v1"
APIS = (29, 36)
PACKAGE = "devtool.qre29.fixture"
TEST = PACKAGE + ".test"
RUNNER = TEST + "/" + TEST + ".Probe"
CASE = TEST + ".Probe#testTarget"
WORKFLOW = ".github/workflows/devtool-qre29-emulator.yml"


class Refusal(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def command(argv, *, env=None, timeout=90, cwd=None, data=None):
    result = subprocess.run([str(a) for a in argv], input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=cwd, timeout=timeout)
    require(result.returncode == 0, f"command failed: {argv[0]}: {result.stderr[-2000:]!r}; stdout={result.stdout[-4000:]!r}")
    return result.stdout.decode("utf-8", errors="strict").strip()


def source(root, workflow=WORKFLOW):
    git = lambda *args: command(["git", "-C", root, *args])
    require(not git("status", "--porcelain", "--untracked-files=all"), "dirty source")
    require(all(
        line.startswith("H ") for line in git("ls-files", "-v").splitlines()), "hidden source inputs")
    return {"commit": git("rev-parse", "HEAD"), "tree": git("rev-parse", "HEAD^{tree}"),
            "workflow_sha256": file_hash(root / workflow)}


def component(root, *, external_roots=()):
    root = Path(root).resolve(strict=True)
    require(root.is_dir(), "missing component")
    rows = []
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            target = path.resolve(strict=True)
            if target.is_relative_to(root):
                rows.append([name, "link", os.readlink(path)])
            else:
                # Hosted SDK/JDK distributions may link to system CA or shared libraries.
                # Only explicitly reviewed system roots and regular file targets are allowed.
                require(target.is_file() and any(target.is_relative_to(base) for base in external_roots),
                        f"unreviewed external component symlink: {root.name}/{name} -> {target}")
                rows.append([name, "external-file", os.readlink(path), str(target),
                             target.stat().st_mode & 0o777, target.stat().st_size, file_hash(target)])
        elif path.is_file():
            rows.append([name, path.stat().st_mode & 0o777, path.stat().st_size, file_hash(path)])
        else:
            require(path.is_dir(), "special component file")
    require(rows, "empty component")
    return digest(canonical(rows))


def image_path(sdk, api):
    require(type(api) is int and api in APIS, "unreviewed API")
    return sdk / "system-images" / f"android-{api}" / "google_apis" / "x86_64"


def tools(sdk):
    build = sdk / "build-tools" / "36.0.0"
    return lambda name: str(build / name)


def apk_pair(sdk, app, test):
    resolver = tools(sdk)
    a = _inspect_apk(app, tool_resolver=resolver)
    t = _inspect_apk(test, apk_role="instrumentation", expected_target_package=PACKAGE,
                     tool_resolver=resolver)
    require(a["package"] == PACKAGE and t["package"] == TEST and
            t["instrumentation_runner"] == RUNNER.split("/")[1] and
            a["signer_sha256"] == t["signer_sha256"], "wrong signed APK pair")
    return {"app": {**a, "sha256": file_hash(app)}, "test": {**t, "sha256": file_hash(test)}}


PROFILE = {"width": 480, "height": 800, "density": 160, "locale": "en-US",
           "timezone": "UTC", "font_scale": "1.0", "orientation": "0"}


def review(root, sdk, api, app, test, *, workflow=WORKFLOW):
    image = image_path(sdk, api)
    properties = dict(line.split("=", 1) for line in (image / "source.properties").read_text().splitlines()
                      if "=" in line)
    require(properties.get("AndroidVersion.ApiLevel") == str(api) and
            properties.get("SystemImage.Abi") == "x86_64" and
            properties.get("SystemImage.TagId") == "google_apis" and
            bool(properties.get("Pkg.Revision")), "wrong system image metadata")
    java = Path(os.environ["JAVA_HOME"]).resolve(strict=True)
    cmdline = (sdk / "cmdline-tools" / "22.0").resolve(strict=True)
    require(cmdline.is_relative_to(sdk), "external command line tools")
    components = {"image": image, "emulator": sdk / "emulator",
                  "platform_tools": sdk / "platform-tools", "build_tools": sdk / "build-tools/36.0.0",
                  "platform": sdk / "platforms/android-36", "cmdline": cmdline, "java": java}
    external = (sdk, Path("/usr/lib"), Path("/usr/share"), Path("/etc/ssl/certs"), Path("/etc/pki"))
    return {"schema": SCHEMA, "source": source(root, workflow), "api": api, "abi": "x86_64",
            "tag": "google_apis", "image_revision": properties["Pkg.Revision"],
            "components": {k: component(v, external_roots=external) for k, v in components.items()},
            "host": {"os": platform.system(), "arch": platform.machine(), "kernel": platform.release(),
                     "runner_image": os.environ.get("ImageVersion", "unknown"),
                     "acceleration": command([sdk / "emulator/emulator", "-accel-check"])},
            "profile": dict(PROFILE),
            "network": "host-loopback-only", "snapshot": "none", "gradle": "not-used",
            "roster": [CASE], "apks": apk_pair(sdk, app, test)}


def devices(adb, env):
    rows = command([adb, "devices", "-l"], env=env).splitlines()
    require(rows and rows[0] == "List of devices attached", "invalid adb inventory")
    return [row.split() for row in rows[1:] if row.strip()]


def transport(rows):
    require(len(rows) == 1 and rows[0][:2] == ["emulator-5554", "device"], "unexpected device")
    ids = [v.split(":")[1] for v in rows[0][2:] if v.startswith("transport_id:")]
    require(len(ids) == 1 and ids[0].isdigit(), "missing transport identity")
    return ids[0]


def install_passed(raw):
    lines = raw.splitlines()
    require(lines in (["Success"], ["Performing Streamed Install", "Success"],
                      ["Performing Push Install", "Success"]), "install failed: " + raw[-500:])


def instrumentation_present(raw):
    matches = []
    for line in raw.splitlines():
        parsed = re.fullmatch(r"instrumentation:([^/\s]+)/([^\s]+)\s+\(target=([^\s)]+)\)", line.strip())
        if not parsed:
            continue
        package, name, target = parsed.groups()
        if name.startswith("."):
            name = package + name
        if package == TEST:
            matches.append((package + "/" + name, target))
    require(matches == [(RUNNER, PACKAGE)], "installed instrumentation missing or ambiguous: " + raw[-4000:])


def output_passed(raw):
    # Exact single case, start + OK, no failure/skipped/extra status or final failure.
    packets = re.split(r"(?m)^INSTRUMENTATION_STATUS_CODE: (-?\d+)\s*$", raw)
    require(len(packets) == 5 and [packets[1], packets[3]] == ["1", "0"], "incomplete test status")
    for packet in (packets[0], packets[2]):
        for key, expected in (("class", CASE.split("#")[0]), ("test", "testTarget"), ("numtests", "1")):
            require(re.findall(rf"(?m)^INSTRUMENTATION_STATUS: {key}=(.*)$", packet) == [expected],
                    "wrong test roster")
    require(re.findall(r"(?m)^INSTRUMENTATION_CODE: (-?\d+)\s*$", raw) == ["-1"] and
            "INSTRUMENTATION_FAILED" not in raw and "INSTRUMENTATION_ABORTED" not in raw,
            "instrumentation failed")


def isolated():
    require(platform.system() == "Linux" and platform.machine() == "x86_64", "unsupported host")
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "host network not isolated")
    require(Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK), "KVM unavailable")


def execute(root, sdk, app, test, reviewed, pin, *, workflow=WORKFLOW, capture=None):
    require(digest(canonical(reviewed)) == pin, "review digest mismatch")
    require(review(root, sdk, reviewed["api"], app, test, workflow=workflow) == reviewed, "review drift")
    isolated()
    folder = state_dir() / "qualification"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(folder.resolve() == folder.absolute() and folder.stat().st_uid == os.getuid() and not folder.stat().st_mode & 0o077,
            "unsafe reservation root")
    with output_lock(folder / "emulator"):
        return _execute(root, sdk, app, test, reviewed, pin, folder, workflow=workflow, capture=capture)


def _execute(root, sdk, app, test, reviewed, pin, folder, *, workflow=WORKFLOW, capture=None):
    adb = sdk / "platform-tools/adb"
    emulator = sdk / "emulator/emulator"
    # A stale resource is never adopted or deleted by a later attempt.
    require(not list(folder.glob("qre29-avd-*")), "interrupted emulator resource: manual reconciliation required")
    private = Path(tempfile.mkdtemp(prefix="qre29-avd-", dir=folder))
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "JAVA_HOME", "TMPDIR", "USER")}
    for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL", "ADB_VENDOR_KEYS",
                "ANDROID_AVD_HOME", "ANDROID_USER_HOME", "ANDROID_SDK_HOME", "ANDROID_EMULATOR_HOME"):
        env.pop(key, None)
    env.update(ANDROID_AVD_HOME=str(private / "avd"), ANDROID_USER_HOME=str(private),
               ANDROID_EMULATOR_HOME=str(private), ANDROID_HOME=str(sdk), ANDROID_SDK_ROOT=str(sdk),
               ADB_LOCAL_TRANSPORT_MAX_PORT="5555")
    (private / "avd").mkdir(mode=0o700)
    proc = None
    owned_server = False
    try:
        # Both APKs are staged and checked before any device mutation.
        pair = [private / "app.apk", private / "test.apk"]
        for original, target, role in zip((app, test), pair, ("app", "test")):
            shutil.copyfile(original, target)
            require(file_hash(target) == reviewed["apks"][role]["sha256"], "APK staging drift")
        require(not devices(adb, env), "preexisting device")
        owned_server = True
        command([sdk / "cmdline-tools/22.0/bin/avdmanager", "create", "avd", "-n", "qre29",
                 "-k", f"system-images;android-{reviewed['api']};google_apis;x86_64", "--device", "pixel"],
                env=env, data=b"no\n")
        config = private / "avd/qre29.avd/config.ini"
        with config.open("a") as stream:
            stream.write("\nhw.lcd.width=480\nhw.lcd.height=800\nhw.lcd.density=160\nhw.keyboard=yes\n")
        with (private / "emulator.log").open("wb") as log:
            proc = subprocess.Popen([str(emulator), "-avd", "qre29", "-port", "5554", "-no-window",
                "-no-audio", "-no-boot-anim", "-no-snapshot", "-wipe-data", "-gpu", "swiftshader_indirect",
                "-accel", "on", "-timezone", "Etc/UTC"],
                env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            deadline = time.monotonic() + 360
            tid = None
            while time.monotonic() < deadline:
                require(proc.poll() is None, "emulator exited")
                rows = devices(adb, env)
                require(not rows or (len(rows) == 1 and rows[0][0] == "emulator-5554"), "foreign transport")
                if rows and rows[0][1] == "device":
                    tid = transport(rows)
                    if command([adb, "-t", tid, "shell", "getprop", "sys.boot_completed"], env=env) == "1":
                        break
                time.sleep(2)
            else:
                raise Refusal("boot timeout")
            def shell(*args):
                require(transport(devices(adb, env)) == tid and proc.poll() is None, "transport changed")
                return command([adb, "-t", tid, "shell", *args], env=env)
            require(command([adb, "-t", tid, "emu", "avd", "name"], env=env).splitlines()[0] == "qre29",
                    "wrong AVD")
            boot = shell("cat", "/proc/sys/kernel/random/boot_id")
            require(bool(re.fullmatch(r"[0-9a-f-]{36}", boot)), "invalid boot identity")
            require(shell("getprop", "ro.build.version.sdk") == str(reviewed["api"])
                    and shell("getprop", "ro.product.cpu.abi") == "x86_64"
                    and shell("getprop", "ro.kernel.qemu") == "1", "wrong guest")
            shell("wm", "size", "480x800")
            shell("wm", "density", "160")
            for key, value in (("font_scale", "1.0"), ("accelerometer_rotation", "0"), ("user_rotation", "0")):
                shell("settings", "put", "system", key, value)
            def guest():
                return {"api": shell("getprop", "ro.build.version.sdk"), "abi": shell("getprop", "ro.product.cpu.abi"),
                        "fingerprint": shell("getprop", "ro.build.fingerprint"),
                        "size": shell("wm", "size"), "density": shell("wm", "density"),
                        "locale": shell("getprop", "persist.sys.locale") or shell("getprop", "ro.product.locale"), "timezone": shell("getprop", "persist.sys.timezone"),
                        "font_scale": shell("settings", "get", "system", "font_scale"),
                        "orientation": shell("settings", "get", "system", "user_rotation"),
                        "accessibility": shell("settings", "get", "secure", "enabled_accessibility_services"),
                        "boot_id": shell("cat", "/proc/sys/kernel/random/boot_id")}
            before = guest()
            require(before["boot_id"] == boot and before["size"].splitlines()[-1].endswith("480x800") and
                    before["density"].splitlines()[-1].endswith("160") and before["font_scale"] == "1.0" and
                    before["orientation"] == "0" and before["locale"] == "en-US" and before["timezone"] in ("UTC", "Etc/UTC", "GMT") and
                    before["accessibility"] in ("null", ""), "guest profile mismatch")
            initial = sorted(shell("pm", "list", "packages").splitlines())
            require(not any("package:" + pkg in initial for pkg in (PACKAGE, TEST)), "preinstalled package")
            installed = {}
            for role, pkg, path in zip(("app", "test"), (PACKAGE, TEST), pair):
                install_passed(command([adb, "-t", tid, "install", str(path)], env=env, timeout=120))
                location = shell("pm", "path", pkg)
                require(bool(re.fullmatch(r"package:/[A-Za-z0-9_./=+~-]+\.apk", location)), "invalid installed APK path")
                actual = shell("sha256sum", location.removeprefix("package:")).split()[0]
                require(actual == reviewed["apks"][role]["sha256"], "installed APK drift")
                installed[role] = actual
            argv = ["am", "instrument", "-w", "-r", "-e", "class", CASE, RUNNER]
            instrumentation_present(shell("pm", "list", "instrumentation"))
            try:
                raw = command([adb, "-t", tid, "shell", *argv], env=env, timeout=120)
            except Refusal:
                print(command([adb, "-t", tid, "logcat", "-d", "-t", "300", "ActivityManager:I", "AndroidRuntime:E", "*:S"], env=env)[-16000:], flush=True)
                raise
            output_passed(raw)
            if capture is not None:
                def binary(*args):
                    require(transport(devices(adb, env)) == tid and proc.poll() is None, "transport changed")
                    result = subprocess.run([str(adb), "-t", tid, "exec-out", *args], env=env,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
                    require(result.returncode == 0 and 0 < len(result.stdout) <= 4 * 1024 * 1024,
                            "capture failed")
                    return result.stdout
                capture(shell, binary, before, installed)
            require(guest() == before and source(root, workflow) == reviewed["source"], "execution environment drift")
            isolated()
            result = {"schema": SCHEMA, "review_sha256": pin, "source": reviewed["source"],
                      "guest": before, "transport": tid, "serial": "emulator-5554",
                      "initial_packages": initial, "installed": installed, "argv": argv,
                      "output": raw, "network": "host-loopback-only", "status": "passed",
                      "reuse_eligible": False, "physical_qualified": False, "release_qualified": False}
    except BaseException:
        if (private / "emulator.log").is_file():
            with (private / "emulator.log").open("rb") as log:
                log.seek(max(0, (private / "emulator.log").stat().st_size - 16000))
                print(log.read().decode(errors="replace"), flush=True)
        raise
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=15)
        if owned_server:
            deadline = time.monotonic() + 30
            while devices(adb, env) and time.monotonic() < deadline:
                time.sleep(1)
            require(not devices(adb, env), "transport not released; preserving private resource")
            command([adb, "kill-server"], env=env)
        shutil.rmtree(private)
    result["cleanup"] = "owned-process-stopped-private-avd-removed"
    return result


def verify(reviewed, receipt):
    require(reviewed["abi"] == "x86_64" and reviewed["tag"] == "google_apis" and
            reviewed["profile"] == PROFILE and reviewed["snapshot"] == "none" and reviewed["gradle"] == "not-used" and
            set(reviewed["components"]) == {"image", "emulator", "platform_tools", "build_tools", "platform", "cmdline", "java"} and
            all(re.fullmatch(r"[0-9a-f]{64}", v) for v in reviewed["components"].values()) and
            bool(reviewed["image_revision"]), "incomplete reviewed environment")
    guest = receipt["guest"]
    require(guest["size"].splitlines()[-1].endswith("480x800") and guest["density"].splitlines()[-1].endswith("160") and
            guest["locale"] == "en-US" and guest["timezone"] in ("UTC", "Etc/UTC", "GMT") and
            guest["font_scale"] == "1.0" and guest["orientation"] == "0" and guest["accessibility"] in ("null", "") and
            bool(guest["fingerprint"]) and bool(re.fullmatch(r"[0-9a-f-]{36}", guest["boot_id"])), "guest evidence mismatch")
    require(reviewed["schema"] == receipt["schema"] == SCHEMA and
            reviewed["api"] in APIS and reviewed["roster"] == [CASE] and
            receipt["review_sha256"] == digest(canonical(reviewed)) and
            receipt["source"] == reviewed["source"] and receipt["status"] == "passed" and
            receipt["cleanup"] == "owned-process-stopped-private-avd-removed" and
            receipt["serial"] == "emulator-5554" and receipt["transport"].isdigit() and
            receipt["guest"]["api"] == str(reviewed["api"]) and receipt["guest"]["abi"] == reviewed["abi"] and
            receipt["network"] == reviewed["network"] == "host-loopback-only" and
            all(receipt[key] is False for key in ("reuse_eligible", "physical_qualified", "release_qualified")) and
            receipt["installed"] == {role: reviewed["apks"][role]["sha256"] for role in ("app", "test")} and
            not any("package:" + pkg in receipt["initial_packages"] for pkg in (PACKAGE, TEST)) and
            receipt["argv"] == ["am", "instrument", "-w", "-r", "-e", "class", CASE, RUNNER], "receipt mismatch")
    output_passed(receipt["output"])
