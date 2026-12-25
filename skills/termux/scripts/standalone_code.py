#!/usr/bin/env python3
"""Set up and troubleshoot the independent Android VS Code entry."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import zipfile
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from textwrap import indent

from desktop_profile import ASSETS, guest_root, load_profile, profile_digest
from desktop_setup import Writer, require_termux, run
from jsonc_settings import merge as merge_settings, parse as parse_settings
from keyring_setup import CODE_GUARD
from vscode_runtime import code_process_running, inspect_runtime


OFFICE_ID = "cweijan.vscode-office"
OFFICE_VERSION = "4.2.3"
OFFICE_TYPES = frozenset("docx dotx xls xlsx xlsm ods pptx pptm".split())
# Default editor claims in the reviewed release, used before first installation.
OFFICE_EXTRAS = frozenset(
    "md markdown csv tsv pdf epub ttf woff woff2 otf svg icns psd xmind tiff tif heif heic "
    "jar zip 7z rar tar.gz tgz tar apk vsix crx class".split()
)
PDF_ID = "mathematic.vscode-pdf"
CHROME_ENTRY = "tablet-android-chrome-preview.desktop"
PROFILE_DIR = ".local/share/tablet-vscode"
STATE_DIR = ".local/state/tablet-desktop/vscode-standalone"
EDITOR_SETTING = "workbench.editorAssociations"
DOCK_PACKAGE = "com.scisaga.tabletvscode"
DOCK_HOME = ".local/libexec/tablet-vscode"
DOCK_EXTENSION = "scisaga.tablet-vscode-windows"
CODE_UPDATE_JOB_ID = "177147"
CODE_UPDATE_PERIOD_MS = "86400000"
WIDGET_ENTRY = ".shortcuts/tasks/VS Code"
WIDGET_PACKAGE = "com.termux.x11"
SCM_TOUCH_MENU = "compat/scm-touch-menu"
LEGACY_GUEST_START = r'''"$prefix/bin/python" "$HOME/.local/libexec/tablet-vscode/session.py" \
    "$prefix/bin/proot-distro" login "$container" --user "$user" --shared-tmp -- \
    /bin/bash -s -- "$display" "$scale" "$slot" "$dock_tag" "$fresh" "$workspace" "$editor_token" "$guest_ime_socket" "${code_args[@]}" 7>&- 9>&- <<'GUEST'
'''
EDITOR_PID_HANDOFF = 'export VSCODE_EDITOR_PID_FILE="$1"\nshift\n'
EDITOR_PID_CLEANUP = 'rm -f -- "$state/editor.pid" "$state/editor.pid.tmp"\n'
SUPERVISOR = LEGACY_GUEST_START.splitlines(keepends=True)[0]
GUARDED_SUPERVISOR = EDITOR_PID_CLEANUP + SUPERVISOR.replace(
    '"$HOME/.local/libexec/tablet-vscode/session.py"',
    '"$HOME/.local/libexec/tablet-vscode/session.py" --editor-pid-file "$state/editor.pid"',
)
GUEST_ARGS = '    /bin/bash -s -- "$display"'
GUARDED_GUEST_ARGS = '    /bin/bash -s -- "$state/editor.pid" "$display"'
GUEST_START = LEGACY_GUEST_START.replace(SUPERVISOR, GUARDED_SUPERVISOR).replace(GUEST_ARGS, GUARDED_GUEST_ARGS)
EDITOR_START = r'''    set -- /bin/bash -c '
        pid_file=$1
        shift
        if IFS= read -r stat <"/proc/$$/stat"; then
            read -r -a fields <<<"${stat##*) }"
            if printf "%s %s\n" "$$" "${fields[19]}" >"$pid_file.tmp"; then
                /usr/bin/mv -fT -- "$pid_file.tmp" "$pid_file"
            fi
        fi
        exec "$@"
    ' vscode-editor "$VSCODE_EDITOR_PID_FILE" "$@"
'''
LEGACY_CODE_START = r'''    "$@" --user-data-dir "$VSCODE_STANDALONE_DATA" --extensions-dir "$VSCODE_STANDALONE_HOME/extensions" \
        ${VSCODE_STANDALONE_WORKSPACE:+"$VSCODE_STANDALONE_WORKSPACE"}
'''
CODE_START = r'''    set -- "$@" --user-data-dir "$VSCODE_STANDALONE_DATA" --extensions-dir "$VSCODE_STANDALONE_HOME/extensions" \
        ${VSCODE_STANDALONE_WORKSPACE:+"$VSCODE_STANDALONE_WORKSPACE"}
    repair="$VSCODE_STANDALONE_HOME/compat/scm-touch-menu"
    if [[ -r "$repair/launch.sh" && -r "$repair/watch.py" ]]; then
        source "$repair/launch.sh"
        tablet_code_with_scm_touch_menu "$repair/watch.py" "$@"
    else
        "$@"
    fi
'''
DOCK_TOUCH_CODE_START = CODE_START.replace(
    'if [[ -r "$repair/launch.sh"', 'if [[ -n "${TABLET_VSCODE_DOCK_TAG:-}" && -r "$repair/launch.sh"',
)


def scoped_path(path, base):
    if path.is_symlink() or not path.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"Path leaves the isolated profile: {path}")
    return path


class LockBusy(ValueError):
    """A managed operation already owns the requested lock."""


@contextmanager
def exclusive_lock(path, busy_message):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LockBusy(busy_message) from error
        yield


def replace_config_if_current(path, expected, replacement, mode):
    """Update the config only while it still contains the expected bytes."""
    if not path.is_file() or path.is_symlink() or path.read_bytes() != expected:
        return False
    if replacement is None:
        path.unlink()
        return True
    fd, staged = tempfile.mkstemp(dir=path.parent)
    temp = Path(staged)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(replacement)
        temp.chmod(mode)
        if path.is_symlink() or path.read_bytes() != expected:
            return False
        os.replace(temp, path)
        return True
    finally:
        temp.unlink(missing_ok=True)


def code_arguments(profile):
    args = ["/usr/share/code/code", "--no-sandbox", "--no-zygote", "--disable-dev-shm-usage", "--ozone-platform=x11"]
    if profile["gpu_backend"] != "freedreno-kgsl":
        return args + ["--disable-gpu"]
    if profile["code_angle_backend"] == "gles":
        args += ["--use-gl=angle", "--use-angle=gles"]
    return ["/usr/local/bin/tablet-gpu-run", *args]


def render_launcher(prefix, profile, display, dock=None, ime_bridge=False):
    if not re.fullmatch(r":[0-9]{1,2}", display) or int(display[1:]) == int(profile["display"][1:]):
        raise ValueError("Use a separate numeric X11 display, such as :2")
    assets = ASSETS / "standalone-code"
    legacy_setup = '''exec 9>"$state/session.lock"
if ! flock -n 9; then
    exec "$prefix/bin/am" start --user 0 -n "$activity" -d "$tag"
fi'''
    values = {
        "PREFIX": str(prefix),
        "PREFIX_SHELL": shlex.quote(str(prefix)),
        "CONTAINER": shlex.quote(profile["container"]),
        "USER": shlex.quote(profile["user"]),
        "DISPLAY": ":" + str(int(display[1:])),
        "DESKTOP_DISPLAY": str(int(profile["display"][1:])),
        "SCALE": str(profile["scale"]),
        "X11_ARGS": "" if profile["x11_mitshm"] else "-extension MIT-SHM",
        "CODE_ARGS": shlex.join(code_arguments(profile)),
        "CODE_GUARD": indent(CODE_GUARD.rstrip("\n"), "    "),
        "GUEST_START": GUEST_START.rstrip("\n"),
        "EDITOR_PID_HANDOFF": EDITOR_PID_HANDOFF.rstrip("\n"),
        "EDITOR_START": EDITOR_START.rstrip("\n"),
        "CODE_START": CODE_START.rstrip("\n"),
        "PROFILE_DIR": PROFILE_DIR,
        "STATE_DIR": STATE_DIR,
        "DOCK_HOME": DOCK_HOME,
        "ANDROID_PACKAGE": DOCK_PACKAGE if dock else WIDGET_PACKAGE,
        "X11_COMMAND": shlex.quote(str(dock / "x11" if dock else prefix / "bin/termux-x11")),
        "TITLE_BRIDGE": shlex.quote(str(dock / "dock_titles.py") if dock else ""),
        "IME_BRIDGE": "1" if dock and ime_bridge else "0",
        "WINDOW_SETUP": (assets / "dock-window-setup.sh").read_text(encoding="utf-8").rstrip() if dock else legacy_setup,
    }
    template = (assets / "launch.sh").read_text(encoding="utf-8")
    return re.sub(r"@([A-Z][A-Z0-9_]+)@", lambda m: values[m[1]], template)


def dock_extension():
    source = ASSETS / "standalone-code/extension"
    package = (source / "package.json").read_bytes()
    metadata = json.loads(package)
    manifest = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Id="{metadata['name']}" Version="{metadata['version']}" Publisher="{metadata['publisher']}" Language="en-US" />
    <DisplayName>{metadata['displayName']}</DisplayName>
    <Description>{metadata['description']}</Description>
    <Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value="{metadata['engines']['vscode']}" /></Properties>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code" /></Installation>
  <Dependencies />
  <Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" /></Assets>
</PackageManifest>"""
    types = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="json" ContentType="application/json" />
  <Default Extension="js" ContentType="application/javascript" />
  <Default Extension="vsixmanifest" ContentType="text/xml" />
</Types>"""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        files = {"[Content_Types].xml": types, "extension.vsixmanifest": manifest,
                 "extension/package.json": package, "extension/extension.js": (source / "extension.js").read_bytes()}
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    return output.getvalue()


def dock_loader(prefix, dock):
    return f"""#!{prefix}/bin/bash
set -euo pipefail
export CLASSPATH={shlex.quote(str(dock / "loader.apk"))}
unset LD_LIBRARY_PATH LD_PRELOAD TERMUX_X11_LOADER_OVERRIDE_CMDENTRYPOINT_CLASS
exec /system/bin/app_process -Xnoimage-dex2oat / --nice-name="termux-x11 {DOCK_PACKAGE} $*" com.termux.x11.Loader "$@"
"""


def install_dock(prefix, home, root, profile, dock, script, loader, writer, ime_module=None):
    wrapper = dock_loader(prefix, dock)
    run([prefix / "bin/bash", "-n"], script=wrapper, timeout=8)
    guest_base = f"/home/{profile['user']}/{PROFILE_DIR}"
    base = root / guest_base.lstrip("/")
    vsix = scoped_path(base / "tablet-vscode-windows.vsix", base)
    writer.put(vsix, dock_extension(), 0o600)
    code = guest_env(prefix, profile, guest_base) + ["/usr/bin/code", "--no-sandbox",
            "--user-data-dir", f"{guest_base}/code", "--extensions-dir", f"{guest_base}/extensions"]
    run(code + ["--install-extension", f"{guest_base}/{vsix.name}", "--force"], timeout=90)
    if DOCK_EXTENSION not in extension_registry(base):
        raise ValueError("VS Code did not register the Android windows extension")
    writer.put(scoped_path(dock / "loader.apk", home), loader, 0o400)
    writer.put(scoped_path(dock / "x11", home), wrapper, 0o700)
    writer.put(scoped_path(dock / "dock_titles.py", home),
               (ASSETS / "standalone-code/dock_titles.py").read_bytes(), 0o600)
    if ime_module:
        library = f"{guest_base}/ime/im-tablet-vscode.so"
        cache = f'\n"{library}"\n"tablet-vscode" "Tablet VS Code" "" "" ""\n\n'
        writer.put(scoped_path(base / "ime/im-tablet-vscode.so", base), ime_module, 0o600)
        writer.put(scoped_path(base / "ime/immodules.cache", base), cache.encode("utf-8"), 0o600)
    writer.put(scoped_path(dock / "open", home), script, 0o700)


def shortcut(prefix, home, root, profile, writer, args):
    dock_file = getattr(args, "dock_loader", None)
    ime_file = getattr(args, "ime_gtk_module", None)
    ime_module = None
    if ime_file:
        if not dock_file:
            raise ValueError("Direct IME input requires the signed Android host and --dock-loader")
        ime_module = ime_file.read_bytes()
        if len(ime_module) < 64 or ime_module[:6] != b"\x7fELF\x02\x01" or ime_module[16:20] != b"\x03\x00\xb7\x00":
            raise ValueError("Build the ARM64 GTK module in the VS Code guest using build_vscode_ime.py")
    dependencies = (
        ("bash", "bash"), ("flock", "util-linux"), ("am", "termux-am"),
        ("proot-distro", "proot-distro"), ("xprop", "xorg-xprop"), ("python", "python"),
    )
    if not dock_file:
        dependencies += (("termux-x11", "termux-x11-nightly"),)
    for executable, package in dependencies:
        if not (prefix / "bin" / executable).is_file():
            hint = " Enable the X11 repository with pkg install x11-repo first." if executable in ("termux-x11", "xprop") else ""
            raise ValueError(f"Missing {executable}. Run pkg install {package}.{hint}")
    needed = ["/usr/bin/dbus-run-session", "/usr/bin/xfwm4", "/usr/bin/xprop", "/usr/share/code/code"]
    if dock_file and not (root / "usr/bin/wmctrl").is_file():
        raise ValueError("Install wmctrl in the configured Debian guest for normal Android task close")
    if profile["gpu_backend"] == "freedreno-kgsl":
        needed.append("/usr/local/bin/tablet-gpu-run")
    if any(not (root / name.lstrip("/")).is_file() for name in needed):
        raise ValueError("Guest Code or window components are missing. Review desktop-plan with --apps code and desktop-setup.md.")
    dock = scoped_path(home / DOCK_HOME, home) if dock_file else None
    loader = None
    if dock_file:
        loader = dock_file.read_bytes()
        try:
            with zipfile.ZipFile(io.BytesIO(loader)) as archive:
                if archive.namelist() != ["classes.dex"] or not archive.read("classes.dex").startswith(b"dex\n"):
                    raise ValueError("Use the generated vscode-loader.apk from build_vscode_host.py")
        except zipfile.BadZipFile as error:
            raise ValueError("Use the generated vscode-loader.apk from build_vscode_host.py") from error
        installed = run(["/system/bin/cmd", "package", "path", DOCK_PACKAGE], check=False, timeout=8)
        if installed.returncode or not installed.stdout.startswith("package:"):
            raise ValueError("Install the signed vscode-host.apk from the same build first")
    script = render_launcher(prefix, profile, args.display, dock, ime_bridge=ime_module is not None)
    icon = (root / "usr/share/code/resources/app/resources/linux/code.png").read_bytes()
    if not icon.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The installed Code icon is invalid")
    shortcuts = scoped_path(home / ".shortcuts", home)
    entry = scoped_path(home / WIDGET_ENTRY, shortcuts)
    image = scoped_path(shortcuts / "icons/VS Code.png", shortcuts)
    if entry.is_file():
        old = entry.read_text(encoding="utf-8")
        if "# Managed by standalone_code.py" not in old and not all(
            value in old for value in ("vscode-standalone", "tag=vscode", "tablet-vscode")
        ):
            raise ValueError("The existing VS Code shortcut belongs to another launcher")
    if args.apply:
        run([prefix / "bin/bash", "-n"], script=script, timeout=8)
        lock = scoped_path(home / STATE_DIR / "session.lock", home)
        dock_lock = scoped_path(home / STATE_DIR / "dock-settings.lock", home)
        busy = "Close the standalone Code windows normally before updating their launcher"
        with exclusive_lock(lock, busy), exclusive_lock(dock_lock, busy):
            for directory in (shortcuts, entry.parent, image.parent):
                directory.mkdir(mode=0o700, exist_ok=True)
            supervisor = scoped_path(home / DOCK_HOME / "session.py", home)
            writer.put(supervisor, (ASSETS / "standalone-code/session.py").read_bytes(), 0o600)
            if dock:
                install_dock(prefix, home, root, profile, dock, script, loader, writer, ime_module)
                am = shlex.quote(str(prefix / "bin/am"))
                script = (f"#!{prefix}/bin/bash\n# Managed by standalone_code.py\n"
                          f"exec {am} start --user 0 -a android.intent.action.MAIN "
                          f"-n {DOCK_PACKAGE}/com.termux.x11.CodeLauncher\n")
            writer.put(image, icon, 0o600)
            writer.put(entry, script, 0o700)
    return {"shortcut": str(entry), "display": ":" + str(int(args.display[1:])),
            "android_package": DOCK_PACKAGE if dock else WIDGET_PACKAGE,
            "graphics": "freedreno-kgsl" if profile["gpu_backend"] == "freedreno-kgsl" else "software"}


def read_managed_launcher(home, entry):
    path, package = {
        "dock": (f"{DOCK_HOME}/open", DOCK_PACKAGE),
        "widget": (WIDGET_ENTRY, WIDGET_PACKAGE),
    }[entry]
    launcher = scoped_path(home / path, home)
    if not launcher.is_file():
        raise ValueError(f"Install the standalone VS Code {entry} launcher first")
    current = launcher.read_text(encoding="utf-8")
    if "# Managed by standalone_code.py\n" not in current or f"android_package={package}\n" not in current:
        raise ValueError(f"The {entry} launcher is unsupported. Review the standalone-code launcher preview first.")
    return launcher, current


def editor_command(launcher):
    matches = [block for block in (CODE_START, DOCK_TOUCH_CODE_START, LEGACY_CODE_START) if block in launcher]
    if len(matches) != 1 or launcher.count(matches[0]) != 1:
        raise ValueError("The existing launcher has an unrecognized Code startup block")
    return matches[0]


def scm_touch_menu(home, base, bash, writer, apply, entry="dock"):
    launcher, current = read_managed_launcher(home, entry)
    updated = current.replace(editor_command(current), CODE_START)

    assets = ASSETS / "standalone-code/scm-touch-menu"
    directory = scoped_path(base / SCM_TOUCH_MENU, base)
    scripts = {scoped_path(directory / name, base): (assets / name).read_bytes()
               for name in ("launch.sh", "watch.py")}
    if apply:
        compile(scripts[directory / "watch.py"], "watch.py", "exec")
        for shell in (scripts[directory / "launch.sh"].decode(), CODE_START, updated):
            run([bash, "-n"], script=shell, timeout=8)
        for path, data in scripts.items():
            writer.put(path, data, 0o600)
        if updated != current:
            writer.put(launcher, updated, 0o700)
    return {"launcher": str(launcher), "scm_touch_menu": str(directory)}


def supervise_launcher(home, bash, writer, apply, entry="dock"):
    launcher, updated = read_managed_launcher(home, entry)
    cleanup = 'close_display() {\n'
    guest_header = "<<'GUEST'\nset -euo pipefail\numask 077\n"
    code_start = editor_command(updated)
    changes = (
        (SUPERVISOR, GUARDED_SUPERVISOR),
        (GUEST_ARGS, GUARDED_GUEST_ARGS),
        (guest_header, guest_header + EDITOR_PID_HANDOFF),
        (cleanup, cleanup + "    " + EDITOR_PID_CLEANUP),
        (code_start, EDITOR_START + code_start),
    )
    for before, after in changes:
        if updated.count(after) == 1:
            continue
        if updated.count(before) != 1:
            raise ValueError("The existing launcher has an unrecognized session startup block")
        updated = updated.replace(before, after)
    supervisor = scoped_path(home / DOCK_HOME / "session.py", home)
    if apply:
        content = (ASSETS / "standalone-code/session.py").read_bytes()
        compile(content, "session.py", "exec")
        run([bash, "-n"], script=EDITOR_START, timeout=8)
        run([bash, "-n"], script=updated, timeout=8)
        writer.put(supervisor, content, 0o600)
        writer.put(launcher, updated, 0o700)
    return {"launcher": str(launcher), "session_supervisor": str(supervisor)}


def update_code_package(prefix, home, profile, args):
    proot = prefix / "bin/proot-distro"
    if not proot.is_file():
        raise ValueError("Missing proot-distro. Run pkg install proot-distro")
    script = (ASSETS / "guest/vscode-package-update.py").read_text(encoding="utf-8")
    command = [proot, "login", profile["container"], "--", "/usr/bin/python3", "-"]

    def guest_update(mode, version, **options):
        return json.loads(run([*command, mode, version, profile["code_version"]], script=script, **options).stdout)

    target = args.version or ""
    if args.auto:
        root = guest_root(prefix, profile["container"])
        if code_process_running(root):
            return {"mode": "auto", "status": "deferred", "reason": "VS Code is running in Debian"}
        prepared = guest_update("prepare", "", timeout=570)
        if prepared["status"] == "current":
            return prepared
        target = prepared["target"]
    elif not args.apply:
        return guest_update("prepare" if args.prepare else "preview", target, timeout=570 if args.prepare else 75)

    busy = "Close the standalone Code windows normally before applying the package update"
    try:
        with exclusive_lock(scoped_path(home / STATE_DIR / "session.lock", home), busy), \
                exclusive_lock(scoped_path(home / STATE_DIR / "dock-settings.lock", home), busy):
            if args.auto and code_process_running(root):
                raise LockBusy("VS Code is running in Debian")
            return guest_update("apply", target)
    except LockBusy as error:
        if not args.auto:
            raise
        return {**prepared, "status": "deferred", "reason": str(error)}


def schedule_code_update(prefix, home, writer, cancel):
    scheduler = prefix / "bin/termux-job-scheduler"
    if not scheduler.is_file():
        raise ValueError("Install the Termux:API app and run pkg install termux-api")
    launcher = scoped_path(home / DOCK_HOME / "update-scheduled", home)
    log = scoped_path(home / STATE_DIR / "update.log", home)
    job_label = f"Pending Job {CODE_UPDATE_JOB_ID}: "

    def pending():
        output = run([scheduler, "--pending"], timeout=20).stdout.strip()
        if not output.startswith(("Pending Job ", "No jobs found", "No pending jobs")):
            raise ValueError("Could not read scheduled jobs from the Termux:API app")
        jobs = [line.removeprefix(job_label).split("    ", 1) for line in output.splitlines()
                if line.startswith(job_label)]
        if not jobs:
            return None
        if len(jobs) != 1 or len(jobs[0]) != 2 or jobs[0][0] != str(launcher):
            raise ValueError(f"Termux:API job {CODE_UPDATE_JOB_ID} belongs to another script or has an invalid listing")
        return jobs[0][1]

    registered = pending()
    if cancel:
        if registered:
            run([scheduler, "--cancel", "--job-id", CODE_UPDATE_JOB_ID], timeout=20)
            if pending():
                raise RuntimeError("Could not cancel the scheduled Code update")
        return {"status": "unscheduled", "job_id": CODE_UPDATE_JOB_ID}

    python = prefix / "bin/python"
    if not python.is_file():
        raise ValueError("Install native Python with pkg install python")
    log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    job = f"""#!{prefix}/bin/bash
set -eu
umask 077
export HOME={shlex.quote(str(home))} PREFIX={shlex.quote(str(prefix))}
export PATH="$PREFIX/bin:/system/bin"
log={shlex.quote(str(log))}
result=$(mktemp "${{log}}.XXXXXX")
trap 'rm -f -- "$result"' EXIT
date -Iseconds >"$result"
status=0
{shlex.join([str(python), str(Path(__file__).resolve()), 'update', '--auto'])} >>"$result" 2>&1 || status=$?
mv -fT -- "$result" "$log"
exit "$status"
"""
    writer.put(launcher, job, 0o700)
    run([scheduler, "--script", launcher, "--job-id", CODE_UPDATE_JOB_ID, "--period-ms", CODE_UPDATE_PERIOD_MS,
         "--network", "unmetered", "--charging", "true", "--battery-not-low", "true",
         "--storage-not-low", "true", "--persisted", "true"], timeout=20)
    details = pending()
    expected = (f"(periodic: {CODE_UPDATE_PERIOD_MS}ms)", "(while charging)", "(persisted)")
    if details is None or any(setting not in details for setting in expected):
        raise RuntimeError("Could not verify the recurring Code update and its charging constraint in Termux:API")
    return {"status": "scheduled", "job_id": CODE_UPDATE_JOB_ID, "launcher": str(launcher), "log": str(log)}


def extension_registry(base):
    state = base / "extensions/extensions.json"
    if not state.is_file():
        return {}
    return {record["identifier"]["id"].lower(): record for record in json.loads(state.read_text(encoding="utf-8"))}


def extension_manifest(base, record):
    location = record["relativeLocation"]
    if not isinstance(location, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", location) or location in (".", ".."):
        raise ValueError("Invalid extension registry path")
    directory = base / "extensions" / location
    if directory.resolve().parent != (base / "extensions").resolve():
        raise ValueError("Extension registry path leaves the isolated profile")
    return json.loads((directory / "package.json").read_text(encoding="utf-8"))


def office_claims(package):
    if package is None:
        return OFFICE_TYPES, OFFICE_EXTRAS, {"cweijan.officeViewer", "cweijan.markdownViewer", "cweijan.archiveViewer",
                                           "cweijan.classViewer", "cweijan.imageViewer", "cweijan.htmlViewer", "cweijan.parquetViewer"}
    allowed, extra, editors = set(), set(), set()
    for editor in package["contributes"]["customEditors"]:
        view = editor["viewType"]
        editors.add(view)
        priority = editor.get("priority", "default")
        if priority == "option":
            continue
        if priority not in ("default", "builtin"):
            raise ValueError(f"Review the new Office Viewer priority for {view}")
        for selector in editor["selector"]:
            pattern = selector["filenamePattern"]
            match = re.fullmatch(r"(?:[\w-]+:/\*\*/)?\*\.([a-zA-Z0-9.]+)", pattern)
            if not match:
                raise ValueError(f"Review the new Office Viewer selector: {pattern}")
            suffix = match[1].lower()
            if view == "cweijan.officeViewer" and suffix in OFFICE_TYPES:
                allowed.add(suffix)
            else:
                extra.add(suffix)
    return allowed, extra, editors


def office_settings(source, package, pdf):
    current = parse_settings(source)[0].get(EDITOR_SETTING, {})
    if not isinstance(current, dict) or any(not isinstance(value, str) for value in current.values()):
        raise ValueError("VS Code editor associations must map patterns to editor IDs")
    allowed, extra, editors = office_claims(package)
    office = {"*." + suffix for suffix in allowed}
    updated = {key: value for key, value in current.items() if value not in editors or key in office}
    for key in sorted(office):
        updated.setdefault(key, "cweijan.officeViewer")
    pdf_view = "default"
    if pdf and any(editor["viewType"] == "pdf.view" for editor in pdf.get("contributes", {}).get("customEditors", [])):
        pdf_view = "pdf.view"
    for suffix in sorted(extra):
        pattern = "*." + suffix
        if suffix == "pdf" and updated.get(pattern, "default") == "default":
            updated[pattern] = pdf_view
        else:
            updated.setdefault(pattern, "default")
    return merge_settings(source, {EDITOR_SETTING: updated})


def guest_env(prefix, profile, base):
    return [prefix / "bin/proot-distro", "login", profile["container"], "--user", profile["user"], "--shared-tmp", "--",
            "/usr/bin/env", "-u", "ELECTRON_RUN_AS_NODE", "-u", "VSCODE_IPC_HOOK_CLI",
            "-u", "XDG_CURRENT_DESKTOP", "-u", "DESKTOP_SESSION", "-u", "BROWSER",
            f"XDG_CONFIG_HOME={base}/config", f"XDG_DATA_HOME={base}/data", f"XDG_CACHE_HOME={base}/cache"]


def extensions(base, guest_base, guest, writer, args):
    requested = list(dict.fromkeys(value.lower() for value in args.ids))
    if any(not re.fullmatch(r"[\w-]+\.[\w-]+(?:@[0-9][\w.-]*)?", name, re.ASCII) for name in requested):
        raise ValueError("Use Marketplace IDs such as openai.chatgpt or an ID followed by @version")
    identifiers = {name.partition("@")[0] for name in requested}
    office = [name for name in requested if name.partition("@")[0] == OFFICE_ID]
    if len(office) > 1 or (office and "@" in office[0] and office[0] != f"{OFFICE_ID}@{OFFICE_VERSION}"):
        raise ValueError(f"The reviewed Office Viewer install is {OFFICE_ID}@{OFFICE_VERSION}; use the unversioned ID to scope an existing installation")
    installed = extension_registry(base)
    scope_office = bool(office) or (PDF_ID in identifiers and OFFICE_ID in installed)
    if office and "@" in office[0] and OFFICE_ID in installed and installed[OFFICE_ID]["version"] != OFFICE_VERSION:
        raise ValueError(f"Use the unversioned {OFFICE_ID} to scope the installed release")
    plan = {"requested": requested, "installed": {name: record["version"] for name, record in installed.items()},
            "office_associations": "office files only" if scope_office else None}
    if not args.apply or not requested:
        return plan
    code = guest + ["/usr/bin/code", "--no-sandbox", "--user-data-dir", f"{guest_base}/code",
                    "--extensions-dir", f"{guest_base}/extensions"]
    for name in requested:
        if name not in office:
            run(code + ["--install-extension", name], timeout=180)
    installed = extension_registry(base)
    if office or (PDF_ID in identifiers and OFFICE_ID in installed):
        path = scoped_path(base / "code/User/settings.json", base)
        old = path.read_bytes() if path.is_file() else None
        mode = path.stat().st_mode & 0o777 if old is not None else 0o600
        source = old.decode("utf-8") if old is not None else "{}\n"
        pdf = extension_manifest(base, installed[PDF_ID]) if PDF_ID in installed else None
        package = extension_manifest(base, installed[OFFICE_ID]) if OFFICE_ID in installed else None
        # Set the association policy before the extension can start in a live editor.
        configured = office_settings(source, package, pdf).encode("utf-8")
        writer.put(path, configured, mode)
        if package is None:
            try:
                run(code + ["--install-extension", f"{OFFICE_ID}@{OFFICE_VERSION}"], timeout=180)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                if OFFICE_ID not in extension_registry(base):
                    replace_config_if_current(path, configured, old, mode)
                raise
            record = extension_registry(base).get(OFFICE_ID)
            if not record:
                replace_config_if_current(path, configured, old, mode)
                raise ValueError("Office Viewer did not appear in the extension registry")
            if record["version"] != OFFICE_VERSION:
                raise ValueError("Office Viewer version did not match the reviewed association policy")
            package = extension_manifest(base, record)
            confirmed = office_settings(source, package, pdf).encode("utf-8")
            if confirmed != configured:
                if not replace_config_if_current(path, configured, confirmed, mode):
                    raise ValueError("Code settings changed during Office Viewer setup")
    installed = extension_registry(base)
    for name in requested:
        identifier, _, version = name.partition("@")
        if identifier not in installed or version and installed[identifier]["version"] != version:
            raise ValueError(f"Extension readback did not match {name}")
    plan["installed"] = {name: record["version"] for name, record in installed.items()}
    return plan


def update_http_default(source, desktop):
    source = source.replace("\r\n", "\n")
    line = f"x-scheme-handler/http={desktop};"
    section = re.compile(r"(?m)^[ \t]*\[Default Applications\][ \t]*$")
    header = section.search(source)
    if not header:
        return source.rstrip("\n") + ("\n\n" if source else "") + "[Default Applications]\n" + line + "\n"
    following = re.search(r"(?m)^[ \t]*\[", source[header.end():])
    end = header.end() + following.start() if following else len(source)
    body = source[header.end():end]
    key = re.compile(r"(?m)^[ \t]*x-scheme-handler/http[ \t]*=.*$")
    if len(key.findall(body)) > 1 or len(section.findall(source)) > 1:
        raise ValueError("Duplicate HTTP defaults require review")
    body = key.sub(line, body) if key.search(body) else "\n" + line + (body or "\n")
    return source[:header.end()] + body + source[end:]


def chrome(prefix, root, base, guest_base, guest, writer, args):
    if not (prefix / "bin/am").is_file():
        raise ValueError("Missing Android Intent launcher. Run pkg install termux-am in native Termux.")
    if any(not (root / "usr/bin" / exe).is_file() for exe in ("gio", "xdg-mime", "python3")):
        raise ValueError("Missing guest browser helpers. Run apt-get install libglib2.0-bin xdg-utils python3 in Debian.")

    def http_default():
        return run(guest + ["/usr/bin/xdg-mime", "query", "default", "x-scheme-handler/http"], timeout=8).stdout.strip()

    default = http_default()
    opener = scoped_path(base / "bin/open-android-chrome-preview", base)
    desktop = scoped_path(base / "data/applications" / CHROME_ENTRY, base)
    config = scoped_path(base / "config/mimeapps.list", base)
    entry = ("[Desktop Entry]\nType=Application\nName=Android Chrome Local Preview\n"
             f"Exec={guest_base}/bin/{opener.name} %u\nNoDisplay=true\nTerminal=false\n"
             "MimeType=x-scheme-handler/http;\nCategories=Network;WebBrowser;\n")
    if default == CHROME_ENTRY:
        if not (opener.is_file() and desktop.is_file() and desktop.read_text(encoding="utf-8") == entry and
                "com.android.chrome" in opener.read_text(encoding="utf-8") and os.access(opener, os.X_OK)):
            raise ValueError("The existing Android Chrome preview entry is incomplete")
        return {"http_handler": default, "already_configured": True}
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+\.desktop", default):
        raise ValueError("Set the isolated profile's Linux HTTP handler before adding the local-only Chrome route")
    candidates = [f"{guest_base}/data/applications", "/usr/local/share/applications", "/usr/share/applications"]
    fallback = next((f"{where}/{default}" for where in candidates if (root / where.lstrip("/") / default).is_file()), None)
    if fallback is None:
        raise ValueError(f"Cannot resolve the existing Linux browser entry {default}")
    launcher = (ASSETS / "standalone-code/open-android-chrome-preview.py.in").read_text(encoding="utf-8")
    launcher = launcher.replace("@AM@", repr(str(prefix / "bin/am"))).replace("@FALLBACK@", repr(fallback))
    old = config.read_bytes() if config.is_file() else None
    mode = config.stat().st_mode & 0o777 if old is not None else 0o600
    source = old.decode("utf-8") if old is not None else ""
    preferred = update_http_default(source, CHROME_ENTRY)
    if args.apply:
        compile(launcher, str(opener), "exec")
        updates = [(opener, launcher.encode("utf-8"), 0o700), (desktop, entry.encode("utf-8"), 0o644),
                   (config, preferred.encode("utf-8"), mode)]
        previous = {path: (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else (None, file_mode)
                    for path, _, file_mode in updates}
        created_dirs = {parent for path, _, _ in updates for parent in path.parents
                        if parent.is_relative_to(base) and not parent.exists()}
        attempted = []
        try:
            for path, data, file_mode in updates:
                attempted.append((path, data))
                writer.put(path, data, file_mode)
            if http_default() != CHROME_ENTRY:
                raise ValueError("The Android Chrome preview entry did not become the HTTP handler")
        except (KeyboardInterrupt, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            failed = []
            for path, data in reversed(attempted):
                try:
                    replace_config_if_current(path, data, *previous[path])
                except OSError:
                    failed.append(str(path))
            for directory in sorted(created_dirs, key=lambda path: len(path.parts), reverse=True):
                with suppress(OSError):
                    directory.rmdir()
            if failed:
                raise RuntimeError(f"{error}\nCould not restore {', '.join(failed)}") from error
            raise
    return {"http_handler": CHROME_ENTRY, "remote_http_handler": fallback}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    launch = sub.add_parser("launcher", help="create the Termux:Widget script for the independent window")
    launch.add_argument("--display", default=":2")
    launch.add_argument("--dock-loader", type=Path, help="select a signed VS Code Android host and its matching loader")
    launch.add_argument("--ime-gtk-module", type=Path, help="opt in to the direct GTK text input bridge")
    plugins = sub.add_parser("extensions", help="install selected extensions in the isolated Code profile")
    plugins.add_argument("ids", nargs="*")
    browser = sub.add_parser("android-chrome", help="send loopback HTTP preview URLs to Android Chrome")
    touch_menu = sub.add_parser("scm-touch-menu", help="repair the Commit dropdown for touch in standalone windows")
    lifecycle = sub.add_parser("supervise", aliases=["supervise-dock"], help="tie each standalone window to its editor process")
    inspect = sub.add_parser("inspect", help="read standalone leases and selected native process identities")
    inspect.add_argument("--pid", action="append", type=int, default=[], help="inspect this PID; repeat for multiple PIDs")
    update = sub.add_parser("update", help="check or update the signed Microsoft Debian Code package")
    operation = update.add_mutually_exclusive_group()
    operation.add_argument("--prepare", action="store_true", help="refresh the Microsoft source and download Code")
    operation.add_argument("--apply", action="store_true", help="install the prepared Code package after normal exit")
    operation.add_argument("--auto", action="store_true", help="check for a signed update and install it when Code is closed")
    operation.add_argument("--schedule", action="store_true", help="schedule automatic Code updates via Termux:API")
    operation.add_argument("--unschedule", action="store_true", help="cancel scheduled Code updates")
    update.add_argument("--version", help="select an exact Debian package version returned by --prepare")
    for command in (touch_menu, lifecycle):
        command.add_argument("--entry", choices=("dock", "widget"), default="dock")
    for command in (launch, plugins, browser, touch_menu, lifecycle):
        command.add_argument("--apply", action="store_true", help="apply the previewed changes")
    args = parser.parse_args(argv)
    if args.action == "update":
        if args.apply and not args.version:
            parser.error("standalone-code update --apply needs the exact --version printed by --prepare")
        if args.version and not (args.apply or args.prepare):
            parser.error("standalone-code update --version needs --prepare or --apply")
    try:
        prefix, home = require_termux()
        if args.action == "inspect":
            print(json.dumps(inspect_runtime(scoped_path(home / STATE_DIR, home), args.pid), ensure_ascii=False))
            return 0
        profile = load_profile(home / ".config/tablet-desktop/config.json")
        root = guest_root(prefix, profile["container"])
        guest_base = f"/home/{profile['user']}/{PROFILE_DIR}"
        base = root / guest_base.lstrip("/")
        if not root.is_dir() or base.is_symlink() or not base.resolve().is_relative_to(root.resolve()):
            raise ValueError("The configured Debian rootfs or standalone profile path is unavailable")
        writer = Writer(home, prefix, root)
        auto = args.action == "update" and args.auto
        schedule = args.action == "update" and (args.schedule or args.unschedule)
        lock = (exclusive_lock(scoped_path(home / STATE_DIR / "setup.lock", home), "Another standalone Code setup is running")
                if args.apply or (args.action == "update" and args.prepare) or auto or schedule else nullcontext())
        with lock:
            if args.action == "launcher":
                result = shortcut(prefix, home, root, profile, writer, args)
            elif args.action == "scm-touch-menu":
                result = scm_touch_menu(home, base, prefix / "bin/bash", writer, args.apply, args.entry)
            elif args.action in ("supervise", "supervise-dock"):
                result = supervise_launcher(home, prefix / "bin/bash", writer, args.apply, args.entry)
            elif schedule:
                result = schedule_code_update(prefix, home, writer, args.unschedule)
            elif args.action == "update":
                result = update_code_package(prefix, home, profile, args)
            else:
                guest = guest_env(prefix, profile, guest_base)
                if args.action == "extensions":
                    result = extensions(base, guest_base, guest, writer, args)
                else:
                    result = chrome(prefix, root, base, guest_base, guest, writer, args)
        print(json.dumps({"applied": args.apply or schedule or (auto and result["status"] == "installed"),
                          "profile_sha256": profile_digest(profile), **result,
                          "changed": writer.changed, "backup": str(writer.backup) if writer.backup.exists() else None},
                         ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, SyntaxError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
