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

"""tests for dci-install-github-stream-service

The systemd user manager, loginctl, journalctl and dci-github-stream are
replaced by small shell scripts put first in PATH, so the tests never
talk to a real systemd, never need privileges and never touch the home
directory of the person running them.
"""

import json
import os
import pathlib
import shlex
import stat
import subprocess
import sys

import pytest

from dcipipeline import github_stream_service as service

ROOT = pathlib.Path(service.__file__).resolve().parent.parent
RULES = """
commands:
  launch: "true"
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: rerun
        match:
          - 'action == created'
          - 'comment.body =~ ^/dci-rerun'
        action: run
        command: launch
"""

SOURCE = "mosquitto_sub -h broker.example.com -t github/events -v"

SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
cmd=""
for arg in "$@"; do
    case "$arg" in
        --user|--quiet|--now) ;;
        *) cmd="$arg"; break ;;
    esac
done
case "$cmd" in
    daemon-reload) exit 0 ;;
    enable) touch "$FAKE_STATE/enabled"; exit 0 ;;
    disable) rm -f "$FAKE_STATE/enabled" "$FAKE_STATE/active"; exit 0 ;;
    is-active)
        if [ -f "$FAKE_STATE/active" ]; then echo active; exit 0; fi
        echo inactive
        exit 3 ;;
    is-enabled)
        if [ -f "$FAKE_STATE/enabled" ]; then echo enabled; exit 0; fi
        echo disabled
        exit 1 ;;
    start) touch "$FAKE_STATE/active"; exit 0 ;;
    restart) touch "$FAKE_STATE/active"; exit 0 ;;
esac
exit 0
"""

LOGINCTL = """#!/bin/sh
echo "loginctl $*" >> "$FAKE_LOG"
case "$1" in
    show-user)
        if [ -f "$FAKE_STATE/linger" ]; then echo yes; else echo no; fi
        exit 0 ;;
    enable-linger)
        if [ -n "$FAKE_LINGER_FAIL" ]; then
            echo "polkit denied the request" >&2
            exit 1
        fi
        touch "$FAKE_STATE/linger"
        exit 0 ;;
esac
exit 0
"""

JOURNALCTL = """#!/bin/sh
echo "journalctl $*" >> "$FAKE_LOG"
echo "dci-github-stream@github: waiting for events"
exit 0
"""

# systemctl that accepts start but reports the unit as activating afterwards:
# with Restart=always a crash-looping unit is activating (auto-restart)
DYING_SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
cmd=""
for arg in "$@"; do
    case "$arg" in
        --user|--quiet|--now) ;;
        *) cmd="$arg"; break ;;
    esac
done
case "$cmd" in
    is-active) echo activating; exit 3 ;;
    is-enabled) echo enabled; exit 0 ;;
    start|restart) exit 0 ;;
esac
exit 0
"""

# systemctl whose unit is briefly active right after start and then keeps
# dying: this is what a crash loop looks like on a real systemd, where the
# application is active while it boots before it exits
TRANSIENT_SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
cmd=""
for arg in "$@"; do
    case "$arg" in
        --user|--quiet|--now) ;;
        *) cmd="$arg"; break ;;
    esac
done
case "$cmd" in
    daemon-reload) exit 0 ;;
    enable) touch "$FAKE_STATE/enabled"; exit 0 ;;
    is-active)
        n=0
        [ -f "$FAKE_STATE/polls" ] && n=$(cat "$FAKE_STATE/polls")
        n=$((n + 1))
        echo "$n" > "$FAKE_STATE/polls"
        if [ "$n" -le 1 ]; then echo inactive; exit 3; fi
        if [ "$n" -le 3 ]; then echo active; exit 0; fi
        echo activating
        exit 3 ;;
    is-enabled) echo disabled; exit 1 ;;
    start|restart) exit 0 ;;
esac
exit 0
"""

GITHUB_STREAM = """#!/bin/sh
echo "dci-github-stream $*" >> "$FAKE_LOG"
exit "${FAKE_CHECK_RC:-0}"
"""


class Sandbox:
    "a temporary home, a fake PATH and a unit template directory"

    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.log = tmp_path / "calls.log"
        self.units = tmp_path / "units"
        self.units.mkdir()
        runtime = tmp_path / "run"
        runtime.mkdir()
        for name, body in (
            ("systemctl", SYSTEMCTL),
            ("loginctl", LOGINCTL),
            ("journalctl", JOURNALCTL),
            ("dci-github-stream", GITHUB_STREAM),
        ):
            path = self.bin / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", str(self.bin) + os.pathsep + os.defpath)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        monkeypatch.setenv(service.UNIT_DIR_ENV, str(self.units))
        monkeypatch.setenv("FAKE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_STATE", str(self.state))
        monkeypatch.delenv("FAKE_CHECK_RC", raising=False)
        monkeypatch.delenv("FAKE_LINGER_FAIL", raising=False)

    def install_template(self):
        "copy the real unit template into the fake unit directory"
        source = ROOT / "systemd" / service.UNIT_TEMPLATE
        destination = self.units / service.UNIT_TEMPLATE
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        return destination

    def write_rules(self, text=RULES):
        "write the rules file of the default instance"
        path = service.rules_file(service.DEFAULT_INSTANCE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def calls(self):
        "return the recorded calls"
        if not self.log.is_file():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def calls_with(self, prefix):
        "return the recorded calls starting with a prefix"
        return [line for line in self.calls() if line.startswith(prefix)]

    def files(self):
        "return every file created below the sandbox"
        return sorted(path for path in self.root.rglob("*") if path.is_file())


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    "prepare an isolated environment for the installer"
    box = Sandbox(tmp_path, monkeypatch)
    box.install_template()
    # never wait between unit polls in the tests
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    return box


def test_install_writes_a_private_env_file_and_enables_the_unit(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    env = service.env_file(service.DEFAULT_INSTANCE)
    assert env.read_text(encoding="utf-8") == (
        f"{service.ENV_VAR}={shlex.quote(SOURCE)}\n"
        f"{service.RULES_VAR}={shlex.quote(str(rules))}\n"
    )
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    calls = sandbox.calls()
    assert "systemctl --user daemon-reload" in calls
    assert f"systemctl --user enable {service.unit_name('github')}" in calls
    assert f"systemctl --user start {service.unit_name('github')}" in calls
    assert f"dci-github-stream --check-config --config {rules}" in calls
    assert not [line for line in calls if line.startswith("sudo")]
    out = capsys.readouterr().out
    assert "env file:" in out
    assert "started" in out
    assert str(service.log_file("github")) in out


def test_install_is_idempotent_and_does_not_restart(sandbox, capsys):
    rules = sandbox.write_rules()
    arguments = [
        "prog",
        "install",
        "--source",
        SOURCE,
        "--linger",
        "--rules",
        str(rules),
    ]
    assert service.main(arguments) == 0
    env = service.env_file(service.DEFAULT_INSTANCE)
    content = env.read_text(encoding="utf-8")
    before = env.stat().st_mtime_ns
    capsys.readouterr()

    assert service.main(arguments) == 0

    assert env.read_text(encoding="utf-8") == content
    assert env.stat().st_mtime_ns == before
    assert "unchanged" in capsys.readouterr().out
    assert not sandbox.calls_with(
        f"systemctl --user restart {service.unit_name('github')}"
    )
    assert (
        sandbox.calls().count(f"systemctl --user start {service.unit_name('github')}")
        == 1
    )


def test_install_keeps_an_existing_transport(sandbox):
    rules = sandbox.write_rules()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    assert service.main(["prog", "install", "--linger", "--rules", str(rules)]) == 0
    assert service.read_source(service.env_file("github")) == SOURCE


def test_install_fails_when_the_unit_dies_immediately(sandbox, monkeypatch, capsys):
    rules = sandbox.write_rules()
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    (sandbox.bin / "systemctl").write_text(DYING_SYSTEMCTL, encoding="utf-8")
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        != 0
    )
    err = capsys.readouterr().err
    assert "did not stay active after start" in err
    assert "logs" in err
    assert f"journalctl --user-unit {service.unit_name('github')}" in err


def test_install_fails_when_the_unit_is_only_transiently_active(
    sandbox, monkeypatch, capsys
):
    rules = sandbox.write_rules()
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    (sandbox.bin / "systemctl").write_text(TRANSIENT_SYSTEMCTL, encoding="utf-8")
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        != 0
    )
    err = capsys.readouterr().err
    assert "did not stay active after start" in err
    assert "logs" in err


def test_install_rejects_an_invalid_configuration_without_side_effects(
    sandbox, monkeypatch, capsys
):
    rules = sandbox.write_rules()
    monkeypatch.setenv("FAKE_CHECK_RC", "1")
    assert (
        service.main(["prog", "install", "--source", SOURCE, "--rules", str(rules)])
        != 0
    )
    assert not service.env_file("github").exists()
    calls = sandbox.calls()
    assert calls == [f"dci-github-stream --check-config --config {rules}"]
    assert "invalid" in capsys.readouterr().err


def test_install_requires_the_unit_template(sandbox, capsys):
    rules = sandbox.write_rules()
    (sandbox.units / service.UNIT_TEMPLATE).unlink()
    assert (
        service.main(["prog", "install", "--source", SOURCE, "--rules", str(rules)])
        != 0
    )
    err = capsys.readouterr().err
    assert service.UNIT_TEMPLATE in err
    assert "install dci-pipeline >= 0.19.0" in err
    assert not service.env_file("github").exists()
    assert not sandbox.calls_with("systemctl ")


def test_install_requires_a_transport(sandbox, capsys):
    rules = sandbox.write_rules()
    assert service.main(["prog", "install", "--rules", str(rules)]) != 0
    err = capsys.readouterr().err
    assert service.ENV_VAR in err
    assert not service.env_file("github").exists()


def test_install_requires_the_rules_file(sandbox, capsys):
    assert service.main(["prog", "install", "--source", SOURCE, "--linger"]) != 0
    err = capsys.readouterr().err
    assert "rules file not found" in err
    assert not sandbox.calls_with("systemctl ")


def test_install_reports_disabled_linger(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(["prog", "install", "--source", SOURCE, "--rules", str(rules)])
        == 1
    )
    captured = capsys.readouterr()
    user = service.current_user()
    assert f"sudo loginctl enable-linger {user}" in captured.err
    assert "reboot" in captured.err
    assert "state:" in captured.out
    assert not sandbox.calls_with("loginctl enable-linger")


def test_install_failing_linger_still_reports_the_advice(sandbox, monkeypatch, capsys):
    rules = sandbox.write_rules()
    monkeypatch.setenv("FAKE_LINGER_FAIL", "1")
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert f"sudo loginctl enable-linger {service.current_user()}" in err
    assert "reboot" in err


def test_status_json_is_exactly_one_object(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    capsys.readouterr()
    assert service.main(["prog", "status", "--json"]) == 0
    out = capsys.readouterr().out
    status = json.loads(out)
    assert isinstance(status, dict)
    assert status["instance"] == "github"
    assert status["active"] is True
    assert status["enabled"] is True
    assert status["linger"] is True
    assert status["source"] == SOURCE
    assert status["rules_exists"] is True
    assert status["env_file_exists"] is True
    assert status["last_log"]
    assert out.strip().count("\n") == 0


def test_status_is_non_zero_when_inactive(sandbox, capsys):
    assert service.main(["prog", "status", "--json"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["active"] is False
    assert status["linger"] is False


def test_status_reports_an_unknown_linger(sandbox, capsys):
    systemctl_state = sandbox.state / "active"
    systemctl_state.touch()
    (sandbox.bin / "loginctl").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    assert service.main(["prog", "status", "--json"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["linger"] is None


def test_uninstall_keeps_the_data_files(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    capsys.readouterr()
    assert service.main(["prog", "uninstall"]) == 0
    out = capsys.readouterr().out
    assert (
        f"systemctl --user disable --now {service.unit_name('github')}"
        in sandbox.calls()
    )
    assert rules.is_file()
    assert service.env_file("github").is_file()
    assert str(rules) in out
    assert str(service.env_file("github")) in out
    assert str(service.log_file("github")) in out


def test_installer_never_uses_sudo_and_writes_only_in_the_home(sandbox):
    rules = sandbox.write_rules()
    before = set(sandbox.files())
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    created = [path for path in sandbox.files() if path not in before]
    assert created
    for path in created:
        # the fake systemd tools keep their state in the sandbox
        assert (
            sandbox.home in path.parents
            or path == sandbox.log
            or path.parent == sandbox.state
        ), path
    for line in sandbox.calls():
        assert "sudo" not in line.split()


@pytest.mark.parametrize("instance", ["a/b", "", "with space"])
def test_invalid_instance_names_are_refused(sandbox, capsys, instance):
    assert service.main(["prog", "--instance", instance, "status"]) == 2
    assert "invalid instance name" in capsys.readouterr().err


def test_instance_can_be_given_before_or_after_the_subcommand(sandbox):
    assert service.main(["prog", "--instance", "other", "status"]) == 1
    assert service.main(["prog", "status", "--instance", "other"]) == 1
    rules = service.rules_file("other")
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text(RULES, encoding="utf-8")
    assert (
        service.main(
            ["prog", "--instance", "other", "install", "--source", SOURCE, "--linger"]
        )
        == 0
    )
    assert service.env_file("other").is_file()
    assert any(
        f"systemctl --user enable {service.unit_name('other')}" == line
        for line in sandbox.calls()
    )


def test_the_wrapper_is_an_executable_script():
    wrapper = ROOT / "tools" / "dci-install-github-stream-service"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT)
    environment["PYTHON"] = sys.executable
    result = subprocess.run(
        [str(wrapper), "--help"], capture_output=True, text=True, env=environment
    )
    assert result.returncode == 0
    assert "install" in result.stdout


def test_the_unit_template_is_shipped_and_referenced():
    unit = (ROOT / "systemd" / service.UNIT_TEMPLATE).read_text(encoding="utf-8")
    assert "EnvironmentFile=-%h/.config/dci-pipeline/%i-stream" in unit
    assert "RestartPreventExitStatus=78" in unit
    assert "WantedBy=default.target" in unit
    assert "WorkingDirectory=%h" in unit
    assert "StartLimitIntervalSec=" in unit
    assert "StartLimitBurst=" in unit
    assert "TimeoutStopSec=" in unit
    assert "network-online.target" not in unit
    assert "/home" not in unit
    assert 'eval "$${DCI_GITHUB_STREAM_SOURCE}"' in unit
    assert ". %h/.config/dci-pipeline/config" in unit
    # the application writes and rotates the user-owned log file itself;
    # journald stays a second sink through the standard output
    assert "--log-file" in unit
    assert "%h/.local/state/log/dci-github-stream" in unit
    assert "$${DCI_GITHUB_STREAM_RULES:-" in unit
    assert "tee" not in unit
    assert "LogsDirectory=" not in unit
    assert "StandardOutput=append:" not in unit


def test_install_dry_run_writes_nothing_and_calls_no_systemctl(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(
            [
                "prog",
                "install",
                "--dry-run",
                "--source",
                SOURCE,
                "--linger",
                "--rules",
                str(rules),
            ]
        )
        == 0
    )
    assert not service.env_file(service.DEFAULT_INSTANCE).exists()
    assert not sandbox.calls_with("systemctl ")
    assert not sandbox.calls_with("loginctl ")
    out = capsys.readouterr().out
    assert str(service.env_file(service.DEFAULT_INSTANCE)) in out
    assert SOURCE in out
    assert str(sandbox.units / service.UNIT_TEMPLATE) in out
    assert "systemctl --user daemon-reload" in out
    assert f"systemctl --user enable {service.unit_name('github')}" in out
    assert f"systemctl --user start {service.unit_name('github')}" in out
    assert f"dci-github-stream --check-config --config {rules}" in sandbox.calls()


def test_install_dry_run_with_an_invalid_configuration_writes_nothing(
    sandbox, monkeypatch, capsys
):
    rules = sandbox.write_rules()
    # a pre-existing enabled and active unit must be left alone
    (sandbox.state / "enabled").touch()
    (sandbox.state / "active").touch()
    monkeypatch.setenv("FAKE_CHECK_RC", "1")
    assert (
        service.main(
            ["prog", "install", "--dry-run", "--source", SOURCE, "--rules", str(rules)]
        )
        != 0
    )
    assert not service.env_file(service.DEFAULT_INSTANCE).exists()
    assert not sandbox.calls_with("systemctl ")
    assert (sandbox.state / "enabled").is_file()
    assert (sandbox.state / "active").is_file()
    assert "invalid" in capsys.readouterr().err


def test_install_accepts_config_as_an_alias_of_rules(sandbox):
    rules = sandbox.write_rules()
    assert (
        service.main(
            [
                "prog",
                "install",
                "--dry-run",
                "--source",
                SOURCE,
                "--config",
                str(rules),
            ]
        )
        == 0
    )
    assert f"dci-github-stream --check-config --config {rules}" in sandbox.calls()


def test_install_records_the_rules_path_used_by_the_unit(sandbox, capsys):
    sandbox.write_rules()
    alt = sandbox.root / "alt.yml"
    alt.write_text(RULES, encoding="utf-8")
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(alt)]
        )
        == 0
    )
    env = service.env_file("github")
    assert f"{service.RULES_VAR}={shlex.quote(str(alt))}" in env.read_text(
        encoding="utf-8"
    )
    assert f"rules:          {alt}" in capsys.readouterr().out
    # the unit consumes the recorded path at runtime, not only --check-config
    unit = (ROOT / "systemd" / service.UNIT_TEMPLATE).read_text(encoding="utf-8")
    assert "$${DCI_GITHUB_STREAM_RULES:-" in unit
    capsys.readouterr()
    assert service.main(["prog", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["rules"] == str(alt)
    assert status["rules_exists"] is True


def test_status_falls_back_to_the_default_rules_file(sandbox, capsys):
    # an environment file with only DCI_GITHUB_STREAM_SOURCE keeps resolving
    # to <instance>-stream.yml
    env = service.env_file("github")
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(f"{service.ENV_VAR}={shlex.quote(SOURCE)}\n", encoding="utf-8")
    sandbox.write_rules()
    assert service.main(["prog", "status", "--json"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["rules"] == str(service.rules_file("github"))
    assert status["source"] == SOURCE


def test_uninstall_dry_run_keeps_the_unit_enabled(sandbox, capsys):
    rules = sandbox.write_rules()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    capsys.readouterr()
    sandbox.log.write_text("", encoding="utf-8")
    assert service.main(["prog", "uninstall", "--dry-run"]) == 0
    assert (sandbox.state / "enabled").is_file()
    assert (sandbox.state / "active").is_file()
    assert not sandbox.calls_with("systemctl ")
    out = capsys.readouterr().out
    assert f"systemctl --user disable --now {service.unit_name('github')}" in out


def unit_execstart_body(home, instance="github"):
    "return the bash body of the ExecStart line, with the specifiers resolved"
    unit = (ROOT / "systemd" / service.UNIT_TEMPLATE).read_text(encoding="utf-8")
    line = next(
        candidate
        for candidate in unit.splitlines()
        if candidate.startswith("ExecStart=")
    )
    body = line.split("'", 1)[1].rsplit("'", 1)[0]
    return body.replace("%h", str(home)).replace("%i", instance).replace("$$", "$")


def stream_log(instance="github"):
    "return the content of the user-owned log file the unit writes"
    path = service.log_file(instance)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def capture_stream_transport(
    sandbox, source, config=None, config_mode=None, rules=None
):
    """run the ExecStart bash body and a dci-github-stream that records stdin

    Return the completed process and the bytes dci-github-stream received.
    """
    config_path = service.config_dir() / "config"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config is not None:
        config_path.write_text(config, encoding="utf-8")
        if config_mode is not None:
            config_path.chmod(config_mode)
    captured = sandbox.state / "stream"
    stream = sandbox.bin / "dci-github-stream"
    # mimic the real writer: dci-github-stream appends its own output to the
    # file given by --log-file, creating the directory, and keeps writing to
    # its standard output so journald stays the second sink
    stream.write_text(
        "#!/bin/sh\n"
        'log=""\n'
        'prev=""\n'
        'for arg in "$@"; do\n'
        '    if [ "$prev" = "--log-file" ]; then log="$arg"; fi\n'
        '    prev="$arg"\n'
        "done\n"
        'printf \'%s\\n\' "$@" > "$FAKE_STATE/stream-args"\n'
        'cat > "$FAKE_STATE/stream"\n'
        'echo "stream done"\n'
        'if [ -n "$log" ]; then\n'
        '    mkdir -p "$(dirname "$log")"\n'
        '    echo "stream done" >> "$log"\n'
        "fi\n",
        encoding="utf-8",
    )
    stream.chmod(0o755)
    environment = dict(os.environ)
    environment[service.ENV_VAR] = source
    if rules is not None:
        environment[service.RULES_VAR] = str(rules)
    result = subprocess.run(
        ["bash", "-c", unit_execstart_body(sandbox.home)],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    data = captured.read_text(encoding="utf-8") if captured.is_file() else ""
    return result, data


def test_unit_transport_evaluates_a_quoted_argument_and_a_pipe(sandbox):
    # a quoted argument containing a space and a pipe only work because the
    # transport is evaluated (eval), not just expanded ($VAR)
    source = "printf '%s\\n' \"github/# topic\" | cat"
    result, data = capture_stream_transport(sandbox, source)
    assert result.returncode == 0, result.stderr
    assert data == "github/# topic\n"
    # the unit also writes the output to a user-owned log file, and keeps
    # writing to its standard output (journald is the second sink)
    log = service.log_file("github")
    assert log == sandbox.home / ".local/state/log/dci-github-stream/github.log"
    assert log.is_file()
    assert stream_log() == "stream done\n"
    assert result.stdout == "stream done\n"
    # the log file never holds the transport command itself
    assert service.ENV_VAR not in stream_log()
    assert "printf" not in stream_log()


def test_unit_transport_expands_a_variable_from_the_central_config(sandbox):
    source = 'printf "%s\\n" "$MQTT_TOKEN"'
    result, data = capture_stream_transport(
        sandbox, source, config="MQTT_TOKEN=s3cret-token\n"
    )
    assert result.returncode == 0, result.stderr
    assert data == "s3cret-token\n"


@pytest.mark.parametrize("config_mode", [None, 0o000])
def test_unit_transport_tolerates_a_missing_or_unreadable_central_config(
    sandbox, config_mode
):
    source = "printf '%s\\n' literal"
    config = "MQTT_TOKEN=unused\n" if config_mode is not None else None
    result, data = capture_stream_transport(
        sandbox, source, config=config, config_mode=config_mode
    )
    assert result.returncode == 0, result.stderr
    assert data == "literal\n"


def test_unit_exit_status_survives_the_pipe(sandbox):
    # pipefail keeps the exit status of the transport through the pipe, so a
    # failing transport is still reported by systemd (ExecMainStatus); its
    # standard error is appended to the user-owned log file
    source = "sh -c 'echo boom >&2; exit 3'"
    result, _ = capture_stream_transport(sandbox, source)
    assert result.returncode == 3
    assert "boom" in stream_log()
    assert "stream done" in result.stdout


def test_unit_uses_the_rules_path_recorded_in_the_env_file(sandbox):
    alt = sandbox.root / "alt.yml"
    alt.write_text(RULES, encoding="utf-8")
    result, _ = capture_stream_transport(sandbox, "printf '%s\\n' event", rules=alt)
    assert result.returncode == 0, result.stderr
    arguments = (sandbox.state / "stream-args").read_text(encoding="utf-8")
    assert arguments.splitlines()[:2] == ["--config", str(alt)]


def test_unit_falls_back_to_the_default_rules_file(sandbox):
    # an older environment file only carries DCI_GITHUB_STREAM_SOURCE; the
    # :- default of the unit keeps it working
    result, _ = capture_stream_transport(sandbox, "printf '%s\\n' event")
    assert result.returncode == 0, result.stderr
    arguments = (sandbox.state / "stream-args").read_text(encoding="utf-8")
    assert arguments.splitlines()[:2] == ["--config", str(service.rules_file("github"))]


def test_last_log_line_reads_the_log_file_without_journalctl(sandbox):
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("first\ndecision: repo=a action=opened\n\n", encoding="utf-8")
    assert service.last_log_line("github") == "decision: repo=a action=opened"
    assert not sandbox.calls_with("journalctl ")


def test_last_log_line_reads_only_the_tail_of_a_big_file(sandbox):
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(("x" * 100 + "\n") * 200 + "very last line\n", encoding="utf-8")
    assert path.stat().st_size > service.LOG_TAIL_BYTES
    assert service.last_log_line("github") == "very last line"


def test_last_log_line_falls_back_to_the_journal(sandbox):
    assert service.last_log_line("github") == (
        "dci-github-stream@github: waiting for events"
    )
    assert sandbox.calls_with("journalctl --user -u dci-github-stream@github")


def test_last_log_line_falls_back_to_the_rotated_file(sandbox):
    log = service.log_file("github")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("", encoding="utf-8")
    rotated = service.rotated_log_file("github")
    rotated.write_text("previous\nlast of the rotated file\n", encoding="utf-8")
    assert service.last_log_line("github") == "last of the rotated file"
    assert not sandbox.calls_with("journalctl ")


def test_logs_reads_the_rotated_file_when_the_active_one_is_empty(sandbox, capsys):
    log = service.log_file("github")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("", encoding="utf-8")
    rotated = service.rotated_log_file("github")
    rotated.write_text("old 1\nold 2\n", encoding="utf-8")
    assert service.main(["prog", "logs", "--lines", "1"]) == 0
    assert capsys.readouterr().out.splitlines() == ["old 2"]


def test_status_reports_the_log_file(sandbox, capsys):
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("decision: repo=a action=opened\n", encoding="utf-8")
    assert service.main(["prog", "status", "--json"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["log_file"] == str(path)
    assert status["last_log"] == "decision: repo=a action=opened"
    assert not sandbox.calls_with("journalctl ")
    assert service.main(["prog", "status"]) == 1
    out = capsys.readouterr().out
    assert "log file:" in out
    assert str(path) in out


def test_logs_prints_the_tail(sandbox, capsys):
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"line {index}" for index in range(1, 31)) + "\n")
    assert service.main(["prog", "logs", "--lines", "3"]) == 0
    assert capsys.readouterr().out.splitlines() == ["line 28", "line 29", "line 30"]


def test_logs_follow_reopens_the_file_by_name(sandbox):
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("line\n", encoding="utf-8")
    tail = sandbox.bin / "tail"
    tail.write_text('#!/bin/sh\necho "tail $*" >> "$FAKE_LOG"\n', encoding="utf-8")
    tail.chmod(0o755)
    assert service.main(["prog", "logs", "--follow"]) == 0
    # -F, not -f: tail re-opens the file by name so it survives the 10 MB
    # rotation of the log file to <log>.1
    assert sandbox.calls_with("tail ") == [f"tail -n 20 -F {path}"]


def test_logs_reports_a_missing_log_file(sandbox, capsys):
    path = service.log_file("github")
    assert service.main(["prog", "logs"]) != 0
    err = capsys.readouterr().err
    assert str(path) in err
    assert "systemctl --user status dci-github-stream@github.service" in err
    assert not sandbox.calls_with("sudo")


def test_status_never_prints_the_expanded_secret(sandbox, capsys):
    rules = sandbox.write_rules()
    config = service.config_dir() / "config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("MQTT_TOKEN=s3cret-token\n", encoding="utf-8")
    source = 'mosquitto_sub -h broker.example.com -t github/events -u "$MQTT_TOKEN"'
    assert (
        service.main(
            ["prog", "install", "--source", source, "--linger", "--rules", str(rules)]
        )
        == 0
    )
    capsys.readouterr()
    assert service.main(["prog", "status"]) == 0
    text = capsys.readouterr().out
    assert "s3cret-token" not in text
    assert "$MQTT_TOKEN" in text
    assert service.main(["prog", "status", "--json"]) == 0
    as_json = capsys.readouterr().out
    assert "s3cret-token" not in as_json
    assert "$MQTT_TOKEN" in as_json


def test_logs_follow_targets_the_live_file_when_the_rotated_one_exists(sandbox):
    # --follow always follows the live file, even when the rotated .1
    # generation exists: tail -F re-opens it by name across a rotation
    path = service.log_file("github")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    service.rotated_log_file("github").write_text("old\n", encoding="utf-8")
    tail = sandbox.bin / "tail"
    tail.write_text('#!/bin/sh\necho "tail $*" >> "$FAKE_LOG"\n', encoding="utf-8")
    tail.chmod(0o755)
    assert service.main(["prog", "logs", "--follow"]) == 0
    assert sandbox.calls_with("tail ") == [f"tail -n 20 -F {path}"]


def test_unit_sends_the_transport_stderr_to_the_log_file(sandbox):
    unit = (ROOT / "systemd" / service.UNIT_TEMPLATE).read_text(encoding="utf-8")
    # the shell opens the redirect before the application creates the
    # directory, so the body has to bootstrap it first
    assert "mkdir -p %h/.local/state/log/dci-github-stream" in unit
    assert "2>>%h/.local/state/log/dci-github-stream/%i.log" in unit
    assert "tee" not in unit
    source = "sh -c 'echo transport-broke >&2; echo event'"
    result, data = capture_stream_transport(sandbox, source)
    assert result.returncode == 0, result.stderr
    assert data == "event\n"
    assert "transport-broke" in stream_log()


def test_wait_for_active_requires_the_unit_to_be_active(sandbox, monkeypatch):
    states = iter(
        [
            {"active": False, "state": "activating"},
            {"active": False, "state": "auto-restart"},
            {"active": True, "state": "active"},
            {"active": True, "state": "active"},
            {"active": True, "state": "active"},
        ]
    )
    monkeypatch.setattr(service, "service_state", lambda instance: next(states))
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    state = service.wait_for_active("github")
    # the poll keeps going while systemd is (re)starting the unit, and only
    # accepts it after several consecutive active polls
    assert state["active"] is True
    assert state["stable"] is True
    assert service.unit_failed(state) is False
    # only an active unit that stayed active counts as a success:
    # with Restart=always a crash-looping unit is activating (auto-restart),
    # and is briefly active right after start
    assert service.unit_failed({"active": True, "stable": False}) is True
    assert service.unit_failed({"active": False, "state": "activating"}) is True
    assert service.unit_failed({"active": False, "state": "auto-restart"}) is True
    assert service.unit_failed({"active": False, "state": "failed"}) is True
    assert service.unit_failed({"active": False, "state": "inactive"}) is True


def test_wait_for_active_rejects_a_transiently_active_unit(sandbox, monkeypatch):
    states = iter(
        [{"active": True, "state": "active"}, {"active": True, "state": "active"}]
        + [{"active": False, "state": "activating"}] * 30
    )
    monkeypatch.setattr(service, "service_state", lambda instance: next(states))
    monkeypatch.setattr(service, "service_restarts", lambda instance: 0)
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    state = service.wait_for_active("github")
    # a unit that is active while it boots and then dies has not started
    assert state["active"] is False
    assert state["stable"] is False
    assert service.unit_failed(state) is True


def test_wait_for_active_reports_a_crash_loop_before_the_window_ends(
    sandbox, monkeypatch
):
    polls = []

    def fake_state(instance):
        polls.append(1)
        return {"active": False, "state": "activating"}

    restarts = iter([0, 0, 3])
    monkeypatch.setattr(service, "service_state", fake_state)
    monkeypatch.setattr(service, "service_restarts", lambda instance: next(restarts))
    monkeypatch.setattr(service, "POLL_INTERVAL", 0)
    state = service.wait_for_active("github")
    assert state["restarts"] == 3
    # a unit that systemd had to restart and that never became active has
    # failed to start, so install fails without waiting the full window
    assert service.unit_failed(state) is True
    assert len(polls) == 3


def test_service_restarts_is_zero_when_the_property_is_unavailable(
    sandbox, monkeypatch
):
    (sandbox.bin / "systemctl").write_text(
        '#!/bin/sh\necho "unknown property NRestarts" >&2\nexit 1\n', encoding="utf-8"
    )
    assert service.service_restarts("github") == 0


def test_relative_rules_are_recorded_and_reported_resolved(
    sandbox, capsys, monkeypatch
):
    workdir = sandbox.root / "work"
    workdir.mkdir()
    (workdir / "alt.yml").write_text(RULES, encoding="utf-8")
    monkeypatch.chdir(workdir)
    assert (
        service.main(
            [
                "prog",
                "install",
                "--source",
                SOURCE,
                "--linger",
                "--rules",
                "alt.yml",
            ]
        )
        == 0
    )
    resolved = (workdir / "alt.yml").resolve()
    content = service.env_file("github").read_text(encoding="utf-8")
    assert f"{service.RULES_VAR}={shlex.quote(str(resolved))}" in content
    capsys.readouterr()
    assert service.main(["prog", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["rules"] == str(resolved)
    assert status["rules_exists"] is True


def test_install_without_rules_keeps_the_recorded_rules(sandbox, capsys):
    sandbox.write_rules()
    alt = sandbox.root / "alt.yml"
    alt.write_text(RULES, encoding="utf-8")
    resolved = alt.resolve()
    assert (
        service.main(
            ["prog", "install", "--source", SOURCE, "--linger", "--rules", str(alt)]
        )
        == 0
    )
    assert service.read_rules(service.env_file("github")) == str(resolved)
    capsys.readouterr()
    # a plain install --source must not fall back to <instance>-stream.yml
    # and forget the rules path the previous install recorded
    assert service.main(["prog", "install", "--source", SOURCE, "--linger"]) == 0
    assert service.read_rules(service.env_file("github")) == str(resolved)
    out = capsys.readouterr().out
    assert f"rules:          {resolved}" in out


# test_github_stream_service.py ends here
