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

"""tests for dci-github-stream

The GitHub client, the command runner and the authorization resolver are
replaced by fakes so that the tests never touch the network nor run a
command, except for the tests of the command runner itself.
"""

import copy
import json
import logging
import pathlib
import re

import pytest
import yaml

from dcipipeline import github_stream

PR_URL = "https://api.github.com/repos/dci-labs/grout/pulls/42"
PR_HTML_URL = "https://github.com/dci-labs/grout/pull/42"
COMMENTS_URL = f"{PR_URL}/comments"
REPO = "dci-labs/grout"

ROOT = pathlib.Path(github_stream.__file__).resolve().parent.parent


#
# fakes
#


class FakeClient:
    "fake GitHub client recording the calls"

    dry_run = False

    def __init__(self, pr_body="", files=(), member_orgs=(), collaborators=()):
        self.calls = []
        self.reads = []
        self.pr_body = pr_body
        self.files = tuple(files)
        self.member_orgs = set(member_orgs)
        self.collaborators = set(collaborators)

    def post_comment(self, comments_url, body):
        self.calls.append(("comment", comments_url, body))
        return 201, {}

    def set_status(self, pulls_url, state, description, context=None):
        self.calls.append(("status", state, description))
        return 201, {}

    def get_pr_body(self, pulls_url):
        self.reads.append(("get_pr_body", pulls_url))
        return self.pr_body

    def get_pr_files(self, repo, number):
        self.reads.append(("get_pr_files", repo, number))
        return self.files

    def is_org_member(self, org, user):
        self.reads.append(("is_org_member", org, user))
        return (org, user) in self.member_orgs

    def is_collaborator(self, org, repo, user):
        self.reads.append(("is_collaborator", org, repo, user))
        return (org, repo, user) in self.collaborators

    def kinds(self):
        "return the kinds of the recorded calls"
        return [call[0] for call in self.calls]

    def read_kinds(self):
        "return the kinds of the recorded reads"
        return [call[0] for call in self.reads]


class FakeRunner:
    "fake command runner returning scripted results"

    dry_run = False

    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []

    def _next(self):
        if self.results:
            return self.results.pop(0)
        return github_stream.CommandResult(rc=0)

    def command(self, code, timeout=None):
        self.calls.append((code, None))
        return self._next()

    def command_pr_body(self, code, pr_body, timeout=None):
        self.calls.append((code, pr_body))
        return self._next()


class FakeAuth:
    "fake authorization resolver"

    def __init__(self, allowed=True):
        self.value = allowed
        self.requests = []

    def allowed(self, spec, org, repo, sender):
        self.requests.append((spec, org, repo, sender))
        return self.value


#
# helpers
#


def repo_payload(repo=REPO):
    "return the repository part of a payload"
    org, name = repo.split("/")
    return {"full_name": repo, "name": name, "owner": {"login": org}}


def comment_payload(
    body="/dci-rerun",
    repo=REPO,
    sender="alice",
    action="created",
    labels=(),
    event_name="issue_comment",
):
    "build an issue_comment payload"
    return {
        "action": action,
        "x-github-event": event_name,
        "comment": {"body": body},
        "issue": {
            "number": 42,
            "comments_url": COMMENTS_URL,
            "pull_request": {"url": PR_URL, "html_url": PR_HTML_URL},
            "labels": [{"name": label} for label in labels],
        },
        "repository": repo_payload(repo),
        "sender": {"login": sender} if sender is not None else {},
    }


def pr_payload(
    action="opened",
    repo=REPO,
    body="",
    base_ref="main",
    sender="alice",
    labels=(),
    merged=False,
    label=None,
    number=42,
    event_name="pull_request",
):
    "build a pull_request payload"
    payload = {
        "action": action,
        "x-github-event": event_name,
        "number": number,
        "pull_request": {
            "number": number,
            "html_url": PR_HTML_URL,
            "url": PR_URL,
            "comments_url": COMMENTS_URL,
            "body": body,
            "base": {"ref": base_ref, "repo": repo_payload(repo)},
            "head": {"ref": "feature", "sha": "deadbeef"},
            "labels": [{"name": item} for item in labels],
            "merged": merged,
        },
        "repository": repo_payload(repo),
        "sender": {"login": sender},
    }
    if label is not None:
        payload["label"] = {"name": label}
    return payload


def issues_payload(action="opened", repo=REPO, sender="alice"):
    "build an issues payload, which carries no pull request at all"
    return {
        "action": action,
        "x-github-event": "issues",
        "issue": {"number": 42, "comments_url": COMMENTS_URL, "labels": []},
        "repository": repo_payload(repo),
        "sender": {"login": sender},
    }


def envelope(payload, event=None):
    "wrap a GitHub webhook payload the way the DCI events stream does"
    payload = dict(payload)
    if event is None:
        event = payload.pop("x-github-event", "")
    return {
        "event": "github." + REPO.replace("/", ".") + "." + event,
        "timestamp": "2026-12-16T12:00:00+00:00",
        "data": {
            "github": {
                "event": event,
                "delivery_id": "0ea24f60-0000-0000-0000-00000000000",
                "payload": payload,
            }
        },
    }


def stream_line(payload, event=None):
    "serialize a webhook payload wrapped in the stream envelope"
    return json.dumps(envelope(payload, event))


def make_event(payload):
    "parse a webhook payload wrapped in the stream envelope"
    return github_stream.parse_event(stream_line(payload))


def write_config(tmp_path, text, name="github-stream.yml"):
    "write a configuration file and return its path"
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def build(tmp_path, text, client=None, runner=None, auth=None, hints=()):
    "build an engine from a configuration text"
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    client = client if client is not None else FakeClient()
    runner = runner if runner is not None else FakeRunner()
    auth = auth if auth is not None else FakeAuth()
    engine = github_stream.Engine(config, client, runner, auth, hints)
    return engine, client, runner, auth


SIMPLE_CONFIG = """
commands:
  launch: dci-auto-launch {{ event.data.github.payload.pull_request.html_url }}
  no-check: |
    send_pending_msg "waiting for a DCI job"
    send_success_msg "SUCCESS"
    send_comment "no check (not a code change)"
repos:
  "dci-labs/grout":
    voting: true
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        action: run
        command: launch
        stdin: "{{ event.data.github.payload.pull_request.body }}"
"""

# a valid configuration whose only repository pattern never matches the
# events fed to the log rotation test
OTHER_REPO_CONFIG = """
repos:
  "dci-labs/other":
    voting: false
    rules:
      - name: unused
        match: ['data.github.payload.comment.body =~ ^/unused']
        action: ignore
"""


#
# AC1: event model
#


def test_parse_comment_event():
    event = make_event(comment_payload(body="recheck", sender="alice"))
    assert event["event_name"] == "issue_comment"
    payload = event["data"]["github"]["payload"]
    assert payload["action"] == "created"
    assert payload["comment"]["body"] == "recheck"
    assert payload["repository"]["full_name"] == REPO
    assert payload["issue"]["number"] == 42
    assert payload["issue"]["pull_request"]["url"] == PR_URL
    assert payload["sender"]["login"] == "alice"


def test_parse_pull_request_event():
    event = make_event(pr_payload(body="TestLab: ocp", action="synchronize"))
    assert event["event_name"] == "pull_request"
    payload = event["data"]["github"]["payload"]
    assert payload["action"] == "synchronize"
    assert payload["pull_request"]["body"] == "TestLab: ocp"
    assert payload["pull_request"]["base"]["ref"] == "main"
    assert payload["pull_request"]["head"]["sha"] == "deadbeef"
    assert payload["repository"]["full_name"] == REPO
    # the envelope of the stream stays part of the event
    assert event["event"] == "github.dci-labs.grout.pull_request"
    assert event["timestamp"] == "2026-12-16T12:00:00+00:00"
    assert event["data"]["github"]["delivery_id"]


def test_parse_event_skips_malformed_lines():
    assert github_stream.parse_event("not json") is None
    assert github_stream.parse_event("[1, 2, 3]") is None
    assert github_stream.parse_event("") is None
    # an empty object still flows through, with an empty event name
    assert github_stream.parse_event("{}") == {"event_name": ""}


def test_parse_event_accepts_bytes():
    event = github_stream.parse_event(stream_line(comment_payload()).encode())
    payload = event["data"]["github"]["payload"]
    assert payload["comment"]["body"] == "/dci-rerun"


def test_parse_event_injects_the_event_name():
    # the GitHub event name of the envelope names the event
    event = make_event(comment_payload())
    assert event["event_name"] == "issue_comment"
    # the other events of the stream are named by their routing key
    event = github_stream.parse_event(
        json.dumps({"event": "dci.topic.component.created", "data": {}})
    )
    assert event["event_name"] == "dci.topic.component.created"
    event = github_stream.parse_event(json.dumps({"event": "heartbeat", "data": {}}))
    assert event["event_name"] == "heartbeat"
    # an event carrying no name at all still flows through
    assert github_stream.parse_event('{"data": {}}')["event_name"] == ""


def test_dci_events_stream_comment_event_dispatches(tmp_path):
    # a comment event of the stream dispatches through the synthetic
    # pull request
    client = FakeClient(pr_body="TestLab: ocp-vanilla")
    engine, client, runner, _ = build(tmp_path, SIMPLE_CONFIG, client=client)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert ("get_pr_body", PR_URL) in client.reads
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, "TestLab: ocp-vanilla")]


def test_dci_events_stream_event_keeps_the_comment_auth(tmp_path):
    # the comment events keep their specific authorization: an
    # unauthorized sender is refused
    engine, client, runner, auth = build(tmp_path, AUTH_CONFIG, auth=FakeAuth(False))
    results = engine.process(make_event(comment_payload(sender="mallory")))
    assert auth.requests != []
    assert runner.calls == []
    assert client.calls == [
        ("comment", COMMENTS_URL, "mallory unauthorized to call dci-rerun")
    ]
    assert [item["action"] for item in results] == []


def test_a_nameless_comment_payload_is_not_a_comment_event(tmp_path):
    # only the event name of the envelope makes an issue comment: a
    # payload with an issue and a comment object but no event name is
    # neither dispatched nor authorized as a comment
    client = FakeClient(pr_body="TestLab: ocp-vanilla")
    engine, client, runner, auth = build(
        tmp_path, SIMPLE_CONFIG, client=client, auth=FakeAuth(False)
    )
    payload = comment_payload()
    del payload["x-github-event"]
    engine.process(make_event(payload))
    assert auth.requests == []
    assert client.reads == []
    assert runner.calls == []


def test_dci_events_select_a_block_by_routing_key(tmp_path):
    # the events of the stream carrying no repository are matched
    # against their routing key, so the dci.* events are open to the
    # rules like the GitHub webhooks
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ recheck'
        action: run
        command: run
  "dci\\\\..*":
    voting: false
    rules:
      - name: component
        match: ['event == dci.topic.component.created']
        action: run
        command: run
"""
    engine, client, runner, _ = build(tmp_path, text)
    results = engine.process(
        github_stream.parse_event(
            json.dumps(
                {
                    "event": "dci.topic.component.created",
                    "timestamp": "t",
                    "data": {"component": {"id": "c1"}},
                }
            )
        )
    )
    assert [item["action"] for item in results] == ["run", "command"]
    assert runner.calls == [("echo run", None)]
    # a heartbeat selects no block
    runner.calls.clear()
    results = engine.process(
        github_stream.parse_event(
            json.dumps({"event": "heartbeat", "timestamp": "t", "data": {}})
        )
    )
    assert runner.calls == []
    assert results == []


def test_parse_event_does_not_gate_actions_or_event_kinds():
    # every event kind and every action flows through: selecting the
    # events is the job of the match conditions of the rules
    event = make_event(comment_payload(body="/dci-rerun", action="edited"))
    payload = event["data"]["github"]["payload"]
    assert payload["action"] == "edited"
    event = make_event(comment_payload(body="/dci-rerun", action="deleted"))
    payload = event["data"]["github"]["payload"]
    assert payload["action"] == "deleted"
    payload = {"x-github-event": "push", "repository": repo_payload()}
    event = github_stream.parse_event(stream_line(payload))
    assert event["event_name"] == "push"
    event = make_event(review_payload())
    assert event["event_name"] == "pull_request_review"


def review_comment_payload(body="LGTM"):
    "build a pull_request_review_comment payload, which carries no issue"
    return {
        "action": "created",
        "comment": {"body": body},
        "pull_request": pr_payload()["pull_request"],
        "repository": repo_payload(),
        "sender": {"login": "alice"},
    }


def review_payload(state="approved"):
    "build a pull_request_review payload"
    return {
        "action": "submitted",
        "x-github-event": "pull_request_review",
        "review": {"state": state, "body": "LGTM", "user": {"login": "alice"}},
        "pull_request": pr_payload()["pull_request"],
        "repository": repo_payload(),
        "sender": {"login": "alice"},
    }


def test_edited_comment_does_not_dispatch_a_job(tmp_path):
    text = "hint_command: ['true']\n" + SIMPLE_CONFIG
    path = write_config(tmp_path, text)
    client = FakeClient()
    runner = FakeRunner()
    events = [
        stream_line(comment_payload(body="/dci-rerun", action=action))
        for action in ("edited", "deleted")
    ]
    github_stream.process_stream(events, str(path), client, runner, FakeAuth())
    assert runner.calls == []
    assert client.calls == []


#
# AC2: strict configuration
#


def test_config_rejects_unknown_top_level_key(tmp_path):
    path = write_config(tmp_path, "unknown: 1\n")
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "unknown key 'unknown'" in str(excinfo.value)
    assert str(path) in str(excinfo.value)


def test_config_rejects_unknown_repo_key(tmp_path):
    text = "repos:\n  'dci-labs/grout':\n    unknown: 1\n"
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "dci-labs/grout" in str(excinfo.value)
    assert "unknown key 'unknown'" in str(excinfo.value)


def test_config_rejects_unknown_rule_key_and_names_the_rule(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    skip: true
    rules:
      - name: first
        action: ignore
      - name: culprit
        action: ignore
        unknown: 1
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    message = str(excinfo.value)
    assert "rule #1" in message
    assert "culprit" in message


def test_config_rejects_unknown_command(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: run
        command: missing
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "unknown command 'missing'" in str(excinfo.value)


def test_config_rejects_a_match_string_without_operator(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        match: ['data.github.payload.comment.body recheck']
        action: ignore
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    message = str(excinfo.value)
    assert "missing operator" in message
    assert "comment.body recheck" in message


def test_config_rejects_a_bad_regular_expression(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        match: ['data.github.payload.comment.body =~ ([a-z']
        action: ignore
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "invalid regular expression" in str(excinfo.value)


def test_config_rejects_a_jinja_syntax_error(tmp_path):
    text = """
commands:
  launch: 'echo {{ event.name'
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: run
        command: launch
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "invalid command" in str(excinfo.value)


def test_config_rejects_an_unknown_template_variable(tmp_path):
    text = """
commands:
  launch: 'echo {{ stuff }}'
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: run
        command: launch
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    message = str(excinfo.value)
    assert "unknown template variable" in message
    assert "stuff" in message


def test_config_rejects_an_unknown_template_variable_in_a_match(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        match: ['data.github.payload.comment.body =~ {{ pattern }}']
        action: ignore
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "unknown template variable" in str(excinfo.value)


def test_config_rejects_unknown_action(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: explode
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "unknown action 'explode'" in str(excinfo.value)


def test_config_rejects_malformed_auth(tmp_path):
    text = """
auth:
  group: dci-labs
repos: {}
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "unknown key 'group'" in str(excinfo.value)

    text = """
auth:
  orgs: dci-labs
repos: {}
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "expected a list" in str(excinfo.value)


def test_config_rejects_malformed_users(tmp_path):
    text = """
auth:
  users: dci-labs
repos: {}
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "users" in str(excinfo.value)
    assert "expected a list" in str(excinfo.value)

    text = """
auth:
  users: [42]
repos: {}
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "users" in str(excinfo.value)
    assert "expected a string" in str(excinfo.value)

    # an entry that normalizes to the empty string can never match
    text = """
auth:
  users: ['@[bot]']
repos: {}
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "users" in str(excinfo.value)
    assert "expected GitHub logins" in str(excinfo.value)


def test_config_accepts_at_tokens_that_are_not_templates(tmp_path):
    text = """
commands:
  digest: podman pull quay.io/x/y@sha256:abc123
  email: git -c user.email=ci@redhat.com commit -m done
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: run
        command: digest
      - name: mail
        action: run
        command: email
"""
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    commands = config.repos[0].commands
    assert commands["digest"].render() == "podman pull quay.io/x/y@sha256:abc123"
    assert (
        commands["email"].render() == "git -c user.email=ci@redhat.com commit -m done"
    )


def test_config_accepts_pass_through_variables(tmp_path):
    text = """
commands:
  launch: dci-queue schedule mypool -- env TOKEN=@RESOURCE dci-pipeline-check {{ event.data.github.payload.pull_request.html_url }} -p @QUEUE
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        match: ['data.github.payload.action == created']
        action: run
        command: launch
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload()))
    assert runner.calls == [
        (
            "dci-queue schedule mypool -- env TOKEN=@RESOURCE "
            f"dci-pipeline-check {PR_HTML_URL} -p @QUEUE",
            None,
        )
    ]


def test_config_rejects_voting_without_effect(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    rules:
      - name: recheck
        action: comment
        comment: hello
"""
    path = write_config(tmp_path, text)
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "voting is enabled but no rule runs a command" in str(excinfo.value)


def test_config_rejects_missing_file(tmp_path):
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(tmp_path / "missing.yml"))
    assert "configuration file not found" in str(excinfo.value)


def test_config_rejects_invalid_yaml(tmp_path):
    path = write_config(tmp_path, "repos: [\n")
    with pytest.raises(github_stream.ConfigError) as excinfo:
        github_stream.load_config(str(path))
    assert "invalid YAML" in str(excinfo.value)


def test_config_parses_hint_command(tmp_path):
    text = """
hint_command: "printf 'Lab\\nWorkload\\n'"
repos: {}
"""
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    assert config.hint_command == ("printf", "Lab\nWorkload\n")


def test_config_rejects_an_empty_hint_command(tmp_path):
    for value in ("[]", '""', '"   "'):
        path = write_config(tmp_path, f"hint_command: {value}\nrepos: {{}}\n")
        with pytest.raises(github_stream.ConfigError) as excinfo:
            github_stream.load_config(str(path))
        assert "hint_command must not be empty" in str(excinfo.value)


def test_config_default_hint_command(tmp_path):
    config = github_stream.load_config(str(write_config(tmp_path, "repos: {}\n")))
    assert config.hint_command == github_stream.HINT_LIST_COMMAND


def test_load_config_uses_environment(tmp_path, monkeypatch):
    path = write_config(tmp_path, "repos: {}\n")
    monkeypatch.setenv(github_stream.CONFIG_ENV, str(path))
    assert github_stream.load_config().path == str(path)


def test_default_config_path_is_per_user(monkeypatch):
    monkeypatch.delenv(github_stream.CONFIG_ENV, raising=False)
    assert (
        github_stream.DEFAULT_CONFIG_PATH == "~/.config/dci-pipeline/github-stream.yml"
    )
    assert github_stream.default_config_path() == github_stream.DEFAULT_CONFIG_PATH


def test_default_config_path_honours_the_env_var(monkeypatch):
    monkeypatch.setenv(github_stream.CONFIG_ENV, "/tmp/x")
    assert github_stream.default_config_path() == "/tmp/x"


def test_default_config_path_expands_the_home_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    conf_dir = home / ".config" / "dci-pipeline"
    conf_dir.mkdir(parents=True)
    (conf_dir / "github-stream.yml").write_text("repos: {}\n", encoding="utf-8")
    monkeypatch.delenv(github_stream.CONFIG_ENV, raising=False)
    monkeypatch.setenv("HOME", str(home))
    expected = str(conf_dir / "github-stream.yml")
    assert github_stream.load_config(github_stream.DEFAULT_CONFIG_PATH).path == expected
    assert github_stream.load_config().path == expected


def test_explicit_config_wins_over_the_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv(github_stream.CONFIG_ENV, "/nonexistent/from-env.yml")
    explicit = write_config(tmp_path, "repos: {}\n", name="explicit.yml")
    stream = tmp_path / "events.jsonl"
    stream.write_text(stream_line(comment_payload()), encoding="utf-8")
    loaded = []
    real_load_config = github_stream.load_config

    def spy_load_config(path=None):
        loaded.append(path)
        return real_load_config(path)

    monkeypatch.setattr(github_stream, "load_config", spy_load_config)
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(explicit), "--dry-run", str(stream)]
        )
        == 0
    )
    # one validation before the stream, one reload per event
    assert loaded == [str(explicit), str(explicit)]


def test_main_validates_the_configuration_before_reading_the_stream(
    tmp_path, capsys, caplog
):
    caplog.set_level(logging.DEBUG, logger=github_stream.LOG.name)
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: broken
        match: ['data.github.payload.comment.body =~ ^/dci-rerun']
        action: ignore
      - name: invalid
        match: ['data.github.payload.comment.body recheck']
        action: ignore
"""
    path = write_config(tmp_path, text)
    stream = tmp_path / "events.jsonl"
    stream.write_text(stream_line(comment_payload()) + "\n", encoding="utf-8")
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--dry-run", str(stream)]
        )
        == github_stream.EXIT_CONFIG
    )
    err = capsys.readouterr().err
    assert str(path) in err
    assert "missing operator" in err
    # the stream was never read: no line was received
    assert "received stream line" not in caplog.text


#
# AC4/AC5: rule and repository ordering
#


FIRST_MATCH_CONFIG = """
commands:
  first: echo first
  second: echo second
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: first
        match: ['data.github.payload.comment.body =~ recheck']
        action: run
        command: first
      - name: second
        match: ['data.github.payload.comment.body =~ recheck']
        action: run
        command: second
"""

CONTINUE_CONFIG = """
commands:
  first: echo first
  second: echo second
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: first
        match: ['data.github.payload.comment.body =~ recheck']
        action: run
        command: first
        continue: true
      - name: second
        match: ['data.github.payload.comment.body =~ recheck']
        action: run
        command: second
"""


def test_first_match_wins(tmp_path):
    engine, client, runner, _ = build(tmp_path, FIRST_MATCH_CONFIG)
    engine.process(make_event(comment_payload(body="recheck")))
    assert runner.calls == [("echo first", None)]


def test_continue_runs_the_next_rules(tmp_path):
    engine, client, runner, _ = build(tmp_path, CONTINUE_CONFIG)
    engine.process(make_event(comment_payload(body="recheck")))
    assert runner.calls == [("echo first", None), ("echo second", None)]


def test_first_matching_repository_wins(tmp_path):
    text = """
commands:
  first: echo first
  second: echo second
repos:
  "dci-labs/.*":
    voting: false
    rules:
      - name: first
        action: run
        command: first
  "dci-labs/grout":
    voting: false
    rules:
      - name: second
        action: run
        command: second
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload()))
    assert runner.calls == [("echo first", None)]


def test_repo_skip_is_evaluated_before_the_rules(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    skip: true
    rules:
      - name: recheck
        action: ignore
"""
    engine, client, runner, auth = build(tmp_path, text)
    assert engine.process(make_event(comment_payload())) == []
    assert client.calls == []
    assert runner.calls == []
    assert auth.requests == []


def test_repo_skip_labels(tmp_path):
    text = """
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    skip_labels: [dci-disable]
    rules:
      - name: recheck
        action: run
        command: launch
"""
    engine, client, runner, _ = build(tmp_path, text)
    payload = pr_payload(body="recheck", labels=("dci-disable",))
    assert engine.process(make_event(payload)) == []
    assert runner.calls == []
    engine.process(make_event(pr_payload(body="recheck", labels=("other",))))
    assert runner.calls == [("echo launch", None)]


def test_unconfigured_repository_is_ignored(tmp_path):
    engine, client, runner, _ = build(tmp_path, SIMPLE_CONFIG)
    assert engine.process(make_event(comment_payload(repo="someone/else"))) == []
    assert client.calls == []


def test_catch_all_organization_pattern(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: ignore
  "(dci-labs|distributedci)/.*":
    skip: true
"""
    engine, _, _, _ = build(tmp_path, text)
    assert engine.find_repo(
        make_event(comment_payload(repo="distributedci/other"))
    ).skip
    assert engine.find_repo(
        make_event(comment_payload(repo="dci-labs/grout"))
    ).pattern == ("dci-labs/grout")


def test_repository_keys_must_match_the_whole_name(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: recheck
        action: ignore
  "(dci-labs|distributedci)/.*":
    skip: true
"""
    engine, _, _, _ = build(tmp_path, text)
    # "dci-labs/grout" must not capture "dci-labs/grout-config"
    assert engine.find_repo(
        make_event(comment_payload(repo="dci-labs/grout-config"))
    ).skip
    # nor the same repository name in another organization
    assert (
        engine.find_repo(make_event(comment_payload(repo="someone-else/grout"))) is None
    )


def test_reference_example_reaches_the_second_repository():
    path = ROOT / "examples" / "github-stream.yml.example"
    config = github_stream.load_config(str(path))
    engine = github_stream.Engine(config, FakeClient(), FakeRunner(), FakeAuth())

    def find(full_name):
        return engine.find_repo(
            {"data": {"github": {"payload": {"repository": {"full_name": full_name}}}}}
        )

    # "dci-labs/example" must not capture "dci-labs/example-bis"
    assert find("dci-labs/example").pattern == "dci-labs/example"
    assert find("dci-labs/example-bis").pattern == "dci-labs/example-bis"


#
# AC6: match conditions
#


SELECTOR_CONFIG = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: match
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ ^\\s*recheck\\s*$'
        action: run
        command: run
"""


def test_condition_on_the_comment_body(tmp_path):
    engine, _, runner, _ = build(tmp_path, SELECTOR_CONFIG)
    engine.process(make_event(comment_payload(body="recheck")))
    assert runner.calls == [("echo run", None)]


def test_condition_regex_is_case_insensitive_and_multiline(tmp_path):
    engine, _, runner, _ = build(tmp_path, SELECTOR_CONFIG)
    engine.process(make_event(comment_payload(body="thanks\n  ReCheck\nplease")))
    assert runner.calls == [("echo run", None)]


def test_condition_on_the_action(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action =~ ^(opened|reopened)$']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(action="synchronize")))
    assert runner.calls == []
    engine.process(make_event(pr_payload(action="opened")))
    assert runner.calls == [("echo run", None)]


def test_condition_on_the_base_ref(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: main
        match: ['data.github.payload.pull_request.base.ref =~ ^(main|master)$']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(base_ref="stable")))
    assert runner.calls == []
    engine.process(make_event(pr_payload(base_ref="master")))
    assert runner.calls == [("echo run", None)]


def test_condition_on_the_sender(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: bot
        match: ['data.github.payload.sender.login !~ ^grout-bot$']
        action: run
        command: run
      - name: other
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(sender="Grout-Bot")))
    assert runner.calls == [("echo run", None)]


def test_condition_on_the_pr_body(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body =~ ^Test(Lab|Workload):']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(body="nothing")))
    assert runner.calls == []
    engine.process(make_event(pr_payload(body="TestLab: ocp-vanilla")))
    assert runner.calls == [("echo run", None)]


def test_condition_on_the_pr_body_fetches_the_description_of_a_comment(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body =~ ^TestLab:']
        action: run
        command: run
"""
    client = FakeClient(pr_body="TestLab: ocp-vanilla")
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert ("get_pr_body", PR_URL) in client.reads
    assert runner.calls == [("echo run", None)]


def test_negated_condition_on_the_pr_body(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: launch
        match: ['data.github.payload.pull_request.body !~ (?i)^Test-Hints?:\\s*no-check']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(body="Test-Hint: no-check")))
    assert runner.calls == []
    engine.process(make_event(pr_payload(body="a real change")))
    assert runner.calls == [("echo run", None)]


def test_conditions_on_the_changed_files(tmp_path):
    # one combined regular expression per legacy file_match +
    # ignore_files pair: the PR dispatches when at least one non
    # markdown file matches, so a code and documentation mix still
    # dispatches
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: roles
        match:
          - 'data.github.payload.pull_request.files =~ ^(?!.*\\.md$).*roles/preflight'
        action: run
        command: run
"""
    client = FakeClient(files=["roles/preflight/tasks/main.yml"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == [("echo run", None)]

    # a code and documentation mix still dispatches
    client = FakeClient(files=["roles/preflight/tasks/main.yml", "README.md"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == [("echo run", None)]

    client = FakeClient(files=["roles/preflight/README.md"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == []


def test_list_conditions_match_any_element(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: files
        match: ['data.github.payload.pull_request.files =~ roles/']
        action: run
        command: run
"""
    engine, client, runner, _ = build(tmp_path, text, client=FakeClient())
    # == and =~ are true when ANY element of the list satisfies them
    engine.process(make_event(pr_payload()))
    assert runner.calls == []
    client = FakeClient(files=["docs/README", "roles/preflight/main.yml"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == [("echo run", None)]


def test_negated_list_conditions_need_no_element(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: files
        match: ['data.github.payload.pull_request.files !~ \\.md$']
        action: run
        command: run
"""
    client = FakeClient(files=["roles/preflight/main.yml"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == [("echo run", None)]
    # != and !~ are false as soon as ONE element satisfies the operator
    client = FakeClient(files=["roles/preflight/main.yml", "README.md"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert runner.calls == []


def test_condition_on_a_boolean_uses_the_json_form(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: merged
        match:
          - 'data.github.payload.action == closed'
          - 'data.github.payload.pull_request.merged == true'
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(action="closed", merged=False)))
    assert runner.calls == []
    engine.process(make_event(pr_payload(action="closed", merged=True)))
    assert runner.calls == [("echo run", None)]


def test_condition_on_a_number_uses_the_json_form(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: number
        match: ['data.github.payload.pull_request.number == 42']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(number=43)))
    assert runner.calls == []
    engine.process(make_event(pr_payload(number=42)))
    assert runner.calls == [("echo run", None)]


def test_condition_on_null_uses_the_json_form(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: merged
        match: ['data.github.payload.pull_request.merged == null']
        action: run
        command: run
"""
    payload = pr_payload()
    payload["pull_request"]["merged"] = None
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(payload))
    assert runner.calls == [("echo run", None)]


def test_condition_on_a_label(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: unlabeled
        match:
          - 'data.github.payload.action == unlabeled'
          - 'data.github.payload.label.name =~ ^dci-disable$'
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(pr_payload(action="unlabeled", label="dci-disable")))
    assert len(runner.calls) == 1
    engine.process(make_event(pr_payload(action="unlabeled", label="other")))
    assert len(runner.calls) == 1


def test_match_values_can_be_quoted(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: quoted
        match:
          - "data.github.payload.action == 'created'"
          - 'data.github.payload.comment.body == "/dci-rerun"'
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert runner.calls == [("echo run", None)]
    engine.process(make_event(comment_payload(body="/dci-rerun ")))
    assert len(runner.calls) == 1


def test_a_single_match_string_is_accepted(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: created
        match: 'data.github.payload.action == created'
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload()))
    assert runner.calls == [("echo run", None)]


#
# AC4: a missing path never matches
#


def test_a_missing_path_never_matches(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: body
        match: ['data.github.payload.pull_request.body =~ ^Test']
        action: run
        command: run
"""
    engine, client, runner, _ = build(tmp_path, text)
    # an issues event carries no pull request at all
    assert engine.process(make_event(issues_payload())) == []
    assert runner.calls == []
    # a comment on an issue that is not a pull request neither
    payload = comment_payload()
    del payload["issue"]["pull_request"]
    assert engine.process(make_event(payload)) == []
    assert runner.calls == []


def test_a_missing_path_never_matches_even_when_negated(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: body
        match:
          - 'data.github.payload.pull_request.body !~ no-check'
          - 'data.github.payload.sender.login != mallory'
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    # no pull request: the negated condition does not match either
    assert engine.process(make_event(issues_payload())) == []
    # no sender login at all: same thing
    payload = comment_payload()
    payload["sender"] = {}
    assert engine.process(make_event(payload)) == []


#
# AC3: Jinja expansion
#


def test_commands_are_rendered_with_the_event(tmp_path):
    text = """
commands:
  run: echo {{ event.data.github.payload.repository.full_name }}#{{ event.data.github.payload.pull_request.number }} by {{ event.data.github.payload.sender.login }}
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: created
        match: ['data.github.payload.action == created']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload()))
    assert runner.calls == [("echo dci-labs/grout#42 by alice", None)]


def test_the_shquote_filter_quotes_shell_metacharacters(tmp_path):
    text = """
commands:
  run: dci-pipeline-check -b {{ event.data.github.payload.pull_request.head.ref | shquote }}
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    payload = pr_payload(action="opened")
    payload["pull_request"]["head"]["ref"] = "feature$dangerous"
    engine.process(make_event(payload))
    assert runner.calls == [("dci-pipeline-check -b 'feature$dangerous'", None)]


def test_a_null_field_renders_as_an_empty_string(tmp_path):
    text = """
commands:
  run: echo [{{ event.data.github.payload.pull_request.body }}]
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    payload = pr_payload(action="opened")
    payload["pull_request"]["body"] = None
    engine.process(make_event(payload))
    assert runner.calls == [("echo []", None)]


def test_a_rule_referencing_a_missing_field_is_skipped(tmp_path, caplog):
    caplog.set_level(logging.ERROR, logger=github_stream.LOG.name)
    text = """
commands:
  run: echo {{ event.data.github.payload.pull_request.title }}
  other: echo other
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: broken
        match: ['data.github.payload.action == created']
        action: run
        command: run
      - name: fallback
        match: ['data.github.payload.action == created']
        action: run
        command: other
"""
    engine, client, runner, _ = build(tmp_path, text)
    results = engine.process(make_event(comment_payload()))
    # the rule referencing a field the event does not carry is skipped,
    # with an error, and the next rule is evaluated
    assert runner.calls == [("echo other", None)]
    assert "rule broken skipped: cannot render a template" in caplog.text
    # the message names the missing variable instead of the object
    assert "missing variable" in caplog.text
    assert "broken" not in [item["rule"] for item in results]
    assert any(item.get("rc") == 0 for item in results)


def test_a_comment_rule_referencing_a_missing_field_is_skipped(tmp_path, caplog):
    caplog.set_level(logging.ERROR, logger=github_stream.LOG.name)
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: broken
        match: ['data.github.payload.action == created']
        action: comment
        comment: "see {{ event.data.github.payload.review.state }}"
"""
    engine, client, _, _ = build(tmp_path, text)
    assert engine.process(make_event(comment_payload())) == []
    assert client.calls == []
    assert "rule broken skipped" in caplog.text


def test_an_invalid_rendered_regular_expression_never_matches(tmp_path, caplog):
    caplog.set_level(logging.ERROR, logger=github_stream.LOG.name)
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: broken
        match: ['data.github.payload.comment.body =~ {{ event.data.github.payload.action }}([']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload()))
    assert runner.calls == []
    assert "invalid regular expression" in caplog.text


#
# AC7: authorization
#


AUTH_CONFIG = """
auth:
  orgs: [dci-labs]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        action: run
        command: launch
"""


def test_authorized_sender_dispatches(tmp_path):
    engine, client, runner, auth = build(tmp_path, AUTH_CONFIG)
    engine.process(make_event(comment_payload(sender="alice")))
    assert len(auth.requests) == 1
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []


def test_unauthorized_sender_is_refused_with_one_comment(tmp_path):
    engine, client, runner, _ = build(tmp_path, AUTH_CONFIG, auth=FakeAuth(False))
    results = engine.process(make_event(comment_payload(sender="mallory")))
    assert client.calls == [
        ("comment", COMMENTS_URL, "mallory unauthorized to call dci-rerun")
    ]
    assert runner.calls == []
    assert [item["action"] for item in results] == []
    assert client.kinds() == ["comment"]


def test_unauthorized_sender_without_login(tmp_path):
    engine, client, _, _ = build(tmp_path, AUTH_CONFIG, auth=FakeAuth(False))
    engine.process(make_event(comment_payload(sender=None)))
    assert client.calls == [
        ("comment", COMMENTS_URL, "unauthorized to call dci-rerun: no login found")
    ]


def test_top_level_auth_is_checked_for_pull_request_events(tmp_path):
    text = """
auth:
  orgs: [dci-labs]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    engine, client, runner, auth = build(tmp_path, text, auth=FakeAuth(False))
    results = engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    assert len(auth.requests) == 1
    assert auth.requests[0][3] == "mallory"
    assert runner.calls == []
    assert client.calls == []
    assert results == []


def test_pull_request_events_inherit_the_repository_auth(tmp_path):
    text = """
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    auth:
      orgs: [dci-labs]
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    engine, client, runner, auth = build(tmp_path, text, auth=FakeAuth(False))
    engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    assert len(auth.requests) == 1
    spec = auth.requests[0][0]
    assert spec.orgs == ("dci-labs",)
    assert runner.calls == []
    assert client.calls == []


def test_pull_request_event_without_sender_is_denied(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    text = """
auth:
  orgs: [dci-labs]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    engine, client, runner, _ = build(tmp_path, text, auth=FakeAuth(False))
    engine.process(make_event(pr_payload(action="opened", sender=None)))
    assert runner.calls == []
    assert client.calls == []


def test_empty_rule_auth_opts_out_of_the_inherited_auth(tmp_path):
    text = """
auth:
  orgs: [dci-labs]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        auth: {}
        action: run
        command: launch
"""
    engine, client, runner, auth = build(tmp_path, text, auth=FakeAuth(False))
    engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    # an empty auth is an inactive specification: the resolver is never
    # consulted and every sender is allowed
    assert auth.requests == []
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []


PR_RULE_AUTH_CONFIG = """
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        auth:
          orgs: [dci-labs]
        action: run
        command: launch
"""


def test_rule_level_auth_allows_a_pull_request_event(tmp_path):
    engine, client, runner, auth = build(
        tmp_path, PR_RULE_AUTH_CONFIG, auth=FakeAuth(True)
    )
    engine.process(make_event(pr_payload(action="opened", sender="alice")))
    assert len(auth.requests) == 1
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []


def test_rule_level_auth_denies_a_pull_request_event(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    engine, client, runner, _ = build(
        tmp_path, PR_RULE_AUTH_CONFIG, auth=FakeAuth(False)
    )
    results = engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    assert runner.calls == []
    assert client.calls == []
    assert results == []
    assert "mallory unauthorized for rule opened" in caplog.text


def test_a_denied_pull_request_rule_lets_a_later_rule_handle_the_event(tmp_path):
    text = """
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        auth:
          orgs: [dci-labs]
        action: run
        command: launch
      - name: catch-all
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    engine, client, runner, _ = build(tmp_path, text, auth=FakeAuth(False))
    engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []


def test_rule_level_auth_overrides_the_repository_auth(tmp_path):
    text = """
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    auth:
      collaborator: true
    rules:
      - name: dci-rerun
        match: ['data.github.payload.comment.body =~ /dci-rerun']
        auth:
          orgs: [dci-labs, redhatci]
          collaborator: false
        action: run
        command: launch
"""
    engine, client, runner, auth = build(tmp_path, text, auth=FakeAuth(True))
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    spec = auth.requests[0][0]
    assert spec.orgs == ("dci-labs", "redhatci")
    assert spec.collaborator is False


def test_collaborator_check_is_on_by_default(tmp_path):
    text = """
auth:
  orgs: [dci-labs]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    assert config.auth.orgs == ("dci-labs",)
    # a non-empty specification checks the collaborators of the
    # repository of the event without asking for it
    assert config.auth.collaborator is True


def test_collaborator_false_restricts_the_specification_to_the_orgs(tmp_path):
    text = """
auth:
  orgs: [dci-labs]
  collaborator: false
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    assert config.auth.orgs == ("dci-labs",)
    assert config.auth.collaborator is False


def test_auth_resolver_uses_orgs_and_caches(tmp_path):
    client = FakeClient(member_orgs=(("dci-labs", "alice"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(orgs=("distributedci", "dci-labs"))
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert client.read_kinds().count("is_org_member") == 2
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False
    assert resolver.allowed(spec, "dci-labs", "grout", "") is False


def test_auth_resolver_cache_expires(monkeypatch):
    client = FakeClient(member_orgs=(("dci-labs", "alice"),))
    resolver = github_stream.AuthResolver(client, ttl=100)
    spec = github_stream.AuthSpec(orgs=("dci-labs",))
    clock = {"now": 1000.0}
    monkeypatch.setattr(github_stream.time, "monotonic", lambda: clock["now"])
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert client.read_kinds().count("is_org_member") == 1
    # within the ttl the cached result is reused
    clock["now"] = 1050.0
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert client.read_kinds().count("is_org_member") == 1
    # past the ttl the membership is checked again
    clock["now"] = 1101.0
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert client.read_kinds().count("is_org_member") == 2


def test_auth_resolver_collaborator():
    client = FakeClient(collaborators=(("dci-labs", "grout", "alice"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(collaborator=True)
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False


def test_auth_resolver_combined_collaborator_and_orgs():
    client = FakeClient(
        member_orgs=(("dci-labs", "bob"),),
        collaborators=(("dci-labs", "grout", "carol"),),
    )
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(collaborator=True, orgs=("dci-labs",))
    # collaborator of the repository of the event
    assert resolver.allowed(spec, "dci-labs", "grout", "carol") is True
    # member of one of the organizations
    assert resolver.allowed(spec, "dci-labs", "grout", "bob") is True
    # neither
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False


def test_auth_resolver_extra_repos():
    client = FakeClient(collaborators=(("dci-labs", "grout", "alice"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(repos=("dci-labs/grout",))
    # the event is on another repository: the collaborator of the extra
    # repository is authorized anyway
    assert resolver.allowed(spec, "dci-labs", "vcp-config", "alice") is True
    assert resolver.allowed(spec, "dci-labs", "vcp-config", "mallory") is False


def test_auth_rejects_a_repo_without_organization(tmp_path):
    text = """
auth:
  repos: [grout]
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""
    with pytest.raises(github_stream.ConfigError):
        github_stream.load_config(str(write_config(tmp_path, text)))


def test_auth_resolver_does_not_share_the_cache_between_repositories():
    client = FakeClient(collaborators=(("dci-labs", "grout", "alice"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(collaborator=True)
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    # same specification, other repository: the collaborator check is
    # repository specific and must not be served from the cache.
    assert resolver.allowed(spec, "dci-labs", "grout-config", "alice") is False
    assert client.read_kinds().count("is_collaborator") == 2


def test_auth_resolver_inactive_spec():
    client = FakeClient()
    resolver = github_stream.AuthResolver(client)
    assert resolver.allowed(github_stream.AuthSpec(), "o", "r", "anybody") is True
    assert client.calls == []


def test_auth_resolver_dry_run_allows_everything():
    client = FakeClient()
    client.dry_run = True
    resolver = github_stream.AuthResolver(client)
    assert resolver.allowed(github_stream.AuthSpec(orgs=("dci-labs",)), "o", "r", "x")


USERS_AUTH_CONFIG = """
auth:
  users: ['coderabbitai[bot]']
  collaborator: false
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: opened
        match: ['data.github.payload.action == opened']
        action: run
        command: launch
"""

USERS_COMMENT_AUTH_CONFIG = """
auth:
  users: ['coderabbitai[bot]']
  collaborator: false
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        action: run
        command: launch
"""


def test_config_loads_the_users_allowlist(tmp_path):
    config = github_stream.load_config(str(write_config(tmp_path, USERS_AUTH_CONFIG)))
    # the entries are stored normalized: the leading @ of a mention, the
    # [bot] suffix of a bot account and the case are stripped
    assert config.auth.users == ("coderabbitai",)
    # the collaborator default is unchanged by the users key
    assert config.auth.collaborator is False
    # the normalization applies to the human spellings too
    text = USERS_AUTH_CONFIG.replace(
        "['coderabbitai[bot]']", "['@CodeRabbitAI', 'Alice']"
    )
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    assert config.auth.users == ("coderabbitai", "alice")


def test_config_empty_users_is_a_noop(tmp_path):
    config = github_stream.load_config(
        str(
            write_config(
                tmp_path, USERS_AUTH_CONFIG.replace("['coderabbitai[bot]']", "[]")
            )
        )
    )
    # an empty users list does not activate the specification by itself
    assert config.auth.users == ()
    assert github_stream.AuthSpec(users=()).active is False
    assert github_stream.AuthSpec(users=("coderabbitai",)).active is True


def test_auth_resolver_users_allowlist():
    client = FakeClient()
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(users=("coderabbitai",), collaborator=False)
    assert resolver.allowed(spec, "dci-labs", "grout", "coderabbitai[bot]") is True
    # the users check is static: no GitHub API call and no cache entry
    assert client.reads == []
    assert resolver.cache == {}
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False
    assert resolver.allowed(spec, "dci-labs", "grout", "") is False
    assert client.reads == []


def test_auth_resolver_users_normalization():
    client = FakeClient()
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(users=("coderabbitai",), collaborator=False)
    for sender in (
        "coderabbitai",
        "coderabbitai[bot]",
        "CodeRabbitAI",
        "@coderabbitai",
    ):
        assert resolver.allowed(spec, "dci-labs", "grout", sender) is True
    assert client.reads == []


def test_auth_resolver_combined_orgs_and_users():
    client = FakeClient(member_orgs=(("dci-labs", "bob"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(
        collaborator=False, orgs=("dci-labs",), users=("coderabbitai",)
    )
    # the explicitly allowed user is authorized without any API call
    assert resolver.allowed(spec, "dci-labs", "grout", "coderabbitai[bot]") is True
    assert client.reads == []
    # a member of one of the organizations is authorized as before
    assert resolver.allowed(spec, "dci-labs", "grout", "bob") is True
    assert ("is_org_member", "dci-labs", "bob") in client.reads
    # neither
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False


def test_auth_resolver_empty_users_keeps_the_orgs_semantics():
    client = FakeClient(member_orgs=(("dci-labs", "alice"),))
    resolver = github_stream.AuthResolver(client)
    spec = github_stream.AuthSpec(collaborator=False, orgs=("dci-labs",), users=())
    assert resolver.allowed(spec, "dci-labs", "grout", "alice") is True
    assert resolver.allowed(spec, "dci-labs", "grout", "mallory") is False


def test_users_allowlist_on_a_pull_request_event(tmp_path):
    client = FakeClient()
    resolver = github_stream.AuthResolver(client)
    engine, client, runner, _ = build(
        tmp_path, USERS_AUTH_CONFIG, client=client, auth=resolver
    )
    results = engine.process(
        make_event(pr_payload(action="opened", sender="coderabbitai[bot]"))
    )
    assert [item["action"] for item in results] == ["run", "command"]
    assert runner.calls == [("echo launch", None)]
    # the bot never triggers a GitHub API read
    assert client.reads == []
    # an unlisted sender is silently skipped
    runner.calls.clear()
    results = engine.process(make_event(pr_payload(action="opened", sender="mallory")))
    assert results == []
    assert runner.calls == []
    assert client.calls == []


def test_users_allowlist_on_a_comment_event(tmp_path):
    client = FakeClient()
    resolver = github_stream.AuthResolver(client)
    engine, client, runner, _ = build(
        tmp_path, USERS_COMMENT_AUTH_CONFIG, client=client, auth=resolver
    )
    engine.process(make_event(comment_payload(sender="coderabbitai[bot]")))
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []
    assert client.reads == []
    # an unlisted sender is refused with exactly one comment
    runner.calls.clear()
    results = engine.process(make_event(comment_payload(sender="mallory")))
    assert [item["action"] for item in results] == []
    assert runner.calls == []
    assert client.calls == [
        ("comment", COMMENTS_URL, "mallory unauthorized to call dci-rerun")
    ]


def test_top_level_users_auth_is_inherited(tmp_path):
    # the rules carry no auth of their own: the top level users
    # allowlist applies to every event kind
    for text, payload in (
        (USERS_AUTH_CONFIG, pr_payload(action="opened", sender="coderabbitai[bot]")),
        (
            USERS_COMMENT_AUTH_CONFIG,
            comment_payload(sender="coderabbitai[bot]"),
        ),
    ):
        client = FakeClient()
        resolver = github_stream.AuthResolver(client)
        engine, client, runner, _ = build(tmp_path, text, client=client, auth=resolver)
        engine.process(make_event(payload))
        assert runner.calls == [("echo launch", None)]
        assert client.calls == []


def test_rule_level_users_overrides_the_inherited_auth(tmp_path):
    # the top level auth lets the members of the organization through,
    # but the rule level specification replaces it wholesale: only the
    # allowlisted bot is authorized
    text = """
auth:
  orgs: [dci-labs]
  collaborator: false
commands:
  launch: echo launch
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        auth:
          users: ['coderabbitai[bot]']
          collaborator: false
        action: run
        command: launch
"""
    client = FakeClient(member_orgs=(("dci-labs", "alice"),))
    resolver = github_stream.AuthResolver(client)
    engine, client, runner, _ = build(tmp_path, text, client=client, auth=resolver)
    engine.process(make_event(comment_payload(sender="coderabbitai[bot]")))
    assert runner.calls == [("echo launch", None)]
    assert client.calls == []
    assert client.reads == []
    runner.calls.clear()
    engine.process(make_event(comment_payload(sender="alice")))
    assert runner.calls == []
    assert client.calls == [
        ("comment", COMMENTS_URL, "alice unauthorized to call dci-rerun")
    ]


#
# AC8: voting invariant and status ordering
#


def test_pending_is_posted_after_a_successful_launch(tmp_path):
    engine, client, runner, _ = build(tmp_path, SIMPLE_CONFIG)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("status", "pending", "waiting for a DCI job")]


def test_no_pending_when_not_voting(tmp_path):
    text = SIMPLE_CONFIG.replace("voting: true", "voting: false")
    engine, client, runner, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == []


def test_no_pending_when_the_command_fails(tmp_path):
    runner = FakeRunner([github_stream.CommandResult(rc=1, stderr="boom")])
    engine, client, _, _ = build(tmp_path, SIMPLE_CONFIG, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == []


def test_no_pending_when_the_command_reported_a_success(tmp_path):
    text = SIMPLE_CONFIG.replace("command: launch", "command: no-check")
    runner = FakeRunner(
        [
            github_stream.CommandResult(
                rc=0,
                actions=(
                    {"action": "pending", "description": "waiting for a DCI job"},
                    {"action": "success", "description": "SUCCESS"},
                    {"action": "comment", "description": "no check"},
                ),
            )
        ]
    )
    engine, client, _, _ = build(tmp_path, text, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [
        ("status", "pending", "waiting for a DCI job"),
        ("status", "success", "SUCCESS"),
        ("comment", COMMENTS_URL, "no check"),
    ]


def test_pending_description_can_be_configured(tmp_path):
    text = SIMPLE_CONFIG.replace(
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"',
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"\n'
        "        pending_description: queued for the lab",
    )
    engine, client, _, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("status", "pending", "queued for the lab")]


def test_pending_description_is_expanded(tmp_path):
    text = SIMPLE_CONFIG.replace(
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"',
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"\n'
        "        pending_description: waiting for {{ event.data.github.payload.repository.owner.login }}",
    )
    engine, client, _, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("status", "pending", "waiting for dci-labs")]


def test_no_status_when_a_failing_command_reported_statuses(tmp_path):
    # a command that calls send_pending_msg and then fails must not leave a
    # permanent pending status, but its comments are still posted.
    runner = FakeRunner(
        [
            github_stream.CommandResult(
                rc=1,
                stderr="boom",
                actions=(
                    {"action": "pending", "description": "waiting for a DCI job"},
                    {"action": "success", "description": "SUCCESS"},
                    {"action": "comment", "description": "the lab is down"},
                ),
            )
        ]
    )
    engine, client, _, _ = build(tmp_path, SIMPLE_CONFIG, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("comment", COMMENTS_URL, "the lab is down")]


def test_no_status_for_a_command_of_a_non_voting_repository(tmp_path):
    text = SIMPLE_CONFIG.replace("voting: true", "voting: false")
    runner = FakeRunner(
        [
            github_stream.CommandResult(
                rc=0,
                actions=(
                    {"action": "pending", "description": "waiting for a DCI job"},
                    {"action": "success", "description": "SUCCESS"},
                    {"action": "comment", "description": "done"},
                ),
            )
        ]
    )
    engine, client, _, _ = build(tmp_path, text, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("comment", COMMENTS_URL, "done")]


def test_unknown_action_from_a_command_is_ignored(tmp_path):
    runner = FakeRunner(
        [github_stream.CommandResult(rc=0, actions=({"action": "nonsense"},))]
    )
    engine, client, _, _ = build(tmp_path, SIMPLE_CONFIG, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == [("status", "pending", "waiting for a DCI job")]


def test_comment_of_a_run_rule_is_posted_before_the_status(tmp_path):
    text = SIMPLE_CONFIG.replace(
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"',
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"\n'
        '        comment: "launching the check"',
    )
    engine, client, _, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.kinds() == ["comment", "status"]


def test_comment_action(tmp_path):
    text = """
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: help
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^/dci-help'
        action: comment
        comment: "see {{ event.data.github.payload.pull_request.html_url }} for the details"
"""
    engine, client, _, _ = build(tmp_path, text)
    engine.process(make_event(comment_payload(body="/dci-help")))
    assert client.calls == [
        ("comment", COMMENTS_URL, f"see {PR_HTML_URL} for the details")
    ]


def test_stdin_is_a_template(tmp_path):
    runner = FakeRunner()
    engine, _, _, _ = build(tmp_path, SIMPLE_CONFIG, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    # an empty body means no stdin at all
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]


def test_stdin_template_uses_the_description_of_a_comment_event(tmp_path):
    runner = FakeRunner()
    client = FakeClient(pr_body="TestLab: ocp-vanilla")
    engine, _, _, _ = build(tmp_path, SIMPLE_CONFIG, client=client, runner=runner)
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, "TestLab: ocp-vanilla")]


PR_BODY_CONFIG = """
commands:
  launch: dci-auto-launch {{ event.data.github.payload.pull_request.html_url }}
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match:
          - 'data.github.payload.action =~ ^(opened|synchronize|reopened)$'
          - 'data.github.payload.pull_request.body =~ ^Test({{ hints_pattern }}):'
        action: run
        command: launch
        stdin: "{{ event.data.github.payload.pull_request.body }}"
"""


def test_stdin_template_feeds_the_exact_description_to_the_command(tmp_path):
    # dci-auto-launch parses the description of the pull request from its
    # stdin: the command must receive the body verbatim.
    body = "TestLab: ocp-vanilla\n\nDetails: some context"
    runner = FakeRunner()
    engine, _, _, _ = build(tmp_path, PR_BODY_CONFIG, runner=runner, hints=("Lab",))
    engine.process(make_event(pr_payload(action="opened", body=body)))
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, body)]


def test_launch_rule_without_stdin_does_not_receive_the_description(tmp_path):
    text = PR_BODY_CONFIG.replace(
        '        stdin: "{{ event.data.github.payload.pull_request.body }}"\n', ""
    )
    runner = FakeRunner()
    engine, _, _, _ = build(tmp_path, text, runner=runner, hints=("Lab",))
    engine.process(make_event(pr_payload(action="opened", body="TestLab: ocp-vanilla")))
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]


#
# lazy enrichment of the pull request data
#


def test_the_body_is_fetched_once_for_a_comment_event(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body =~ ^TestLab:']
        action: run
        command: run
        stdin: "{{ event.data.github.payload.pull_request.body }}"
"""
    client = FakeClient(pr_body="TestLab: ocp")
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(comment_payload(body="recheck")))
    # the matcher and the stdin template both read event.pull_request.body
    assert client.read_kinds().count("get_pr_body") == 1
    assert runner.calls == [("echo run", "TestLab: ocp")]


def test_the_files_are_injected_for_a_pull_request_event(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: files
        match: ['data.github.payload.pull_request.files =~ roles/']
        action: run
        command: run
"""
    client = FakeClient(files=["roles/preflight/main.yml"])
    engine, client, runner, _ = build(tmp_path, text, client=client)
    engine.process(make_event(pr_payload()))
    assert ("get_pr_files", REPO, 42) in client.reads
    assert client.read_kinds().count("get_pr_files") == 1
    assert runner.calls == [("echo run", None)]


def test_the_raw_payload_is_not_mutated(tmp_path):
    engine, client, runner, _ = build(tmp_path, PR_BODY_CONFIG, hints=("Lab",))
    event = make_event(comment_payload(body="recheck"))
    before = copy.deepcopy(event)
    engine.process(event)
    assert event == before


def test_dry_run_enrichment_makes_no_network_access(tmp_path, capsys):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body !~ ^Never']
        action: run
        command: run
        stdin: "{{ event.data.github.payload.pull_request.body }}"
"""
    client = github_stream.GitHubClient(token="", dry_run=True)
    config = github_stream.load_config(str(write_config(tmp_path, text)))
    engine = github_stream.Engine(
        config, client, github_stream.CommandRunner(dry_run=True), FakeAuth()
    )
    results = engine.process(make_event(comment_payload(body="recheck")))
    # the intended API call and command are printed, nothing is executed
    err = capsys.readouterr().err
    assert f"+ GET {PR_URL}" in err
    assert "+ COMMAND echo run" in err
    assert results


#
# AC9: the shell helpers of the command runner
#


def test_command_runner_records_the_actions_in_order():
    runner = github_stream.CommandRunner(timeout=60)
    result = runner.command(
        'send_pending_msg "waiting for a DCI job"\n'
        "send_success_msg SUCCESS\n"
        'send_comment "no check (not a code change)"\n'
    )
    assert result.rc == 0
    assert result.timed_out is False
    assert [action["action"] for action in result.actions] == [
        "pending",
        "success",
        "comment",
    ]
    assert result.actions[0]["description"] == "waiting for a DCI job"
    assert result.actions[2]["description"] == "no check (not a code change)"


def test_command_runner_escapes_the_messages():
    runner = github_stream.CommandRunner(timeout=60)
    result = runner.command("""send_comment 'a "quoted" \\ backslash'""")
    assert result.actions[0]["description"] == 'a "quoted" \\ backslash'


def test_command_runner_pr_body_on_stdin():
    runner = github_stream.CommandRunner(timeout=60)
    result = runner.command_pr_body("cat", "TestLab: ocp-vanilla\n")
    assert result.rc == 0
    assert result.stdout == "TestLab: ocp-vanilla\n"


def test_command_runner_returns_the_exit_code():
    runner = github_stream.CommandRunner(timeout=60)
    assert runner.command("exit 3").rc == 3
    result = runner.command("send_success_msg OK\nexit 1")
    assert result.rc == 1
    assert [action["action"] for action in result.actions] == ["success"]


def test_command_runner_timeout():
    runner = github_stream.CommandRunner(timeout=1)
    result = runner.command("sleep 5")
    assert result.timed_out is True
    assert result.rc == -1


def test_read_actions_skips_malformed_lines():
    text = '{"action": "pending", "description": "x"}\nnot json\n{"no": "action"}\n'
    actions = github_stream.read_actions(text)
    assert actions == ({"action": "pending", "description": "x"},)


#
# AC10: GitHub client
#


def test_client_without_token_logs_and_does_not_raise(caplog):
    client = github_stream.GitHubClient(token="")
    assert client.post_comment(COMMENTS_URL, "hello") == (0, {})
    assert "no GitHub token found" in caplog.text


def test_client_dry_run(capsys):
    client = github_stream.GitHubClient(token="token", dry_run=True)
    client.post_comment(COMMENTS_URL, "hello")
    client.set_status(PR_URL, "pending", "waiting for a DCI job")
    err = capsys.readouterr().err
    assert f"+ POST {COMMENTS_URL}" in err
    assert '"body": "hello"' in err
    assert '"state": "pending"' in err


def test_client_dry_run_does_not_need_a_token(capsys):
    client = github_stream.GitHubClient(token="", dry_run=True)
    client.set_status(PR_URL, "success", "SUCCESS")
    assert "+ POST" in capsys.readouterr().err


def test_client_rewrites_the_api_urls_to_the_configured_base(capsys):
    # GITHUB_API_URL points the client at a proxy such as
    # dci-github-proxy: the api.github.com URLs carried by the events
    # are rewritten to that base
    base = "http://192.168.12.77:8080/github"
    client = github_stream.GitHubClient(token="token", dry_run=True, api_url=base)
    client.post_comment(COMMENTS_URL, "hello")
    err = capsys.readouterr().err
    assert f"+ POST {base}/repos/dci-labs/grout/pulls/42/comments" in err
    assert "api.github.com" not in err


def test_client_strips_the_credentials_embedded_by_the_proxy(capsys):
    # the URLs of the responses of the proxy carry the DCI credentials:
    # following them must not leak the credentials into the logs
    client = github_stream.GitHubClient(token="token", dry_run=True)
    url = "http://e866cfac-58d6-4298-af2a-bce9b711e13b:DCI.secret@192.168.12.77:8080/github/repos/dci-labs/grout/statuses/deadbeef"
    client.set_status(url, "pending", "waiting for a DCI job")
    err = capsys.readouterr().err
    assert "e866cfac" not in err
    assert "DCI.secret" not in err
    assert (
        "+ POST http://192.168.12.77:8080/github/repos/dci-labs/grout/statuses/deadbeef"
        in err
    )


def test_client_leaves_the_default_api_urls_alone(capsys):
    client = github_stream.GitHubClient(token="token", dry_run=True)
    client.post_comment(COMMENTS_URL, "hello")
    assert f"+ POST {COMMENTS_URL}" in capsys.readouterr().err


def test_client_serializes_json_bodies(monkeypatch):
    payloads = []

    class Response:
        status = 201

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        payloads.append((request.get_method(), request.full_url, request.data))
        return Response()

    monkeypatch.setattr(github_stream.urllib.request, "urlopen", fake_urlopen)
    client = github_stream.GitHubClient(token="token")
    assert client.post_comment(COMMENTS_URL, 'a "quoted" body') == (201, {"ok": True})
    method, url, data = payloads[0]
    assert (method, url) == ("POST", COMMENTS_URL)
    assert json.loads(data) == {"body": 'a "quoted" body'}


def test_client_handles_api_errors(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise github_stream.urllib.error.HTTPError(
            request.full_url, 404, "Not Found", {}, None
        )

    monkeypatch.setattr(github_stream.urllib.request, "urlopen", fake_urlopen)
    client = github_stream.GitHubClient(token="token")
    assert client.post_comment(COMMENTS_URL, "hello")[0] == 404
    assert client.is_org_member("dci-labs", "alice") is False
    assert client.get_pr_files("dci-labs/grout", 42) == ()


def test_load_token_from_environment(monkeypatch):
    monkeypatch.setenv(github_stream.TOKEN_ENV, "from-env")
    assert github_stream.load_token() == "from-env"


def test_load_token_from_config(tmp_path, monkeypatch):
    monkeypatch.delenv(github_stream.TOKEN_ENV, raising=False)
    config = tmp_path / "config"
    config.write_text('OTHER=1\nGITHUB_TOKEN="from-file"\n', encoding="utf-8")
    monkeypatch.setattr(github_stream, "TOKEN_CONFIG_PATH", str(config))
    assert github_stream.load_token() == "from-file"


def test_load_token_without_config(tmp_path, monkeypatch):
    monkeypatch.delenv(github_stream.TOKEN_ENV, raising=False)
    monkeypatch.setattr(github_stream, "TOKEN_CONFIG_PATH", str(tmp_path / "missing"))
    assert github_stream.load_token() == ""


#
# hint names
#


def test_list_hints_is_cached(monkeypatch):
    github_stream._HINTS_CACHE.clear()
    calls = []

    class Proc:
        returncode = 0
        stdout = "Lab\nWorkload\n"
        stderr = ""

    monkeypatch.setattr(
        github_stream.subprocess,
        "run",
        lambda *args, **kwargs: calls.append(args) or Proc(),
    )
    command = ("dci-auto-launch", "--list-sections")
    assert github_stream.list_hints(command) == ["Lab", "Workload"]
    assert github_stream.list_hints(command) == ["Lab", "Workload"]
    assert len(calls) == 1


def test_list_hints_failure(monkeypatch, caplog):
    github_stream._HINTS_CACHE.clear()

    class Proc:
        returncode = 1
        stdout = ""
        stderr = "not installed"

    monkeypatch.setattr(github_stream.subprocess, "run", lambda *args, **kwargs: Proc())
    assert github_stream.list_hints(("missing-command",)) == []
    assert "cannot list the test hints" in caplog.text


def test_hint_names_are_expanded_in_the_rules(tmp_path):
    text = """
commands:
  run: echo run
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body =~ ^Test({{ hints_pattern }}):']
        action: run
        command: run
"""
    engine, _, runner, _ = build(tmp_path, text, hints=["Lab", "Workload"])
    engine.process(make_event(pr_payload(body="TestWorkload: workload")))
    assert runner.calls == [("echo run", None)]
    runner.calls.clear()
    engine.process(make_event(pr_payload(body="TestNothing: nope")))
    assert runner.calls == []


def test_hints_pattern_accepts_a_pool_specification(tmp_path):
    engine, _, _, _ = build(tmp_path, SIMPLE_CONFIG, hints=("Bos2",))
    pattern = "^Test(" + engine.hints_pattern + "):"
    assert re.search(pattern, "TestBos2: control-plane", re.MULTILINE)
    assert re.search(pattern, "TestBos2+installed=true: control-plane", re.MULTILINE)
    assert not re.search(pattern, "TestBos2b: control-plane", re.MULTILINE)
    assert not re.search(pattern, "TestOther: control-plane", re.MULTILINE)


def test_specification_hint_selects_the_hints_rule_and_launches(tmp_path):
    body = "TestBos2+installed=true: control-plane"
    runner = FakeRunner()
    engine, _, _, _ = build(tmp_path, PR_BODY_CONFIG, runner=runner, hints=("Bos2",))
    engine.process(make_event(pr_payload(action="opened", body=body)))
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, body)]


#
# AC13/AC14: stream processing
#


def test_process_stream_reloads_the_configuration(tmp_path):
    path = write_config(tmp_path, SIMPLE_CONFIG)
    client = FakeClient()
    runner = FakeRunner()

    def lines():
        yield stream_line(comment_payload(body="/dci-rerun"))
        path.write_text(
            'repos:\n  "dci-labs/grout":\n    voting: false\n'
            "    rules:\n      - name: help\n        action: comment\n"
            '        comment: "hello"\n',
            encoding="utf-8",
        )
        yield stream_line(comment_payload(body="/dci-rerun"))

    github_stream.process_stream(lines(), str(path), client, runner, FakeAuth())

    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]
    assert client.calls == [
        ("status", "pending", "waiting for a DCI job"),
        ("comment", COMMENTS_URL, "hello"),
    ]


def test_process_stream_survives_malformed_events_and_config(tmp_path, caplog):
    path = write_config(tmp_path, SIMPLE_CONFIG)
    client = FakeClient()
    runner = FakeRunner()

    def lines():
        yield "this is not json"
        yield stream_line(comment_payload(body="/dci-rerun"))
        path.write_text("repos: [\n", encoding="utf-8")
        yield stream_line(comment_payload(body="/dci-rerun"))
        path.write_text("unknown: 1\n", encoding="utf-8")
        yield stream_line(comment_payload(body="/dci-rerun"))
        yield "{}"

    github_stream.process_stream(lines(), str(path), client, runner, FakeAuth())

    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]
    assert "skipping malformed event" in caplog.text
    assert "invalid YAML" in caplog.text
    assert "unknown key 'unknown'" in caplog.text


def test_process_stream_survives_a_malformed_repository_payload(tmp_path):
    path = write_config(tmp_path, "hint_command: ['true']\n" + SIMPLE_CONFIG)
    client = FakeClient()
    runner = FakeRunner()

    def lines():
        # a non-mapping repository owner used to raise an AttributeError
        payload = comment_payload(body="/dci-rerun")
        payload["repository"] = {
            "full_name": "dci-labs/unknown",
            "name": "unknown",
            "owner": "not a mapping",
        }
        yield stream_line(payload)
        yield stream_line(comment_payload(body="/dci-rerun"))

    github_stream.process_stream(lines(), str(path), client, runner, FakeAuth())

    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]


def test_process_stream_rejects_an_empty_hint_command(tmp_path, caplog):
    path = write_config(tmp_path, SIMPLE_CONFIG)
    client = FakeClient()
    runner = FakeRunner()

    def lines():
        path.write_text("hint_command: []\n" + SIMPLE_CONFIG, encoding="utf-8")
        yield stream_line(comment_payload(body="/dci-rerun"))
        path.write_text(SIMPLE_CONFIG, encoding="utf-8")
        yield stream_line(comment_payload(body="/dci-rerun"))

    github_stream.process_stream(lines(), str(path), client, runner, FakeAuth())

    assert "hint_command must not be empty" in caplog.text
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, None)]


def test_process_stream_survives_a_client_error(tmp_path, caplog):
    class BrokenClient(FakeClient):
        def set_status(self, pulls_url, state, description, context=None):
            raise RuntimeError("API is down")

    path = write_config(tmp_path, SIMPLE_CONFIG)
    client = BrokenClient()

    def lines():
        yield stream_line(comment_payload(body="/dci-rerun"))
        yield stream_line(comment_payload(body="/dci-rerun"))

    github_stream.process_stream(lines(), str(path), client, FakeRunner(), FakeAuth())
    assert "error while processing an event" in caplog.text


def test_main_dry_run_on_synthetic_payloads(tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO)
    sentinel = tmp_path / "ran"
    text = f"""
commands:
  launch: touch {sentinel}
repos:
  "dci-labs/grout":
    voting: true
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        action: run
        command: launch
"""
    path = write_config(tmp_path, text)
    stream = tmp_path / "events.jsonl"
    stream.write_text(
        "\n".join(
            [
                "garbage",
                stream_line(comment_payload(body="/dci-rerun")),
                stream_line(pr_payload(body="TestLab: ocp")),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--dry-run", str(stream)]
        )
        == 0
    )
    err = capsys.readouterr().err
    assert "+ COMMAND touch" in err
    assert "would run command" in caplog.text
    # nothing was launched, so no pending status is posted
    assert "+ POST" not in err
    assert "no GitHub token" not in err
    assert not sentinel.exists()


def test_command_runner_dry_run_does_not_execute_the_command(tmp_path, capsys):
    sentinel = tmp_path / "ran"
    runner = github_stream.CommandRunner(dry_run=True)
    result = runner.command(f"touch {sentinel}")
    assert result.rc == 0
    assert result.actions == ()
    assert f"+ COMMAND touch {sentinel}" in capsys.readouterr().err
    assert not sentinel.exists()
    result = runner.command_pr_body(f"touch {sentinel}", "TestLab: ocp")
    assert result.rc == 0
    assert not sentinel.exists()


def test_engine_apply_dry_run_does_not_post_the_pending_status(tmp_path):
    client = FakeClient()
    client.dry_run = True
    engine, client, _, _ = build(
        tmp_path,
        SIMPLE_CONFIG,
        client=client,
        runner=github_stream.CommandRunner(dry_run=True),
    )
    results = engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert client.calls == []
    assert results == [
        {"rule": "dci-rerun", "index": 0, "action": "run"},
        {"rule": "dci-rerun", "index": 0, "action": "command", "rc": 0},
        {
            "rule": "dci-rerun",
            "index": 0,
            "action": "status",
            "state": "pending",
            "dry_run": True,
        },
    ]


def test_list_hints_dry_run_does_not_run_the_command(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    github_stream._HINTS_CACHE.clear()
    sentinel = tmp_path / "hints"
    assert github_stream.list_hints(("touch", str(sentinel)), dry_run=True) == []
    assert not sentinel.exists()
    assert "dry-run: not running the hint command" in caplog.text
    # the cache stays empty so that a later real run discovers the hints
    assert github_stream._HINTS_CACHE == {}


def test_process_stream_dry_run_does_not_run_the_hint_command(tmp_path):
    github_stream._HINTS_CACHE.clear()
    hints = tmp_path / "hints"
    sentinel = tmp_path / "ran"
    text = f"""
hint_command: "touch {hints}"
commands:
  launch: touch {sentinel}
repos:
  "dci-labs/grout":
    voting: true
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\\s*/dci-rerun'
        action: run
        command: launch
"""
    path = write_config(tmp_path, text)
    client = FakeClient()
    client.dry_run = True
    github_stream.process_stream(
        [stream_line(comment_payload(body="/dci-rerun"))],
        str(path),
        client,
        github_stream.CommandRunner(dry_run=True),
        FakeAuth(),
    )
    assert not hints.exists()
    assert not sentinel.exists()
    assert client.calls == []


#
# AC15: packaging, examples and documentation
#


def test_no_reference_to_the_legacy_configuration():
    paths = [ROOT / "dcipipeline" / "github_stream.py"]
    paths.extend(sorted((ROOT / "examples").glob("github-stream*.yml.example")))
    assert len(paths) > 3
    for path in paths:
        assert "auto.conf" not in path.read_text(encoding="utf-8"), path


def test_examples_are_valid_configurations():
    paths = sorted((ROOT / "examples").glob("github-stream*.yml.example"))
    assert [path.name for path in paths] == [
        "github-stream-bos2.yml.example",
        "github-stream-vcp.yml.example",
        "github-stream.yml.example",
    ]
    for path in paths:
        config = github_stream.load_config(str(path))
        assert config.repos, path


def test_examples_are_yaml():
    for path in sorted((ROOT / "examples").glob("github-stream*.yml.example")):
        assert isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)


def build_example(name, hints=(), pr_body="", files=()):
    "build an engine from one of the shipped examples"
    config = github_stream.load_config(str(ROOT / "examples" / name))
    client = FakeClient(pr_body=pr_body, files=files)
    runner = FakeRunner()
    engine = github_stream.Engine(config, client, runner, FakeAuth(), hints)
    return engine, runner


def test_the_reference_example_dispatches_the_expected_commands():
    engine, runner = build_example("github-stream.yml.example", hints=("Lab",))
    # a "/dci-rerun" comment on a voting repository runs the check
    engine.process(
        make_event(comment_payload(body="/dci-rerun", repo="dci-labs/example"))
    )
    assert runner.calls == [(f"dci-pipeline-check {PR_HTML_URL} -p my-pool", None)]
    # a "recheck" comment too
    runner.calls.clear()
    engine.process(make_event(comment_payload(body="recheck", repo="dci-labs/example")))
    assert runner.calls == [(f"dci-pipeline-check {PR_HTML_URL} -p my-pool", None)]
    # a new pull request with a Test<hint>: description launches through
    # dci-auto-launch, with the description on its stdin
    runner.calls.clear()
    engine.process(
        make_event(
            pr_payload(action="opened", body="TestLab: ocp", repo="dci-labs/example")
        )
    )
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, "TestLab: ocp")]
    # a comment from a bot on another repository of the organizations is
    # ignored by the catch-all entry
    runner.calls.clear()
    engine.process(
        make_event(comment_payload(body="/dci-rerun", repo="dci-labs/other"))
    )
    assert runner.calls == []


def test_the_bos2_example_dispatches_the_expected_commands():
    engine, runner = build_example("github-stream-bos2.yml.example", hints=("Lab",))
    # a comment asking for a rerun launches nothing: only the pull
    # request events are handled by this configuration
    engine.process(make_event(comment_payload(body="/dci-rerun")))
    assert runner.calls == []
    # a trailer-only force push by the bot is ignored
    engine.process(make_event(pr_payload(action="synchronize", sender="grout-bot")))
    assert runner.calls == []
    # a new pull request with hints launches through dci-auto-launch,
    # with the description on its stdin
    engine.process(make_event(pr_payload(action="opened", body="TestLab: ocp")))
    assert runner.calls == [("dci-auto-launch " + PR_HTML_URL, "TestLab: ocp")]
    # a new pull request without hints gets the default pipeline
    runner.calls.clear()
    engine.process(make_event(pr_payload(action="opened", body="no hints")))
    assert runner.calls == [
        (f"dci-pipeline-check {PR_HTML_URL} -p baremetal grout-test", None)
    ]


def test_the_vcp_example_dispatches_the_expected_commands():
    engine, runner = build_example("github-stream-vcp.yml.example", hints=("Bos2",))
    certsuite = "redhat-best-practices-for-k8s/certsuite"
    collection = "redhatci/ansible-collection-redhatci-ocp"
    # a "/dci-rerun" comment on the certsuite repository runs the check
    engine.process(make_event(comment_payload(body="/dci-rerun", repo=certsuite)))
    assert runner.calls == [
        (f"dci-pipeline-check {PR_HTML_URL} -p certsuite-green", None)
    ]
    # a new pull request with hints on the collection launches through
    # dci-auto-launch, with the description on its stdin
    runner.calls.clear()
    engine.process(
        make_event(
            pr_payload(action="opened", body="TestBos2: control-plane", repo=collection)
        )
    )
    assert runner.calls == [
        ("dci-auto-launch " + PR_HTML_URL, "TestBos2: control-plane")
    ]
    # a pull request touching a role runs the job of that role only
    runner.calls.clear()
    engine, runner = build_example(
        "github-stream-vcp.yml.example",
        hints=("Bos2",),
        files=("roles/preflight/tasks/main.yml",),
    )
    engine.process(make_event(pr_payload(action="synchronize", repo=collection)))
    assert runner.calls == [
        (f"dci-pipeline-check {PR_HTML_URL} -p preflight-green", None)
    ]
    # a merged pull request on the certsuite repository is checked again
    runner.calls.clear()
    engine.process(make_event(pr_payload(action="closed", merged=True, repo=certsuite)))
    assert runner.calls == [
        (f"dci-pipeline-check {PR_HTML_URL} -p certsuite-green", None)
    ]


def test_console_script_is_declared():
    setup_py = (ROOT / "setup.py").read_text(encoding="utf-8")
    assert "dci-github-stream=dcipipeline.github_stream:main" in setup_py


def test_rpm_spec_lists_the_console_script():
    spec = (ROOT / "dci-pipeline.spec").read_text(encoding="utf-8")
    assert "%{_bindir}/dci-github-stream" in spec


def test_rpm_spec_requires_jinja2():
    spec = (ROOT / "dci-pipeline.spec").read_text(encoding="utf-8")
    assert "Requires:       python3-jinja2" in spec


def test_requirements_list_jinja2():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "jinja2" in requirements.split()


def test_examples_are_packaged():
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "include examples/*" in manifest


def test_readme_documents_the_tool():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## dci-github-stream" in readme
    for expected in (
        "GITHUB_STREAM_CONF",
        "--dry-run",
        "send_pending_msg",
        "DCI / DCI Job",
        "~/.config/dci-pipeline/github-stream.yml",
        "match:",
        "{{ event.data.github.payload.pull_request.html_url }}",
        "shquote",
    ):
        assert expected in readme
    assert "/etc/dci-pipeline/github-stream.yml" not in readme


def test_documentation_uses_the_per_user_default_config_path():
    paths = [ROOT / "dcipipeline" / "github_stream.py"]
    paths.extend(sorted((ROOT / "examples").glob("github-stream*.yml.example")))
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "/etc/dci-pipeline/github-stream.yml" not in text, path
    doc = github_stream.__doc__ or ""
    assert "~/.config/dci-pipeline/github-stream.yml" in doc
    assert "GITHUB_STREAM_CONF" in doc


#
# --check-config
#


def test_check_config_accepts_a_valid_file(tmp_path, capsys, caplog):
    caplog.set_level(logging.INFO, logger=github_stream.LOG.name)
    path = write_config(tmp_path, SIMPLE_CONFIG)
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--check-config"]
        )
        == 0
    )
    assert "configuration is valid (1 repository pattern(s), 1 rule(s))" in caplog.text
    assert capsys.readouterr().err == ""


def test_check_config_reports_an_invalid_file(tmp_path, capsys):
    path = write_config(tmp_path, "unknown: 1\n")
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--check-config"]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert str(path) in err
    assert "unknown key 'unknown'" in err


def test_check_config_names_the_file_repository_and_rule(tmp_path, capsys):
    text = (
        'commands:\n  launch: "true"\nrepos:\n  "dci-labs/grout":\n'
        "    voting: true\n    rules:\n      - name: broken\n"
        "        action: run\n"
    )
    path = write_config(tmp_path, text)
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--check-config"]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert str(path) in err
    assert "repository 'dci-labs/grout'" in err
    assert "rule #0 (broken)" in err


def test_check_config_reports_a_missing_file(tmp_path, capsys):
    path = tmp_path / "missing.yml"
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--check-config"]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert str(path) in err
    assert "configuration file not found" in err


def test_check_config_needs_no_token_no_stdin_and_no_client(tmp_path, monkeypatch):
    path = write_config(tmp_path, SIMPLE_CONFIG)

    def forbidden(*args, **kwargs):
        raise AssertionError("check-config must not go further than load_config()")

    class Unreadable:
        "a standard input that fails when read"

        def __iter__(self):
            raise AssertionError("check-config must not read the stream")

        def read(self):
            raise AssertionError("check-config must not read the stream")

    monkeypatch.setattr(github_stream, "GitHubClient", forbidden)
    monkeypatch.setattr(github_stream, "CommandRunner", forbidden)
    monkeypatch.setattr(github_stream, "AuthResolver", forbidden)
    monkeypatch.setattr(github_stream, "process_stream", forbidden)
    monkeypatch.setattr(github_stream, "list_hints", forbidden)
    monkeypatch.setattr(github_stream.sys, "stdin", Unreadable())
    monkeypatch.setattr(github_stream, "load_token", forbidden)
    assert (
        github_stream.main(
            ["dci-github-stream", "--config", str(path), "--check-config"]
        )
        == 0
    )


#
# decision lines
#


DECISION_CONFIG = """
commands:
  launch: "true"
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: first
        match: ['data.github.payload.pull_request.body =~ ^Test']
        action: run
        command: launch
        continue: true
      - name: second
        match: ['data.github.payload.pull_request.body =~ /help']
        action: comment
        comment: "hello"
"""


def decision_lines(caplog):
    "return the decision lines logged so far"
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("decision: ")
    ]


def test_decision_line_per_selected_rule(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=github_stream.LOG.name)
    path = write_config(tmp_path, DECISION_CONFIG)
    github_stream.process_stream(
        [stream_line(pr_payload(body="TestLab: ocp\n/help"))],
        str(path),
        FakeClient(),
        FakeRunner(),
        FakeAuth(),
    )
    assert decision_lines(caplog) == [
        "decision: repo=dci-labs/grout action=opened rule=0 effect=run rc=0",
        "decision: repo=dci-labs/grout action=opened rule=1 effect=comment rc=-",
    ]


def test_decision_line_reports_effect_none_without_a_match(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger=github_stream.LOG.name)
    path = write_config(tmp_path, DECISION_CONFIG)
    github_stream.process_stream(
        [stream_line(pr_payload(body="nothing to see"))],
        str(path),
        FakeClient(),
        FakeRunner(),
        FakeAuth(),
    )
    assert decision_lines(caplog) == [
        "decision: repo=dci-labs/grout action=opened rule=- effect=none rc=-"
    ]


def test_decision_line_reports_the_command_exit_code(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=github_stream.LOG.name)
    path = write_config(tmp_path, DECISION_CONFIG)
    github_stream.process_stream(
        [stream_line(pr_payload(body="TestLab: ocp"))],
        str(path),
        FakeClient(),
        FakeRunner([github_stream.CommandResult(rc=7)]),
        FakeAuth(),
    )
    assert decision_lines(caplog)[0] == (
        "decision: repo=dci-labs/grout action=opened rule=0 effect=run rc=7"
    )


def test_log_file_rotates_while_the_writer_runs(tmp_path):
    config = write_config(tmp_path, "hint_command: ['true']\n" + OTHER_REPO_CONFIG)
    events = tmp_path / "events.jsonl"
    events.write_text(
        "\n".join(
            stream_line(comment_payload(body=f"hello {index}")) for index in range(50)
        )
        + "\n",
        encoding="utf-8",
    )
    log = tmp_path / "logs" / "github.log"
    result = github_stream.subprocess.run(
        [
            github_stream.sys.executable,
            github_stream.__file__,
            "--verbose",
            "--config",
            str(config),
            "--log-file",
            str(log),
            "--log-max-bytes",
            "200",
            "--log-backups",
            "2",
            str(events),
        ],
        stdout=github_stream.subprocess.PIPE,
        stderr=github_stream.subprocess.PIPE,
        universal_newlines=True,
    )
    assert result.returncode == 0, result.stderr
    # the application owns the file: it creates the directory and rotates on
    # every write, so two generations appear while it keeps running
    assert log.is_file()
    assert (log.parent / (log.name + ".1")).is_file()
    assert (log.parent / (log.name + ".2")).is_file()


def test_verbose_cli_logs_unselected_stream_lines(tmp_path):
    config = write_config(tmp_path, "hint_command: ['true']\n" + OTHER_REPO_CONFIG)
    command = [
        github_stream.sys.executable,
        github_stream.__file__,
        "--config",
        str(config),
    ]
    payload = json.dumps({"event": "push", "body": "private-payload-marker"}) + "\n"
    verbose = github_stream.subprocess.run(
        command + ["--verbose"], input=payload, capture_output=True, text=True
    )
    assert verbose.returncode == 0
    assert "received stream line 1" in verbose.stderr
    assert "no configuration for the repository" in verbose.stderr
    assert "private-payload-marker" not in verbose.stderr
    normal = github_stream.subprocess.run(
        command, input=payload, capture_output=True, text=True
    )
    assert normal.returncode == 0
    assert "received stream line" not in normal.stderr


def test_unselected_rule_logs_condition_without_event_body(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger=github_stream.LOG.name)
    config = write_config(
        tmp_path,
        """
commands:
  check: echo check
repos:
  "dci-labs/grout":
    voting: false
    rules:
      - name: hints
        match: ['data.github.payload.pull_request.body =~ ^TestLab:']
        command: check
""",
    )
    runner = FakeRunner()
    github_stream.process_stream(
        [stream_line(pr_payload(body="private-payload-marker"))],
        str(config),
        FakeClient(),
        runner,
        FakeAuth(),
    )
    assert "processing pull_request event, action=opened" in caplog.text
    assert (
        "rule hints not selected (data.github.payload.pull_request.body =~ ^TestLab:)"
        in caplog.text
    )
    assert "no rule selected" in caplog.text
    assert "private-payload-marker" not in caplog.text
    assert not runner.calls


@pytest.mark.parametrize("exit_code", [0, 3])
def test_command_output_and_exit_code_are_logged(tmp_path, caplog, exit_code):
    caplog.set_level(logging.INFO, logger=github_stream.LOG.name)
    config = yaml.safe_load(SIMPLE_CONFIG)
    config["commands"]["launch"] = (
        "printf 'first line\\nsecond line\\n'; "
        "printf 'diagnostic\\n' >&2; "
        f"exit {exit_code}"
    )
    engine, _, _, _ = build(
        tmp_path,
        yaml.safe_dump(config),
        runner=github_stream.CommandRunner(),
    )
    results = engine.process(make_event(comment_payload()))
    assert "command launch (dci-rerun) stdout: first line" in caplog.text
    assert "command launch (dci-rerun) stdout: second line" in caplog.text
    assert "command launch (dci-rerun) stderr: diagnostic" in caplog.text
    assert f"exited with code {exit_code}" in caplog.text
    assert f"{REPO}#42:" in caplog.text
    assert any(item.get("rc") == exit_code for item in results)


def test_dry_run_does_not_log_a_command_exit(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=github_stream.LOG.name)
    client = FakeClient()
    client.dry_run = True
    engine, _, _, _ = build(
        tmp_path,
        SIMPLE_CONFIG,
        client=client,
        runner=github_stream.CommandRunner(dry_run=True),
    )
    engine.process(make_event(comment_payload()))
    assert "would run command" in caplog.text
    assert "exited with code" not in caplog.text


# test_github_stream.py ends here
