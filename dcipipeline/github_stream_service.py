#!/usr/bin/env python3
#
# Copyright (C) 2026 Red Hat, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""dci-install-github-stream-service - run dci-github-stream as a user service.

The installer manages one named instance of the dci-github-stream user
service. An instance is identified by its name ("github" by default) and
owns two per-user data files:

  ~/.config/dci-pipeline/<instance>-stream      transport environment file
  ~/.config/dci-pipeline/<instance>-stream.yml  rules of the instance

The environment file carries DCI_GITHUB_STREAM_SOURCE, the command
producing the stream of GitHub events (typically mosquitto_sub), and
DCI_GITHUB_STREAM_RULES, the rules file selected with --rules (the unit
falls back to <instance>-stream.yml when it is absent). The GitHub token
stays in ~/.config/dci-pipeline/config where dci-github-stream reads it,
and never goes to the environment file.

The installer works on the current user only: it calls systemctl --user
and loginctl, never sudo, and never copies a unit file around.
`systemctl --user enable` only creates the symlink

  ~/.config/systemd/user/default.target.wants/dci-github-stream@<instance>.service

pointing to the template unit shipped by the dci-pipeline package
(/usr/lib/systemd/user/dci-github-stream@.service), so upgrading the
package upgrades the unit of every instance.

dci-github-stream writes the application log records to a
user-owned log file, ~/.local/state/log/dci-github-stream/<instance>.log,
and rotates them itself (RotatingFileHandler): past 10 MB it renames the
file to <instance>.log.1 and keeps three generations, so a long-running
instance never grows without bound. journald stays the second sink
because the logging StreamHandler writes to stderr, which journald
captures. The file is what `status` and `logs` read: on systemd 239
(EL8) the user journal is volatile and only root can read it, so
`journalctl --user` is not usable by the owning user.

Sub-commands:

  install    validate the rules, write the environment file and enable
             and start the unit (opt-in --linger, opt-in --restart)
  status     report the state of the instance (--json for one object)
  logs       print the tail of the log file (--follow keeps reading, with
             `tail -F` so a rotation to <log>.1 does not stop it)
  uninstall  disable and stop the unit, keeping the two data files

Every sub-command accepts the global --dry-run option: it prints the
planned actions (environment file, unit template, systemctl commands and
linger state) without writing any file and without running any systemd
command. The rules are validated with `dci-github-stream --check-config`
before anything is written or any systemd command is run, --dry-run
included, so an invalid configuration still fails loudly.
"""

import argparse
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROG = "dci-install-github-stream-service"
DEFAULT_INSTANCE = "github"
ENV_VAR = "DCI_GITHUB_STREAM_SOURCE"
RULES_VAR = "DCI_GITHUB_STREAM_RULES"
UNIT_TEMPLATE = "dci-github-stream@.service"
UNIT_PREFIX = "dci-github-stream"
# directory of the unit template to use instead of the installed one,
# honoured for testing and for running from a source checkout
UNIT_DIR_ENV = "DCI_GITHUB_STREAM_UNIT_DIR"
CONFIG_SUBDIR = Path(".config") / "dci-pipeline"
# dci-github-stream writes its log records to this user-owned directory below the home
STATE_LOG_SUBDIR = Path(".local") / "state" / "log" / UNIT_PREFIX
# default rotation threshold and number of generations of the log file;
# dci-github-stream --log-file owns the rotation (RotatingFileHandler), so
# these values are only mirrored here for display
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3
# how much of the tail of the log file last_log_line() reads at most
LOG_TAIL_BYTES = 4096
INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# where a package can install a systemd user unit template
UNIT_DIRS = (
    "/usr/lib/systemd/user",
    "/usr/local/lib/systemd/user",
    "/lib/systemd/user",
)
# 78 is the conventional "configuration error" exit status, also used by
# the unit template for a missing transport command
EXIT_CONFIG = 78
# delay between two polls of the unit state after a start/restart
POLL_INTERVAL = 1.0
# consecutive active polls required before a start is considered successful:
# right after start a dying unit is briefly active before it exits
STABLE_POLLS = 3


class InstallerError(Exception):
    "raised when the installer cannot do what was asked"

    def __init__(self, message, returncode=1):
        super().__init__(message)
        self.returncode = returncode


#
# paths and names
#


def check_instance(value):
    "validate an instance name and return it"
    if not INSTANCE_RE.fullmatch(value or ""):
        raise InstallerError(
            f"invalid instance name '{value}': "
            "use letters, digits, '_', '.' or '-' and start with a letter or a digit"
        )
    return value


def home_dir():
    "return the home directory of the current user"
    return Path(os.path.expanduser("~"))


def config_dir():
    "return the per-user configuration directory"
    return home_dir() / CONFIG_SUBDIR


def env_file(instance):
    "return the transport environment file of an instance"
    return config_dir() / f"{instance}-stream"


def log_dir():
    "return the directory of the user-owned log file of the unit"
    return home_dir() / STATE_LOG_SUBDIR


def log_file(instance):
    "return the user-owned log file the unit of an instance writes"
    return log_dir() / f"{instance}.log"


def rules_file(instance):
    "return the rules file of an instance"
    return config_dir() / f"{instance}-stream.yml"


def unit_name(instance):
    "return the systemd user unit name of an instance"
    return f"{UNIT_PREFIX}@{instance}.service"


def unit_template_dirs():
    "return the directories searched for the unit template"
    override = os.environ.get(UNIT_DIR_ENV)
    if override:
        return [Path(override)]
    directories = [Path(directory) for directory in UNIT_DIRS]
    # a source checkout ships the template next to this module
    source = Path(__file__).resolve().parent.parent / "systemd"
    if source not in directories:
        directories.append(source)
    return directories


def find_unit_template():
    "return the template unit path or None when it is not installed"
    for directory in unit_template_dirs():
        candidate = directory / UNIT_TEMPLATE
        if candidate.is_file():
            return candidate
    return None


def current_user():
    "return the name of the current user"
    return getpass.getuser()


#
# command helpers
#


def run(command, input_text=None):
    "run a command without raising, and report a missing command as rc 127"
    try:
        return subprocess.run(
            command,
            input=input_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            command, 127, "", f"{command[0]}: command not found\n"
        )


def systemctl(*args):
    "run systemctl for the user manager"
    return run(["systemctl", "--user", *args])


def loginctl(*args):
    "run loginctl"
    return run(["loginctl", *args])


def linger_enabled(user=None):
    "return True or False, or None when loginctl cannot tell"
    user = user or current_user()
    result = loginctl("show-user", user, "--property=Linger", "--value")
    if result.returncode != 0:
        return None
    return result.stdout.strip().lower() == "yes"


def read_env_value(path, key):
    "return the value of a variable recorded in an environment file"
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip() != key:
            continue
        try:
            return " ".join(shlex.split(value))
        except ValueError:
            return value.strip()
    return ""


def read_source(path):
    "return the transport command recorded in an environment file"
    return read_env_value(path, ENV_VAR)


def read_rules(path):
    "return the rules file recorded in an environment file, if any"
    return read_env_value(path, RULES_VAR)


def effective_rules(instance, explicit=None):
    """return the absolute path of the rules file an instance uses

    An explicit path (--rules/--config) wins over the one recorded in the
    environment file, which wins over <instance>-stream.yml. Every form is
    expanded and resolved, so a relative --rules given from another
    directory is recorded as one absolute path, and the installer, `status`
    and the unit (which receives the recorded value) all agree on it. An
    environment file that only carries DCI_GITHUB_STREAM_SOURCE still
    falls back to <instance>-stream.yml.
    """
    if explicit:
        return Path(explicit).expanduser().resolve()
    recorded = read_rules(env_file(instance))
    if recorded:
        return Path(recorded).expanduser().resolve()
    return rules_file(instance).resolve()


def env_content(source, rules):
    "return the exact content of the environment file for an instance"
    return (
        f"{ENV_VAR}={shlex.quote(source.strip())}\n"
        f"{RULES_VAR}={shlex.quote(str(rules))}\n"
    )


def read_env_content(path):
    "return the current content of a file, or None when it does not exist"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def write_env_file(path, content):
    """write the environment file, 0600, only when its content changes.

    Return True when the file was written. The file is created next to
    its final name and renamed, so a failure never leaves a truncated
    environment file behind. Nothing outside the home directory is ever
    written.
    """
    home = home_dir().resolve()
    target = path.parent.resolve()
    if home != target and home not in target.parents:
        raise InstallerError(f"refusing to write outside {home}: {path}")
    if read_env_content(path) == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, content.encode("utf-8"))
    finally:
        os.close(descriptor)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return True


#
# status
#


def service_state(instance):
    "return the systemctl state of the unit of an instance"
    unit = unit_name(instance)
    active = systemctl("is-active", unit)
    enabled = systemctl("is-enabled", unit)
    return {
        "unit": unit,
        "active": active.returncode == 0,
        "state": active.stdout.strip() or "unknown",
        "enabled": enabled.returncode == 0,
        "enablement": enabled.stdout.strip() or "unknown",
    }


def rotated_log_file(instance):
    "return the first rotated generation of the log file of an instance"
    path = log_file(instance)
    return path.with_name(path.name + ".1")


def service_restarts(instance):
    """return how many times systemd restarted the unit, 0 when unknown

    NRestarts is only a fast path to detect a crash loop. A container or an
    older systemd may not expose it, so an unavailable or unparsable
    property reads as 0 and the `active` requirement of unit_failed()
    stays the only hard condition.
    """
    result = systemctl("show", "-p", "NRestarts", "--value", unit_name(instance))
    try:
        return int(result.stdout.strip())
    except (TypeError, ValueError):
        return 0


def wait_for_active(instance, attempts=20):
    """poll the unit state until it is active and stays active

    The default window (~19 s at POLL_INTERVAL) is longer than
    RestartSec=10, so a unit that systemd is (re)starting gets the time to
    settle: activating and auto-restart keep the poll going. A single
    `active` observation is not enough: right after start a unit that is
    about to die is briefly `active` while the application boots, so the
    start is only accepted after STABLE_POLLS consecutive active polls. The
    restart counter is compared with the first poll, so a unit that systemd
    had to restart while it never became active is reported as soon as
    possible instead of after the whole window. The returned state carries
    `stable`, true only when the unit was active for STABLE_POLLS polls.
    """
    state = service_state(instance)
    restarts = service_restarts(instance)
    state["restarts"] = restarts
    stable = 0
    for _ in range(max(1, attempts) - 1):
        if state["active"]:
            stable += 1
            if stable >= STABLE_POLLS:
                break
        else:
            stable = 0
            if state["restarts"] > restarts:
                break
        time.sleep(POLL_INTERVAL)
        state = service_state(instance)
        state["restarts"] = service_restarts(instance)
    state["stable"] = stable >= STABLE_POLLS
    return state


def unit_failed(state):
    """return True when the unit failed to start

    A unit that is not `active`, or that was only transiently active, has
    failed to start: with `Restart=always` a crash-looping unit is
    `activating (auto-restart)` most of the time and may briefly report
    `active` right after start.
    """
    return not state["active"] or not state.get("stable", False)


def read_last_line(path):
    """return the last non-empty line of a file, reading only its tail

    Only the last LOG_TAIL_BYTES bytes are read, so a 10 MB log file costs
    nothing. Return an empty string when the file does not exist, cannot
    be read or holds no non-empty line.
    """
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            start = max(0, size - LOG_TAIL_BYTES)
            stream.seek(start)
            data = stream.read()
    except OSError:
        return ""
    lines = [
        line for line in data.decode("utf-8", "replace").splitlines() if line.strip()
    ]
    if start > 0 and len(lines) > 1:
        # the first line of the window is probably truncated
        lines = lines[1:]
    return lines[-1] if lines else ""


def read_last_lines(path, count):
    """return at most the last count lines of a file, reading only its tail

    The file is read backwards in LOG_TAIL_BYTES chunks, so a 10 MB log file
    costs a few reads instead of being loaded entirely.
    """
    count = max(1, count)
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        position = stream.tell()
        data = b""
        while position > 0:
            step = min(position, LOG_TAIL_BYTES)
            position -= step
            stream.seek(position)
            data = stream.read(step) + data
            if data.count(b"\n") > count:
                break
    lines = data.decode("utf-8", "replace").splitlines()
    if position > 0 and len(lines) > 1:
        # the first line of the window is probably truncated
        lines = lines[1:]
    return lines[-count:]


def last_log_line(instance):
    """return the last log line of the unit of an instance

    The user-owned log file written by the unit is the primary source; its
    first rotated generation is read when the active file is missing or
    empty (right after a rotation). The journal is only consulted when both
    are empty, because on systemd 239 the user journal is volatile and only
    readable by root.
    """
    line = read_last_line(log_file(instance))
    if not line:
        line = read_last_line(rotated_log_file(instance))
    if line:
        return line
    result = run(
        [
            "journalctl",
            "--user",
            "-u",
            unit_name(instance),
            "-n",
            "1",
            "--no-pager",
            "-o",
            "cat",
        ]
    )
    lines = result.stdout.strip().splitlines()
    return lines[-1] if result.returncode == 0 and lines else ""


def format_size(size):
    "return a human readable size"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} kB"
    return f"{size} B"


def describe_log_file(path):
    "return the log file path followed by its size or a rotated note"
    try:
        size = Path(path).stat().st_size
    except OSError:
        return f"{path} (missing)"
    text = f"{path} ({format_size(size)})"
    if size >= LOG_MAX_BYTES:
        text += f" (rotated at 10 MB, {LOG_BACKUPS} generations)"
    return text


def collect_status(instance):
    "return the status of an instance as a dictionary"
    user = current_user()
    env = env_file(instance)
    rules = effective_rules(instance)
    status = service_state(instance)
    status.update(
        {
            "instance": instance,
            "user": user,
            "linger": linger_enabled(user),
            "template": str(find_unit_template() or ""),
            "rules": str(rules),
            "rules_exists": rules.is_file(),
            "env_file": str(env),
            "env_file_exists": env.is_file(),
            "log_file": str(log_file(instance)),
            "source": read_source(env),
            "last_log": last_log_line(instance),
        }
    )
    return status


def status_is_healthy(status):
    "return True when the unit runs and linger is enabled"
    return bool(status["active"]) and status["linger"] is True


def print_status(status, as_json=False):
    "report the status of an instance"
    if as_json:
        print(json.dumps(status, sort_keys=True))
        return
    print(f"instance:       {status['instance']}")
    print(f"unit:           {status['unit']}")
    print(f"state:          {status['state']}")
    print(f"enabled:        {status['enablement']}")
    linger = status["linger"]
    print(
        f"linger:         {'yes' if linger is True else 'no' if not linger else 'unknown'}"
    )
    print(
        f"rules:          {status['rules']} ({'found' if status['rules_exists'] else 'missing'})"
    )
    print(
        f"env file:       {status['env_file']} "
        f"({'found' if status['env_file_exists'] else 'missing'})"
    )
    print(f"log file:       {describe_log_file(status['log_file'])}")
    print(f"transport:      {status['source'] or '(not set)'}")
    print(f"last log line:  {status['last_log'] or '(none)'}")


def linger_advice(user):
    "return the exact command enabling the linger of a user"
    return f"sudo loginctl enable-linger {user}"


def print_linger_error(user):
    "explain how to enable linger and what happens without it"
    print(
        f"linger check:   disabled for {user}: the user service stops at logout "
        "and does not survive a reboot.",
        file=sys.stderr,
    )
    print(f"enable it with: {linger_advice(user)}", file=sys.stderr)
    print(
        "then run this installer again: the unit is already enabled but it "
        "will not be started at boot until linger is on.",
        file=sys.stderr,
    )


def dry_run(args):
    "return True when the sub-command only has to print its plan"
    return bool(getattr(args, "dry_run", False))


def print_install_plan(instance, env, source, rules, template, args):
    "print what install would do, without doing it"
    unit = unit_name(instance)
    user = current_user()
    try:
        unchanged = read_env_content(env) == env_content(source, rules)
    except OSError:
        unchanged = False
    print("dry run:        no file is written and no systemd command is run")
    print(f"env file:       {env} ({'unchanged' if unchanged else 'would be written'})")
    print(f"rules:          {rules}")
    print(f"log file:       {log_file(instance)}")
    print(f"transport:      {source}")
    print(f"unit template:  {template}")
    print("systemctl --user daemon-reload")
    print(f"systemctl --user enable {unit}")
    print(f"systemctl --user {'restart' if args.restart else 'start'} {unit}")
    if args.linger:
        print(f"loginctl enable-linger {user} (only when linger is disabled)")
    else:
        print(f"linger:         unchanged for {user} (pass --linger to enable it)")


def print_uninstall_plan(instance):
    "print what uninstall would do, without doing it"
    unit = unit_name(instance)
    print("dry run:        no systemd command is run and no file is removed")
    print(f"systemctl --user disable --now {unit}")
    print(f"kept file:      {log_file(instance)}")
    print(f"kept file:      {rules_file(instance)}")
    print(f"kept file:      {env_file(instance)}")


#
# sub-commands
#


def command_check_rules(rules):
    "validate the rules with dci-github-stream --check-config"
    checker = shutil.which("dci-github-stream")
    if checker is None:
        raise InstallerError(
            "dci-github-stream not found in PATH: install dci-pipeline >= 0.19.0"
        )
    result = run([checker, "--check-config", "--config", str(rules)])
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise InstallerError(
            f"{rules}: the configuration is invalid, nothing was installed",
            EXIT_CONFIG,
        )


def command_install(args):
    "install, enable and start the user service of an instance"
    instance = args.instance
    env = env_file(instance)
    # an explicit --rules wins, then the path already recorded in the
    # environment file, then <instance>-stream.yml: plain install must not
    # forget the rules a previous install recorded
    rules = effective_rules(instance, args.rules)
    if not rules.is_file():
        raise InstallerError(
            f"{rules}: rules file not found: write the configuration of the "
            "instance there first",
            EXIT_CONFIG,
        )
    template = find_unit_template()
    if template is None:
        searched = ", ".join(str(path) for path in unit_template_dirs())
        raise InstallerError(
            f"{UNIT_TEMPLATE} not found (looked in {searched}): "
            "install dci-pipeline >= 0.19.0",
            EXIT_CONFIG,
        )
    # nothing is written and no systemd command is run before the rules
    # are known to be valid
    command_check_rules(rules)

    source = (args.source or read_source(env)).strip()
    if not source:
        raise InstallerError(
            f"no transport command: pass --source 'mosquitto_sub ...' or set "
            f"{ENV_VAR} in {env}"
        )
    if dry_run(args):
        print_install_plan(instance, env, source, rules, template, args)
        return 0

    written = write_env_file(env, env_content(source, rules))
    print(f"env file:       {env} ({'written' if written else 'unchanged'})")
    print(f"rules:          {rules}")
    print(f"log file:       {log_file(instance)}")

    reload_result = systemctl("daemon-reload")
    if reload_result.returncode != 0:
        raise InstallerError(
            "systemctl --user daemon-reload failed: "
            f"{reload_result.stderr.strip() or 'unknown error'}"
        )
    unit = unit_name(instance)
    enable_result = systemctl("enable", unit)
    if enable_result.returncode != 0:
        raise InstallerError(
            f"systemctl --user enable {unit} failed: "
            f"{enable_result.stderr.strip() or 'unknown error'}"
        )
    print(f"unit:           {unit} enabled")

    state = service_state(instance)
    if args.restart and state["active"]:
        verb = "restart"
        action = "restarted"
    elif not state["active"]:
        verb = "start"
        action = "started"
    else:
        verb = None
        action = "left running"
    if verb is not None:
        started = systemctl(verb, unit)
        if started.returncode != 0:
            raise InstallerError(
                f"systemctl --user {verb} {unit} failed: "
                f"{started.stderr.strip() or 'unknown error'}"
            )
        state = wait_for_active(instance)
        if unit_failed(state):
            raise InstallerError(
                f"{unit} did not stay active after start ({state['state']}): run "
                f"'{PROG} --instance {instance} logs' or "
                f"'journalctl --user-unit {unit}'"
            )
    print(f"service:        {unit} {action}")

    user = current_user()
    linger = linger_enabled(user)
    if linger is not True and args.linger:
        loginctl("enable-linger", user)
        linger = linger_enabled(user)
    if linger is not True:
        print_status(collect_status(instance))
        print_linger_error(user)
        return 1
    print(f"linger:         enabled for {user}")
    return 0


def command_status(args):
    "report the status of an instance"
    status = collect_status(args.instance)
    print_status(status, as_json=args.json)
    return 0 if status_is_healthy(status) else 1


def command_logs(args):
    """print the tail of the user-owned log file of an instance

    The log file is written by the unit itself. Never escalate privileges:
    on systemd 239 the journal of the user is only readable by root, which
    is exactly why the unit writes this file.
    """
    path = log_file(args.instance)
    if not args.follow and (not path.is_file() or path.stat().st_size == 0):
        # without --follow, right after a rotation the active file is
        # missing or empty and the last lines live in the first generation
        rotated = rotated_log_file(args.instance)
        if rotated.is_file():
            path = rotated
    if not args.follow and not path.is_file():
        print(
            f"{PROG}: {log_file(args.instance)}: no log file yet: start the "
            f"unit and check 'systemctl --user status "
            f"{unit_name(args.instance)}'",
            file=sys.stderr,
        )
        return 1
    count = max(1, args.lines)
    if not args.follow:
        try:
            lines = read_last_lines(path, count)
        except OSError as exc:
            print(f"{PROG}: {path}: {exc}", file=sys.stderr)
            return 1
        for line in lines:
            print(line)
        return 0
    try:
        return subprocess.call(["tail", "-n", str(count), "-F", str(path)])
    except OSError as exc:
        print(f"{PROG}: cannot run tail: {exc}", file=sys.stderr)
        return 1


def command_uninstall(args):
    "disable and stop the user service, keeping the data files"
    instance = args.instance
    unit = unit_name(instance)
    if dry_run(args):
        print_uninstall_plan(instance)
        return 0
    result = systemctl("disable", "--now", unit)
    if result.returncode != 0:
        print(
            f"systemctl --user disable --now {unit} failed: "
            f"{result.stderr.strip() or 'unknown error'}",
            file=sys.stderr,
        )
        return 1
    print(f"unit:           {unit} disabled and stopped")
    print(f"kept file:      {log_file(instance)}")
    print(f"kept file:      {rules_file(instance)}")
    print(f"kept file:      {env_file(instance)}")
    return 0


#
# command line
#


def build_parser():
    "return the argument parser of the installer"
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--instance",
        default=argparse.SUPPRESS,
        help=f"name of the instance (default: {DEFAULT_INSTANCE})",
    )
    common.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "print the planned actions without writing any file nor running "
            "systemctl or loginctl"
        ),
    )
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="install dci-github-stream as a systemd user service",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="command")
    # required= is not supported by the Python 3.6 argparse; set it after.
    subparsers.required = True

    install = subparsers.add_parser(
        "install",
        parents=[common],
        help="write the environment file and enable and start the unit",
        description=(
            "validate the rules, write the environment file and enable and "
            "start the unit; with --dry-run, only print the planned actions"
        ),
    )
    install.add_argument(
        "--source",
        default=None,
        help=(
            f"transport command producing the stream ({ENV_VAR}); "
            "default: the value already recorded in the environment file"
        ),
    )
    install.add_argument(
        "--rules",
        "--config",
        dest="rules",
        default=None,
        help=(
            "rules file "
            "(default: ~/.config/dci-pipeline/<instance>-stream.yml); "
            "--config is an alias of --rules"
        ),
    )
    install.add_argument(
        "--linger",
        action="store_true",
        help="enable linger for the current user when it is disabled",
    )
    install.add_argument(
        "--restart",
        action="store_true",
        help="restart the unit when it is already running (default: leave it alone)",
    )
    install.set_defaults(func=command_install)

    status = subparsers.add_parser(
        "status",
        parents=[common],
        help="report the state of the instance",
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="print exactly one JSON object",
    )
    status.set_defaults(func=command_status)

    logs = subparsers.add_parser(
        "logs",
        parents=[common],
        help="print the tail of the user-owned log file of the instance",
        description=(
            "print the last lines of "
            "~/.local/state/log/dci-github-stream/<instance>.log, the log "
            "file the unit writes; journald keeps a second copy which, on "
            "systemd 239, is only readable by root"
        ),
    )
    logs.add_argument(
        "--lines",
        type=int,
        default=20,
        metavar="N",
        help="number of lines to print (default: 20)",
    )
    logs.add_argument(
        "--follow",
        "-f",
        action="store_true",
        help=(
            "keep printing new lines with 'tail -F', which re-opens the "
            "file by name so it survives the rotation to <log>.1"
        ),
    )
    logs.set_defaults(func=command_logs)

    uninstall = subparsers.add_parser(
        "uninstall",
        parents=[common],
        help="disable and stop the unit, keeping the two data files",
    )
    uninstall.set_defaults(func=command_uninstall)
    return parser


def main(argv=None):
    "main entry point"
    if argv is None:
        argv = sys.argv
    parser = build_parser()
    args = parser.parse_args(argv[1:])
    try:
        args.instance = check_instance(getattr(args, "instance", DEFAULT_INSTANCE))
    except InstallerError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 2
    args.dry_run = bool(getattr(args, "dry_run", False))
    try:
        return args.func(args)
    except InstallerError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return exc.returncode


if __name__ == "__main__":
    sys.exit(main())

# github_stream_service.py ends here
