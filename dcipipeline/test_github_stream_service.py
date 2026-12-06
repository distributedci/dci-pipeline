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
        match: '^/dci-rerun'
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
    assert "install dci-pipeline >= 0.18.0" in err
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


# test_github_stream_service.py ends here
