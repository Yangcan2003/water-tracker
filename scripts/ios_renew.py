#!/usr/bin/env python3
"""One local renewal check. The scheduler controls when to retry."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time

APP = "com.yangcan.watertracker"
TEAM = "4RKN3THJD3"
REMOTE = "https://github.com/Yangcan2003/water-tracker.git"
ROOT = Path(__file__).resolve().parents[1]
DATA = Path.home() / "Library/Application Support/WaterTracker/renew"
STATE = DATA / "state.json"
CACHE = Path.home() / "Library/Caches/WaterTracker/renew"
PROFILES = [Path.home() / "Library" / p / "Provisioning Profiles"
            for p in ("Developer/Xcode/UserData", "MobileDevice")]
WINDOW = 48 * 3600
NODE = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin"


class Retry(Exception):
    pass


def run(*args, cwd=ROOT, timeout=60, log=None):
    result = subprocess.run(args, cwd=cwd, text=True, errors="replace", timeout=timeout,
                            stdout=log or subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        output = result.stdout or ""
        if "FBSOpenApplicationErrorDomain" in output and "Security" in output:
            raise Retry("iOS 拒绝启动，请联网检查「设置 → 通用 → VPN 与设备管理」中的开发者信任")
        if "device is locked" in output.lower():
            raise Retry("请解锁 iPhone")
        if args[0] == "xcrun":
            raise Retry("设备操作失败：" + next((s[:180] for s in output.splitlines()
                                              if "ERROR:" in s), "请检查同一 Wi-Fi、配对和锁屏状态"))
        detail = str(CACHE / "build.log") if log else output[-350:]
        raise Retry(f"{args[0]} 执行失败，{detail}")
    return (result.stdout or "").strip()


def save(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(STATE)


def read_result(path, device):
    receipt = json.loads(path.read_text())
    result = receipt["result"]
    if receipt["info"]["outcome"] != "success" or result["deviceIdentifier"] != device:
        raise Retry("设备回执与目标不符")
    return result


def device_call(state, *args, timeout=20):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "result.json"
        run("xcrun", "devicectl", "device", *args, "--device", state["device"],
            "--timeout", str(timeout), "--json-output", path, timeout=timeout + 10)
        return read_result(path, state["device"])


def installed_url(result):
    for item in result["installedApplications"]:
        if item["bundleID"] == APP and item.get("installationURL"):
            return item["installationURL"]
    raise Retry("未收到目标 App 的安装成功回执")


def check_phone(state):
    result = device_call(state, "info", "apps", "--bundle-id", APP)
    for item in result["apps"]:
        if item["bundleIdentifier"] == APP and item.get("builtByDeveloper") and item.get("url"):
            return item["url"]
    raise Retry("手机上找不到原开发版，停止覆盖安装")


def profile(path):
    return plistlib.loads(run("security", "cms", "-D", "-i", path).encode())


def matches(p, udid):
    return (p.get("LocalProvision") and p.get("IsXcodeManaged")
            and p["Entitlements"].get("application-identifier") == TEAM + "." + APP
            and udid in p.get("ProvisionedDevices", []))


def expires(p):
    return int(p["ExpirationDate"].replace(tzinfo=dt.timezone.utc).timestamp())


def verify(app, udid):
    run("codesign", "--verify", "--deep", "--strict", app)
    p = profile(app / "embedded.mobileprovision")
    info = plistlib.loads((app / "Info.plist").read_bytes())
    if info["CFBundleIdentifier"] != APP or not matches(p, udid):
        raise Retry("签名与 App、开发团队或 iPhone 不匹配")
    return expires(p)


def restore_profiles():
    for i, directory in enumerate(PROFILES):
        for backup in (DATA / f"saved-{i}").glob("*.mobileprovision"):
            target = directory / backup.name
            if not target.exists():
                backup.rename(target)


@contextlib.contextmanager
def refresh_profiles(state):
    # Xcode reuses eligible cached profiles. Keep the originals recoverable.
    try:
        for i, directory in enumerate(PROFILES):
            for path in directory.glob("*.mobileprovision"):
                if path.is_symlink():
                    continue
                try:
                    p = profile(path)
                except (Retry, plistlib.InvalidFileException):
                    continue
                if matches(p, state["udid"]) and expires(p) <= max(state["expires"], time.time() + WINDOW):
                    saved = DATA / f"saved-{i}"
                    saved.mkdir(exist_ok=True)
                    if not (saved / path.name).exists():
                        path.rename(saved / path.name)
        yield
    finally:
        restore_profiles()


def latest():
    if run("git", "remote", "get-url", "origin") != REMOTE:
        raise Retry("origin 与原仓库不符")
    run("git", "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main",
        timeout=100)
    return run("git", "rev-parse", "origin/main")


@contextlib.contextmanager
def install_lock():
    common = run("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    lock = Path(common) / "codex-ios-install.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise Retry("另一个安装任务正在运行")
    owner = lock / "owner"
    try:
        owner.write_text(f"task=ios-renew pid={os.getpid()} time={dt.datetime.now().isoformat()}\n")
        yield
    finally:
        owner.unlink(missing_ok=True)
        lock.rmdir()

def build(state, commit, renew=True):
    CACHE.mkdir(parents=True, exist_ok=True)
    app = CACHE / "DerivedData/Build/Products/Debug-iphoneos/App.app"
    marker = CACHE / "ready"
    if renew and marker.exists() and marker.read_text() == commit and app.exists():
        expiry = verify(app, state["udid"])
        if expiry > max(state["expires"], time.time() + WINDOW):
            return app, expiry
    marker.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as folder, (CACHE / "build.log").open("w") as log:
        src = Path(folder)
        run("git", "archive", "--format=tar", "-o", src / "src.tar", commit)
        run("tar", "-xf", "src.tar", cwd=src)
        for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
            if (src / name).read_bytes() != (ROOT / name).read_bytes():
                raise Retry("主目录依赖清单与远端不同，请同步依赖后重试")
        (src / "node_modules").symlink_to(ROOT / "node_modules", target_is_directory=True)
        backend = ROOT / "ai-backend.local.json"
        if backend.exists():
            shutil.copyfile(backend, src / backend.name)
        run("node", "scripts/build.mjs", cwd=src, log=log)
        run("node", "node_modules/@capacitor/cli/bin/capacitor", "sync", "ios", cwd=src, log=log)
        with refresh_profiles(state) if renew else contextlib.nullcontext():
            run("xcodebuild", "-project", "ios/App/App.xcodeproj", "-scheme", "App",
                "-configuration", "Debug", "-destination", "generic/platform=iOS",
                "-derivedDataPath", CACHE / "DerivedData", "-allowProvisioningUpdates",
                "-onlyUsePackageVersionsFromResolvedFile", "build", cwd=src, timeout=900, log=log)
        expiry = verify(app, state["udid"])
        if (app / "public/app.js").read_bytes() != (src / "www/app.js").read_bytes():
            raise Retry("安装包内的资源与本次构建不符")
        return app, expiry


def confirm_launch(state):
    if check_phone(state) != state["url"]:
        raise Retry("手机安装已变更，请核查最新签名和安装回执")
    if device_call(state, "info", "lockState")["passcodeRequired"]:
        raise Retry("已安装，等待解锁 iPhone 后验证启动")
    result = device_call(state, "process", "launch", APP, "--no-activate")
    if not result["process"]["executable"].startswith(state["url"]):
        raise Retry("启动的 App 路径与安装回执不符")
    state["pendingLaunch"] = False
    save(state)
    print("已完成覆盖安装和启动验证，有效期至", local_date(state["expires"]))


def local_date(timestamp):
    return dt.datetime.fromtimestamp(timestamp).isoformat(timespec="seconds")


def check(state):
    now = time.time()
    if state["pendingLaunch"] and state["expires"] > now + WINDOW:
        with install_lock():
            confirm_launch(state)
        return
    if state["expires"] > now + WINDOW:
        print("无需续签，下次进入续签窗口", local_date(state["expires"] - WINDOW))
        return
    commit = latest()
    app, expiry = build(state, commit)
    if expiry <= max(state["expires"], time.time() + WINDOW):
        raise Retry("Apple 尚未签发更长有效期的描述文件，保留现有安装")
    (CACHE / "ready").write_text(commit)
    with install_lock():
        current = check_phone(state)
        if current != state["url"]:
            raise Retry("手机上的安装已变更，请用新安装回执校准，避免覆盖其他更新")
        if device_call(state, "info", "lockState")["passcodeRequired"]:
            raise Retry("新签名已准备好，请解锁 iPhone 后重试")
        if latest() != commit:
            raise Retry("main 已更新，下次重新构建")
        result = device_call(state, "install", "app", str(app), timeout=120)
        state.update(url=installed_url(result), expires=expiry, commit=commit, pendingLaunch=True)
        save(state)
        confirm_launch(state)


def bootstrap(app, receipt, launch, udid):
    device = json.loads(receipt.read_text())["result"]["deviceIdentifier"]
    url = installed_url(read_result(receipt, device))
    launched = read_result(launch, device)["process"]["executable"]
    if not launched.startswith(url) or str(app) not in json.loads(receipt.read_text())["info"]["arguments"]:
        raise Retry("安装包、安装回执与启动回执不匹配")
    state = dict(device=device, udid=udid, url=url, expires=verify(app, udid), pendingLaunch=False)
    if check_phone(state) != url:
        raise Retry("手机版本与回执不符")
    save(state)
    print("已核对手机安装，有效期至", local_date(state["expires"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "status", "check", "probe", "test-build"))
    parser.add_argument("--app", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--launch", type=Path)
    parser.add_argument("--udid")
    args = parser.parse_args()
    os.umask(0o077)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["PATH"] = f"{NODE}:/Applications/ChatGPT.app/Contents/Resources:/usr/bin:/bin:/usr/sbin:/sbin:" + os.environ["PATH"]
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Retry("已有续签任务运行中")
        restore_profiles()
        if args.action == "init":
            if not all((args.app, args.receipt, args.launch, args.udid)):
                parser.error("init requires --app, --receipt, --launch and --udid")
            bootstrap(args.app.resolve(), args.receipt, args.launch, args.udid)
            return
        if not STATE.exists():
            raise Retry("尚未初始化，请先核对安装包和回执")
        state = json.loads(STATE.read_text())
        if args.action == "check":
            check(state)
        elif args.action == "test-build":
            _, expiry = build(state, latest(), renew=False)
            print("构建和签名验证通过，未安装，有效期至", local_date(expiry))
        else:
            print("到期", local_date(state["expires"]), "待验证启动", state["pendingLaunch"])
            if args.action == "probe":
                if check_phone(state) != state["url"]:
                    raise Retry("安装路径已变更")
                print("安装路径匹配，锁屏", device_call(state, "info", "lockState")["passcodeRequired"])


if __name__ == "__main__":
    try:
        main()
    except (Retry, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print("需要重试：", exc, file=sys.stderr)
        sys.exit(1)
