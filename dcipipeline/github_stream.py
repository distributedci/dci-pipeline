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

"""dci-github-stream - run DCI jobs from a stream of GitHub events.

The tool reads the events stream of the DCI control server on its
standard input, one JSON object per line, and applies the rules
described in a YAML configuration file to every event. The default
configuration file is ~/.config/dci-pipeline/github-stream.yml, a
per-user file so that several accounts on the same host can each run
their own service. The --config option wins over the
GITHUB_STREAM_CONF environment variable, which wins over that default.

The configuration is reloaded for every event so that the rules can be
changed without restarting the service reading the stream. It is also
validated once before the stream is connected: an invalid configuration
stops the tool with a non-zero exit status.

Every event of the stream is fully open to the tool: the event is the
line of the stream as is, with one reserved event_name key injected
(resolved from the data.github.event key of the GitHub webhooks and
from the event routing key of the other events), so the rules select
the events they apply to with a list of '<path> <op> <value>'
conditions on any field of the event: the GitHub webhooks live under
data.github.payload, the other events (the heartbeats, the dci.*
events) expose their routing key, their timestamp and their data
object. An event no rule selects is simply ignored. The commands, the
comments, the pending descriptions, the standard inputs and the match
values are Jinja templates expanded with the event: see the README for
the grammar and the available variables and filters.

The GitHub API is reached directly at https://api.github.com unless the
GITHUB_API_URL environment variable points at another base URL, for
going through a proxy such as dci-github-proxy: the api.github.com URLs
carried by the events are rewritten to that base, and the credentials
that such a proxy may embed in the URLs of its responses are stripped
(the token travels in the Authorization header). The token is read from
the GITHUB_TOKEN environment variable or from the GITHUB_TOKEN= line of
~/.config/dci-pipeline/config; with dci-github-proxy it is the
base64 of <remoteci_id>:<api_secret>.

Every rule can run a shell command, post a comment on the pull request or
simply ignore the event. A shell command is executed with bash, and a few
helper functions are available to it:

  send_pending_msg "waiting for a DCI job"
  send_success_msg "SUCCESS"
  send_comment "some text"

Each helper only records the action to perform, and the actions are
replayed through the GitHub API once the command completed, in the order
they were recorded.

Example:

  $ dcictl --dci-config ~/.config/dci-pipeline/dci_credentials.yml events | dci-github-stream --config github-stream.yml

Use --dry-run to print the GitHub API calls, the commands and the test
hint discovery the tool would perform instead of executing them.

Use --check-config to only load and validate the configuration file: the
command then returns 0 on success, or 1 after printing the error on the
standard error. It needs no token, makes no network access and runs no
hint command, so it is safe to call before installing or restarting a
service.

Every event handled by the tool is summarised by one stable decision line
per selected rule:

  decision: repo=<repo> action=<action> rule=<index> effect=<effect> rc=<rc>

with <index> the zero-based position of the rule in its repository block,
<effect> one of run, comment or ignore, and <rc> the exit code of the
command of a run rule (- when no command was executed). A rule using
continue: true can be followed by another rule, hence several lines for
the same event. effect=none is reported when no rule matched.
"""

import argparse
import json
import logging
import logging.handlers
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlunparse
from dataclasses import dataclass, field
from typing import Optional

import jinja2
import yaml
from jinja2.meta import find_undeclared_variables

LOG = logging.getLogger("dci-github-stream")

STATUS_CONTEXT = "DCI / DCI Job"
STATE_PENDING = "pending"
STATE_SUCCESS = "success"
DEFAULT_PENDING_DESCRIPTION = "waiting for a DCI job"
SUCCESS_DESCRIPTION = "SUCCESS"

DEFAULT_CONFIG_PATH = "~/.config/dci-pipeline/github-stream.yml"
CONFIG_ENV = "GITHUB_STREAM_CONF"
TOKEN_ENV = "GITHUB_TOKEN"
TOKEN_CONFIG_PATH = "~/.config/dci-pipeline/config"
ACTIONS_ENV = "DCI_GITHUB_STREAM_ACTIONS"

API_URL = "https://api.github.com"
# the GitHub API base URL of the tool, for going through a proxy such
# as dci-github-proxy instead of talking to GitHub directly
API_URL_ENV = "GITHUB_API_URL"
HTTP_TIMEOUT = 30
DEFAULT_COMMAND_TIMEOUT = 3600
HINT_TIMEOUT = 60
HINT_LIST_COMMAND = ("dci-auto-launch", "--list-sections")

# The results of the GitHub API authorization checks are cached for this
# many seconds, so a membership revoked on GitHub stops being honored
# when the cache entry expires instead of when the service restarts.
AUTH_CACHE_TTL = 3600

# The comment events keep a specific authorization behavior (refusal
# comment posted on the issue): they are told apart with the reserved
# event_name key injected by parse_event().
KIND_COMMENT = "issue_comment"
KIND_PULL_REQUEST = "pull_request"

# paths of the GitHub webhook inside the DCI events stream envelope:
# a line of the stream carries {"event": "<routing key>", "timestamp":
# ..., "data": {"github": {"event": ..., "delivery_id": ..., "payload":
# {...}}}}, so every field of the stream stays open to the rules
ENVELOPE_GITHUB_PATH = "data.github"
PAYLOAD_PATH = "data.github.payload"

ACTION_RUN = "run"
ACTION_COMMENT = "comment"
ACTION_IGNORE = "ignore"
ACTIONS = (ACTION_RUN, ACTION_COMMENT, ACTION_IGNORE)

# effect reported by the decision line of an event no rule selected
EFFECT_NONE = "none"

# exit status used for an invalid configuration, before the stream is read
EXIT_CONFIG = 1

# operators of the match conditions
MATCH_OP_EQ = "=="
MATCH_OP_NE = "!="
MATCH_OP_RE = "=~"
MATCH_OP_NRE = "!~"
MATCH_OPS = (MATCH_OP_EQ, MATCH_OP_NE, MATCH_OP_RE, MATCH_OP_NRE)

# the only top level variables usable in the Jinja templates of the
# configuration: the event payload and the test hint names pattern
ALLOWED_TEMPLATE_VARIABLES = frozenset(("event", "hints_pattern"))

# Rule names are quoted in the refusal comments posted on pull requests.
REFUSAL_FORMAT = "{sender} unauthorized to call {command}"
REFUSAL_NO_SENDER_FORMAT = "unauthorized to call {command}: no login found"

TOP_LEVEL_KEYS = ("auth", "commands", "hint_command", "repos")
AUTH_KEYS = ("orgs", "collaborator", "repos", "users")
REPO_KEYS = (
    "auth",
    "commands",
    "pending_description",
    "rules",
    "skip",
    "skip_labels",
    "voting",
)
RULE_KEYS = (
    "action",
    "auth",
    "command",
    "comment",
    "continue",
    "match",
    "name",
    "pending_description",
    "stdin",
)

# resolved value of a dot path that does not exist in the payload
_MISSING = object()

_NEVER_MATCH = re.compile(r"(?!)")


class ConfigError(Exception):
    """raised when the configuration file is not valid"""


#
# Template expansion
#


def _finalize(value):
    "render a JSON null as an empty string, like the legacy expansion did"
    return "" if value is None else value


JINJA_ENV = jinja2.Environment(
    undefined=jinja2.StrictUndefined,
    keep_trailing_newline=True,
    finalize=_finalize,
)
JINJA_ENV.filters["shquote"] = shlex.quote
DEFAULT_PENDING_TEMPLATE = JINJA_ENV.from_string(DEFAULT_PENDING_DESCRIPTION)


def _compile_template(source, where, what):
    """compile a Jinja template of the configuration.

    The syntax errors and the references to a variable other than event
    and hints_pattern are reported as configuration errors naming the
    file, the repository, the rule and the key.
    """
    _as_str(source, f"{where}: {what}")
    try:
        ast = JINJA_ENV.parse(source)
    except jinja2.TemplateSyntaxError as exc:
        raise ConfigError(f"{where}: invalid {what}: {exc}")
    unknown = find_undeclared_variables(ast) - ALLOWED_TEMPLATE_VARIABLES
    if unknown:
        raise ConfigError(
            f"{where}: unknown template variable(s) "
            f"{', '.join(sorted(unknown))} in {what} "
            f"(expected one of {', '.join(sorted(ALLOWED_TEMPLATE_VARIABLES))})"
        )
    return JINJA_ENV.from_string(source)


def _stringify(value):
    """return the string form of a resolved payload value.

    Booleans, numbers and null are compared through their JSON string
    form, so that 'pull_request.merged == true' works.
    """
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return str(value)


def resolve_path(data, path):
    """resolve a dot separated path into a nested payload.

    Return _MISSING when the path does not exist. Accessing a key of a
    lazy event or of its lazy pull request triggers the enrichment of
    the missing pull request data, so both the matchers and the Jinja
    templates go through this resolution.
    """
    current = data
    for key in path.split("."):
        if not isinstance(current, dict):
            return _MISSING
        try:
            current = current[key]
        except KeyError:
            return _MISSING
    return current


#
# Match conditions
#


@dataclass(frozen=True)
class Condition:
    "one '<path> <op> <value>' match condition of a rule"

    path: str
    op: str
    value: str
    template: "jinja2.Template"

    def __str__(self):
        return f"{self.path} {self.op} {self.value}"


def _split_match_string(text, where):
    "split a match string on the first occurrence of an operator"
    found = None
    for op in MATCH_OPS:
        position = text.find(op)
        if position != -1 and (found is None or position < found[1]):
            found = (op, position)
    if found is None:
        raise ConfigError(
            f"{where}: missing operator "
            f"(expected one of {', '.join(MATCH_OPS)}) in '{text}'"
        )
    op, position = found
    return text[:position].strip(), op, text[position + len(op) :].strip()


def _strip_quotes(value):
    "remove one pair of surrounding quotes from a match value"
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_match_string(text, where):
    """parse one '<path> <op> <value>' match condition.

    The value is a Jinja template; a regular expression value without
    any template variable is compile checked here, the ones using
    hints_pattern are compiled per event.
    """
    _as_str(text, where)
    path, op, value = _split_match_string(text, where)
    if not path:
        raise ConfigError(f"{where}: missing path in '{text}'")
    value = _strip_quotes(value)
    template = _compile_template(value, where, "match value")
    if op in (MATCH_OP_RE, MATCH_OP_NRE):
        ast = JINJA_ENV.parse(value)
        if not find_undeclared_variables(ast):
            try:
                re.compile(value, re.IGNORECASE | re.MULTILINE)
            except re.error as exc:
                raise ConfigError(
                    f"{where}: invalid regular expression in match value: {exc}"
                )
    return Condition(path=path, op=op, value=value, template=template)


#
# Event parsing
#


def _event_name(payload):
    """return the event name carried by the line of the stream, if any.

    The GitHub webhooks of the DCI events stream carry the GitHub event
    name (pull_request, issue_comment, ...) in data.github.event; the
    other events of the stream (the heartbeats, the dci.* events) only
    carry their routing key in the event key.
    """
    github = resolve_path(payload, ENVELOPE_GITHUB_PATH)
    if isinstance(github, dict):
        value = github.get("event")
        if isinstance(value, str):
            return value.strip().lower()
    value = payload.get("event")
    if isinstance(value, str):
        return value.strip().lower()
    return ""


def _missing_variable(exc):
    "name the missing variable of a Jinja template error"
    match = re.search(r"no attribute '([^']+)'", str(exc))
    if match:
        return "missing variable '%s'" % match.group(1)
    match = re.search(r"'([^']+)' is undefined", str(exc))
    if match:
        return "missing variable '%s'" % match.group(1)
    return str(exc)


def parse_event(line):
    """parse one line of the event stream.

    Return the event with one reserved event_name key injected,
    resolved from the data.github.event key of the GitHub webhooks and
    from the event routing key of the other events of the stream, and
    left empty when the event carries no name. Every field of the event
    stays open to the rules: an event no rule selects is simply reported
    with effect=none. This never raises and never stops the stream.
    """
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="replace")
    line = line.strip()
    if not line:
        return None
    try:
        payload = json.loads(line)
    except ValueError as exc:
        LOG.warning("skipping malformed event: %s", exc)
        return None
    if not isinstance(payload, dict):
        LOG.warning("skipping event that is not a JSON object")
        return None
    payload = dict(payload)
    payload["event_name"] = _event_name(payload)
    return payload


def repo_parts(event):
    """return (full_name, org, name) derived from the repository object.

    The repository of a GitHub webhook lives under data.github.payload.
    The organization and the repository name fall back to the parts of
    the full name when the owner object is missing or malformed.
    """
    repository = resolve_path(event, f"{PAYLOAD_PATH}.repository")
    if not isinstance(repository, dict):
        repository = {}
    full_name = repository.get("full_name") or ""
    if not isinstance(full_name, str):
        full_name = ""
    owner = repository.get("owner") or {}
    if isinstance(owner, dict) and isinstance(owner.get("login"), str):
        org = owner["login"]
    else:
        org = full_name.split("/")[0] if "/" in full_name else ""
    name = repository.get("name") or (full_name.split("/")[-1] if full_name else "")
    if not isinstance(name, str):
        name = ""
    return full_name, org, name


def pr_number(event):
    "return the number of the pull request (or of the issue) of the event"
    for path in (
        f"{PAYLOAD_PATH}.pull_request.number",
        f"{PAYLOAD_PATH}.issue.number",
    ):
        value = resolve_path(event, path)
        if value is not _MISSING and value is not None:
            return value
    return ""


def comments_url(event):
    "return the URL used to comment on the pull request of the event"
    for path in (
        f"{PAYLOAD_PATH}.issue.comments_url",
        f"{PAYLOAD_PATH}.pull_request.comments_url",
    ):
        value = resolve_path(event, path)
        if isinstance(value, str) and value:
            return value
    return ""


def pulls_url(event):
    "return the API URL of the pull request of the event"
    value = resolve_path(event, f"{PAYLOAD_PATH}.pull_request.url")
    if isinstance(value, str) and value:
        return value
    return ""


def sender_login(event):
    "return the login of the sender of the event"
    value = resolve_path(event, f"{PAYLOAD_PATH}.sender.login")
    if isinstance(value, str):
        return value
    return ""


def event_action(event):
    "return the action of the GitHub payload of the event, if any"
    value = resolve_path(event, f"{PAYLOAD_PATH}.action")
    if isinstance(value, str):
        return value
    return ""


#
# Configuration
#


@dataclass(frozen=True)
class AuthSpec:
    "how the sender of an event is authorized"

    orgs: tuple = ()
    repos: tuple = ()
    collaborator: bool = False
    # explicit GitHub logins allowed by name (bot accounts included),
    # stored normalized
    users: tuple = ()

    @property
    def active(self):
        "return True if the specification restricts anything"
        return (
            bool(self.orgs) or bool(self.repos) or bool(self.users) or self.collaborator
        )


@dataclass
class Rule:
    "a configuration rule"

    name: str
    index: int
    action: str = ACTION_RUN
    command: Optional[str] = None
    comment: Optional["jinja2.Template"] = None
    stdin: Optional["jinja2.Template"] = None
    pending_description: Optional["jinja2.Template"] = None
    continue_after: bool = False
    auth: Optional[AuthSpec] = None
    match: tuple = ()


@dataclass
class RepoConfig:
    "the configuration of one repository"

    pattern: str
    regex: "re.Pattern"
    skip: bool = False
    skip_labels: tuple = ()
    voting: bool = True
    auth: Optional[AuthSpec] = None
    pending_description: "jinja2.Template" = DEFAULT_PENDING_TEMPLATE
    commands: dict = field(default_factory=dict)
    rules: tuple = ()


@dataclass
class Config:
    "the whole configuration file"

    path: str
    auth: Optional[AuthSpec] = None
    commands: dict = field(default_factory=dict)
    hint_command: tuple = HINT_LIST_COMMAND
    repos: tuple = ()


def _check_keys(data, allowed, where):
    "raise ConfigError for every key that is not part of the schema"
    for key in data:
        if key not in allowed:
            raise ConfigError(f"{where}: unknown key '{key}'")


def _as_bool(value, where):
    "validate a boolean value"
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected a boolean, got {value!r}")
    return value


def _as_str(value, where):
    "validate a string value"
    if not isinstance(value, str):
        raise ConfigError(f"{where}: expected a string, got {value!r}")
    return value


def _as_list(value, where):
    "validate a list value"
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"{where}: expected a list, got {value!r}")
    return list(value)


def _as_str_list(value, where):
    "validate a list of strings"
    return tuple(_as_str(item, where) for item in _as_list(value, where))


def _normalize_login(login):
    """normalize a GitHub login for comparison purposes.

    The leading @ of a mention, the [bot] suffix of a bot account and
    the case are irrelevant: "@CodeRabbitAI[bot]", "coderabbitai" and
    "CodeRabbitAI" all name the same account. An empty or missing login
    normalizes to the empty string, which never matches an entry of the
    users allowlist.
    """
    login = login or ""
    if login.startswith("@"):
        login = login[1:]
    if login.endswith("[bot]"):
        login = login[: -len("[bot]")]
    return login.lower()


def _load_auth(value, where):
    "validate an auth specification"
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError(
            f"{where}: expected a mapping with orgs/collaborator/repos/users"
        )
    if not value:
        # An explicitly empty specification (auth: {}) is the public
        # opt-out: every check is disabled.
        return AuthSpec()
    _check_keys(value, AUTH_KEYS, where)
    orgs = _as_str_list(value.get("orgs", ()), f"{where}: orgs")
    repos = _as_str_list(value.get("repos", ()), f"{where}: repos")
    for full_name in repos:
        if "/" not in full_name:
            raise ConfigError(
                f"{where}: repos: expected <org>/<repo> names, got '{full_name}'"
            )
    users = _as_str_list(value.get("users", ()), f"{where}: users")
    users = tuple(_normalize_login(user) for user in users)
    for user in users:
        if not user:
            raise ConfigError(
                f"{where}: users: expected GitHub logins, got an empty one"
            )
    # Any other specification checks the collaborators of the repository
    # of the event by default: "collaborator: false" restricts it to the
    # extra repositories, the organizations and the explicit users.
    collaborator = _as_bool(value.get("collaborator", True), f"{where}: collaborator")
    return AuthSpec(orgs=orgs, repos=repos, collaborator=collaborator, users=users)


def _load_commands(value, where):
    "validate the named commands of the configuration"
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping of command name to script")
    commands = {}
    for name, script in value.items():
        _as_str(name, f"{where}: command name")
        commands[name] = _compile_template(
            script, f"{where}: command '{name}'", "command"
        )
    return commands


def _load_rule(index, value, where, commands):
    "validate one rule"
    where = f"{where} rule #{index}"
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping")
    name = value.get("name")
    if name is None:
        raise ConfigError(f"{where}: missing name")
    where = f"{where} ({name})"
    _check_keys(value, RULE_KEYS, where)
    rule = Rule(name=_as_str(name, f"{where}: name"), index=index)
    action = _as_str(value.get("action", ACTION_RUN), f"{where}: action")
    if action not in ACTIONS:
        raise ConfigError(
            f"{where}: unknown action '{action}' (expected one of {', '.join(ACTIONS)})"
        )
    rule.action = action
    if "stdin" in value:
        rule.stdin = _compile_template(value["stdin"], where, "stdin")
    if "command" in value:
        rule.command = _as_str(value["command"], f"{where}: command")
        if rule.command not in commands:
            raise ConfigError(f"{where}: unknown command '{rule.command}'")
        if action != ACTION_RUN:
            raise ConfigError(f"{where}: command is only valid for the run action")
    if "comment" in value:
        rule.comment = _compile_template(value["comment"], where, "comment")
    if "pending_description" in value:
        rule.pending_description = _compile_template(
            value["pending_description"], where, "pending_description"
        )
    if "continue" in value:
        rule.continue_after = _as_bool(value["continue"], f"{where}: continue")
    if "auth" in value:
        rule.auth = _load_auth(value["auth"], f"{where}: auth")
    if "match" in value:
        raw = value["match"]
        if isinstance(raw, str):
            raw = [raw]
        rule.match = tuple(
            parse_match_string(item, f"{where}: match")
            for item in _as_list(raw, f"{where}: match")
        )
    if action == ACTION_RUN and not rule.command:
        raise ConfigError(f"{where}: the run action requires a command")
    if action == ACTION_COMMENT and not rule.comment:
        raise ConfigError(f"{where}: the comment action requires a comment")
    return rule


def _load_repo(pattern, value, where, common_commands):
    "validate the configuration of one repository"
    # The pattern is matched against the whole <org>/<repo> name by
    # find_repo(), so "dci-labs/grout" does not capture "dci-labs/grout-config".
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"{where}: invalid repository pattern: {exc}")
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping")
    _check_keys(value, REPO_KEYS, where)
    repo = RepoConfig(pattern=pattern, regex=regex)
    if "skip" in value:
        repo.skip = _as_bool(value["skip"], f"{where}: skip")
    if "skip_labels" in value:
        repo.skip_labels = _as_str_list(value["skip_labels"], f"{where}: skip_labels")
    if "voting" in value:
        repo.voting = _as_bool(value["voting"], f"{where}: voting")
    if "pending_description" in value:
        repo.pending_description = _compile_template(
            value["pending_description"], where, "pending_description"
        )
    if "auth" in value:
        repo.auth = _load_auth(value["auth"], f"{where}: auth")
    commands = dict(common_commands)
    if "commands" in value:
        commands.update(_load_commands(value["commands"], f"{where}: commands"))
    repo.commands = commands
    raw_rules = _as_list(value.get("rules", ()), f"{where}: rules")
    rules = []
    for index, raw_rule in enumerate(raw_rules):
        rules.append(_load_rule(index, raw_rule, where, commands))
    repo.rules = tuple(rules)
    if repo.voting and not repo.skip:
        if not any(rule.action == ACTION_RUN for rule in rules):
            raise ConfigError(
                f"{where}: voting is enabled but no rule runs a command, "
                "set voting to false"
            )
    return repo


def load_config(path=None):
    """load and validate the configuration file.

    Raise ConfigError with the file name, the repository pattern and the
    rule index when something is wrong.
    """
    if path is None:
        path = default_config_path()
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="utf-8") as fobj:
            data = yaml.safe_load(fobj)
    except FileNotFoundError:
        raise ConfigError(f"{path}: configuration file not found")
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read the configuration file: {exc}")
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a mapping")
    _check_keys(data, TOP_LEVEL_KEYS, path)
    config = Config(path=path)
    config.auth = _load_auth(data.get("auth"), f"{path}: auth")
    config.commands = _load_commands(data.get("commands"), f"{path}: commands")
    if "hint_command" in data:
        value = data["hint_command"]
        if isinstance(value, str):
            hint_command = tuple(shlex.split(value))
        else:
            hint_command = _as_str_list(value, f"{path}: hint_command")
        if not hint_command:
            raise ConfigError(f"{path}: hint_command must not be empty")
        config.hint_command = hint_command
    repos = data.get("repos") or {}
    if not isinstance(repos, dict):
        raise ConfigError(f"{path}: repos must be a mapping")
    config.repos = tuple(
        _load_repo(pattern, value, f"{path}: repository '{pattern}'", config.commands)
        for pattern, value in repos.items()
    )
    return config


def default_config_path():
    """return the configuration file to use when --config is not given.

    The precedence is --config, then the GITHUB_STREAM_CONF environment
    variable, then the per-user DEFAULT_CONFIG_PATH. The path returned here
    is expanded by load_config().
    """
    return os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH


_HINTS_CACHE = {}


def list_hints(command=None, dry_run=False):
    """return the list of the test hint names.

    The names come from the command given by the hint_command configuration
    key, dci-auto-launch --list-sections by default, and are cached. In
    dry-run mode the command is not run, the cache is left untouched and an
    empty list is returned.
    """
    if command is None:
        command = HINT_LIST_COMMAND
    key = (
        tuple(command) if not isinstance(command, str) else tuple(shlex.split(command))
    )
    if dry_run:
        LOG.info("dry-run: not running the hint command '%s'", " ".join(key))
        return []
    if key in _HINTS_CACHE:
        return _HINTS_CACHE[key]
    hints = []
    try:
        proc = subprocess.run(
            list(key),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=HINT_TIMEOUT,
            check=False,
        )
        if proc.returncode != 0:
            LOG.warning(
                "cannot list the test hints with '%s': %s",
                " ".join(key),
                proc.stderr.strip(),
            )
        hints = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.error("cannot run '%s': %s", " ".join(key), exc)
    _HINTS_CACHE[key] = hints
    return hints


#
# GitHub API
#


def load_token():
    "read the GitHub token from the environment or from the configuration file"
    token = os.environ.get(TOKEN_ENV)
    if token:
        return token
    try:
        with open(os.path.expanduser(TOKEN_CONFIG_PATH), encoding="utf-8") as fobj:
            for line in fobj:
                line = line.strip()
                if line.startswith(f"{TOKEN_ENV}="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        return ""
    return ""


class GitHubClient:
    "minimal GitHub API client, errors are logged and never raised"

    def __init__(
        self, token=None, dry_run=False, api_url=API_URL, timeout=HTTP_TIMEOUT
    ):
        self.token = load_token() if token is None else token
        self.dry_run = dry_run
        self.api_url = api_url
        self.timeout = timeout

    def _wrap(self, url):
        """return the URL to actually request.

        The GitHub API base URL is configurable (GITHUB_API_URL) so the
        tool can go through a proxy such as dci-github-proxy: the
        api.github.com URLs carried by the events are rewritten to that
        base. The credentials embedded in the URLs of the responses of
        such a proxy are stripped: the token travels in the
        Authorization header and never appears in the logs.
        """
        if not isinstance(url, str) or not url:
            return url
        if self.api_url != API_URL and url.startswith(API_URL):
            url = self.api_url + url[len(API_URL) :]
        parsed = urlparse(url)
        if "@" in parsed.netloc:
            url = urlunparse(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[1]))
        return url

    def _request(self, method, url, payload=None):
        "perform an API request and return (status code, decoded body)"
        url = self._wrap(url)
        if self.dry_run:
            print(f"+ {method} {url} {json.dumps(payload or {})}", file=sys.stderr)
            return 200, {}
        if not url:
            LOG.error("cannot %s an empty URL", method)
            return 0, {}
        if not self.token:
            LOG.error("%s %s: no GitHub token found", method, url)
            return 0, {}
        data = None
        if payload is not None:
            try:
                data = json.dumps(payload).encode("utf-8")
            except (TypeError, ValueError) as exc:
                LOG.error("%s %s: cannot serialize the payload: %s", method, url, exc)
                return 0, {}
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/vnd.github.v3+json")
        request.add_header("Authorization", f"token {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                return response.status, (json.loads(body) if body.strip() else {})
        except urllib.error.HTTPError as exc:
            LOG.error("%s %s: HTTP %s", method, url, exc.code)
            return exc.code, {}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            LOG.error("%s %s: %s", method, url, exc)
            return 0, {}

    def get_json(self, url):
        "return the decoded body of a GET request"
        _, payload = self._request("GET", url)
        return payload if isinstance(payload, dict) else {}

    def post_comment(self, comments_url, body):
        "comment on a pull request"
        return self._request("POST", comments_url, {"body": body})

    def set_status(self, pulls_url, state, description, context=STATUS_CONTEXT):
        "set the commit status of the head of a pull request"
        payload = {
            "state": state,
            "description": description,
            "context": context,
        }
        if self.dry_run:
            return self._request("POST", pulls_url, payload)
        data = self.get_json(pulls_url)
        statuses_url = data.get("statuses_url")
        if not statuses_url:
            LOG.error(
                "cannot set the status to %s: no statuses_url for %s",
                state,
                pulls_url,
            )
            return 0, {}
        return self._request("POST", statuses_url, payload)

    def get_pr_body(self, pulls_url):
        "return the description of a pull request"
        return self.get_json(pulls_url).get("body") or ""

    def get_pr_files(self, repo, number):
        "return the list of the files changed by a pull request"
        if not repo or not number:
            return ()
        url = f"{self.api_url}/repos/{repo}/pulls/{number}/files"
        payload = self._request("GET", url)[1]
        if not isinstance(payload, list):
            return ()
        return tuple(
            item.get("filename") or "" for item in payload if isinstance(item, dict)
        )

    def is_org_member(self, org, user):
        "return True if the user is a public member of the organization"
        status, _ = self._request("GET", f"{self.api_url}/orgs/{org}/members/{user}")
        return status == 204

    def is_collaborator(self, org, repo, user):
        "return True if the user is a collaborator of the repository"
        status, _ = self._request(
            "GET", f"{self.api_url}/repos/{org}/{repo}/collaborators/{user}"
        )
        return status == 204


class AuthResolver:
    "resolve whether a sender is allowed by an auth specification"

    def __init__(self, client, ttl=AUTH_CACHE_TTL):
        self.client = client
        self.ttl = ttl
        self.cache = {}

    def allowed(self, spec, org, repo, sender):
        "return True if the sender is allowed by the specification"
        if spec is None or not spec.active:
            return True
        if not sender:
            return False
        # The users check is static: the sender is compared to the
        # normalized logins of the specification without any GitHub API
        # call, so it is neither cached nor rate limited. It comes before
        # the cached checks so an allowlisted sender never triggers one.
        if _normalize_login(sender) in spec.users:
            return True
        # The collaborator check is repository specific, so the cache key
        # must contain the organization and the repository: two
        # repositories configured with the same specification must never
        # share the result of the check. The result is only valid for
        # self.ttl seconds: a membership revoked on GitHub must stop
        # being honored without restarting the service.
        key = (spec, org, repo, sender)
        now = time.monotonic()
        found = self.cache.get(key)
        if found is not None and now < found[0] + self.ttl:
            return found[1]
        if self.client.dry_run:
            LOG.info("dry-run: assuming %s is allowed", sender)
            result = True
        else:
            # A sender matching ANY of the checks of the specification is
            # authorized: collaborator of the repository of the event
            # when "collaborator" is set, collaborator of one of the
            # extra "repos", member of one of the "orgs", or one of the
            # explicitly allowed "users". The collaborator check of an
            # upstream repository the token has no push access to fails
            # closed, leaving the organization membership to decide.
            result = False
            if spec.collaborator and self.client.is_collaborator(org, repo, sender):
                result = True
            if not result:
                for full_name in spec.repos:
                    extra_org, extra_repo = full_name.split("/", 1)
                    if self.client.is_collaborator(extra_org, extra_repo, sender):
                        result = True
                        break
            if not result:
                for organization in spec.orgs:
                    if self.client.is_org_member(organization, sender):
                        result = True
                        break
        self.cache[key] = (now, result)
        return result


#
# Command execution
#


@dataclass
class CommandResult:
    "the result of a command"

    rc: int
    stdout: str = ""
    stderr: str = ""
    actions: tuple = ()
    timed_out: bool = False


BASH_PRELUDE = r"""# dci-github-stream prelude: record the actions to replay later
_dci_json_escape() {
    sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' <<< "${1:-}" \
        | sed -e ':a' -e 'N' -e '$!ba' -e 's/\n/\\n/g'
}

_dci_emit() {
    local kind="${1:-}"
    local msg="${2:-}"
    printf '{"action": "%s", "description": "%s"}\n' \
        "$kind" "$(_dci_json_escape "$msg")" >> "${DCI_GITHUB_STREAM_ACTIONS:?}"
}

send_pending_msg() {
    _dci_emit pending "${1:-}"
}

send_success_msg() {
    _dci_emit success "${1:-}"
}

send_comment() {
    _dci_emit comment "${1:-}"
}
"""


def read_actions(text):
    "decode the actions emitted by a command"
    actions = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            action = json.loads(line)
        except ValueError as exc:
            LOG.warning("ignoring malformed action %r: %s", line, exc)
            continue
        if not isinstance(action, dict) or "action" not in action:
            LOG.warning("ignoring action without an action key: %r", line)
            continue
        actions.append(action)
    return tuple(actions)


class CommandRunner:
    "run the commands of the configuration with bash"

    def __init__(self, timeout=DEFAULT_COMMAND_TIMEOUT, dry_run=False):
        self.timeout = timeout
        self.dry_run = dry_run

    def command(self, code, timeout=None):
        "run a command without anything on its standard input"
        return self._run(code, None, timeout)

    def command_pr_body(self, code, pr_body, timeout=None):
        "run a command with a string on its standard input"
        return self._run(code, pr_body, timeout)

    def _run(self, code, stdin, timeout):
        if self.dry_run:
            if stdin is not None:
                LOG.info("dry-run: would run command with data on stdin: %s", code)
            else:
                LOG.info("dry-run: would run command: %s", code)
            print(f"+ COMMAND {code}", file=sys.stderr)
            return CommandResult(rc=0, actions=())
        script = f"{BASH_PRELUDE}\n{code}\n"
        with tempfile.NamedTemporaryFile(
            mode="w+", prefix="dci-github-stream-", suffix=".jsonl"
        ) as actions_file:
            env = dict(os.environ)
            env[ACTIONS_ENV] = actions_file.name
            LOG.debug("running command: %s", code)
            try:
                proc = subprocess.run(
                    ["bash", "-e", "-c", script],
                    input=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    env=env,
                    timeout=timeout or self.timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                LOG.error("command timed out: %s", code)
                return CommandResult(rc=-1, timed_out=True)
            except OSError as exc:
                LOG.error("cannot run the command %r: %s", code, exc)
                return CommandResult(rc=-1, stderr=str(exc))
            actions_file.seek(0)
            actions = read_actions(actions_file.read())
        result = CommandResult(
            rc=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            actions=actions,
        )
        if result.rc != 0:
            LOG.warning(
                "command %r exited with %s: %s", code, result.rc, result.stderr.strip()
            )
        return result


#
# Rule engine
#


class _LazyPullRequest(dict):
    """copy of the pull request data of an event, fetching fields on demand.

    The body and the changed files are fetched from the GitHub API only
    when a matcher or a template references them, and only once per
    event: the fetched value stays in the copy.
    """

    def __init__(self, engine, data):
        super().__init__(data)
        self._engine = engine

    def __missing__(self, key):
        if self._engine.fill_pr_field(self, key):
            return dict.__getitem__(self, key)
        raise KeyError(key)


class LazyEvent(dict):
    """copy of a line of the event stream the engine works on.

    The engine always works on this copy: enriching it only adds keys
    to the copy, so the parsed event is never mutated.
    """


class Engine:
    "apply the configuration to the events"

    def __init__(self, config, client, runner, auth, hints=()):
        self.config = config
        self.client = client
        self.runner = runner
        self.auth = auth
        self.hints = tuple(hints)
        self._hints_pattern = None
        self._pattern_cache = {}
        self._event = None
        self._pr_event = None

    def process(self, event):
        "apply the rules of the configuration to an event"
        results = []
        event = LazyEvent(event)
        self._event = event
        self.ensure_pr_data(event)
        repo = self.find_repo(event)
        if repo is None:
            LOG.debug("no configuration for the repository '%s'", repo_parts(event)[0])
            return results
        if repo.skip:
            LOG.info("%s: ignored by the configuration", repo_parts(event)[0])
            return results
        skip_labels = set(repo.skip_labels)
        if skip_labels:
            labels = set(self.labels(event))
            if skip_labels.intersection(labels):
                LOG.info(
                    "%s#%s: ignored because of the label(s) %s",
                    repo_parts(event)[0],
                    pr_number(event),
                    ", ".join(sorted(skip_labels.intersection(labels))),
                )
                return results
        for rule in repo.rules:
            try:
                if not self.matches(rule, event):
                    continue
                if not self.authorized(rule, repo, event):
                    if event.get("event_name") == KIND_COMMENT:
                        # A refused comment is answered once, in refuse(),
                        # and nothing else is dispatched for the event.
                        return results
                    # An event refused by a rule-level auth is just a rule
                    # that does not apply: a later rule may still handle it.
                    continue
                results.extend(self.apply(rule, repo, event))
            except jinja2.TemplateError as exc:
                # A rule referencing a field the event does not carry is
                # skipped: the stream survives a rule written for another
                # kind of event.
                LOG.error(
                    "%s#%s: rule %s skipped: cannot render a template: %s",
                    repo_parts(event)[0],
                    pr_number(event),
                    rule.name,
                    _missing_variable(exc),
                )
                continue
            if not rule.continue_after:
                break
        return results

    def find_repo(self, event):
        """return the first repository block matching the event.

        The keys of the configuration are regular expressions matched
        against the whole <org>/<repo> name of the GitHub webhook, so
        that "dci-labs/grout" does not capture "dci-labs/grout-config".
        The events carrying no repository (the heartbeats, the dci.*
        events) are matched against their routing key instead, so a
        "dci\\..*" block selects the dci.* events.
        """
        repo_name = repo_parts(event)[0]
        if not repo_name:
            routing_key = event.get("event")
            if isinstance(routing_key, str):
                repo_name = routing_key
        for repo in self.config.repos:
            if repo.regex.fullmatch(repo_name):
                return repo
        return None

    def labels(self, event):
        "return the label names carried by the event"
        if event.get("event_name") == KIND_COMMENT:
            source = resolve_path(event, f"{PAYLOAD_PATH}.issue.labels")
        else:
            source = resolve_path(event, f"{PAYLOAD_PATH}.pull_request.labels")
            if not isinstance(source, list):
                source = resolve_path(event, f"{PAYLOAD_PATH}.issue.labels")
        if not isinstance(source, list):
            return ()
        return tuple(
            item.get("name") or "" for item in source if isinstance(item, dict)
        )

    @property
    def hints_pattern(self):
        "return the regular expression matching the handled test hints"
        if self._hints_pattern is None:
            self._hints_pattern = "(?:" + "|".join(self.hints) + r")(?:\+[^:\s]+)?"
        return self._hints_pattern

    def render(self, template, event):
        "render a template of the configuration against the event"
        return template.render(event=event, hints_pattern=self.hints_pattern)

    def pattern(self, source):
        "compile a regular expression, never matching when it is invalid"
        compiled = self._pattern_cache.get(source)
        if compiled is None:
            try:
                compiled = re.compile(source, re.IGNORECASE | re.MULTILINE)
            except re.error as exc:
                LOG.error("invalid regular expression '%s': %s", source, exc)
                compiled = _NEVER_MATCH
            self._pattern_cache[source] = compiled
        return compiled

    def matches(self, rule, event):
        "return True if all the conditions of the rule match the event"
        for condition in rule.match:
            if not self.condition_matches(condition, event):
                LOG.debug(
                    "%s#%s: rule %s not selected (%s)",
                    repo_parts(event)[0],
                    pr_number(event),
                    rule.name,
                    condition,
                )
                return False
        return True

    def condition_matches(self, condition, event):
        """evaluate one condition against the event.

        A missing path never matches, not even with != or !~. A list is
        matched element by element: == and =~ are true when one element
        satisfies the operator, != and !~ when none does.
        """
        value = resolve_path(event, condition.path)
        if value is _MISSING:
            return False
        rendered = self.render(condition.template, event)
        if isinstance(value, list):
            items = [_stringify(item) for item in value]
        else:
            items = [_stringify(value)]
        if condition.op in (MATCH_OP_EQ, MATCH_OP_RE):
            return any(self._satisfies(condition, item, rendered) for item in items)
        return not any(self._satisfies(condition, item, rendered) for item in items)

    def _satisfies(self, condition, item, rendered):
        "apply one operator to one resolved element"
        if condition.op in (MATCH_OP_EQ, MATCH_OP_NE):
            return item == rendered
        return self.pattern(rendered).search(item) is not None

    def ensure_pr_data(self, event):
        """make data.github.payload.pull_request.body and .files resolvable.

        For an issue_comment event, a synthetic pull_request is merged
        into the payload from issue.pull_request (url, html_url) and
        issue.number, so that the body and the changed files can be
        fetched on demand. For the other events carrying a pull request,
        the existing object is copied and enriched the same lazy way.
        The enriched payload is installed in copies of the levels of
        the envelope held by the event the engine owns: the parsed event
        is never mutated.
        """
        if self._pr_event is event:
            return
        self._pr_event = event
        payload = resolve_path(event, PAYLOAD_PATH)
        if not isinstance(payload, dict):
            return
        payload = dict(payload)
        if "pull_request" not in payload:
            if event.get("event_name") == KIND_COMMENT:
                issue = payload.get("issue")
                ref = issue.get("pull_request") if isinstance(issue, dict) else None
                if (
                    isinstance(ref, dict)
                    and isinstance(ref.get("url"), str)
                    and ref["url"]
                ):
                    pull_request = _LazyPullRequest(self, {})
                    pull_request["url"] = ref["url"]
                    if isinstance(ref.get("html_url"), str):
                        pull_request["html_url"] = ref["html_url"]
                    if isinstance(issue.get("number"), int):
                        pull_request["number"] = issue["number"]
                    payload["pull_request"] = pull_request
        else:
            pull_request = payload["pull_request"]
            if isinstance(pull_request, dict):
                payload["pull_request"] = _LazyPullRequest(self, pull_request)
        # install the enriched payload in copies of the envelope levels,
        # so the parsed event stays untouched
        data = dict(event["data"])
        github = dict(data["github"])
        github["payload"] = payload
        data["github"] = github
        event["data"] = data

    def fill_pr_field(self, pull_request, key):
        "fetch one field of the pull request of the current event, once"
        if key == "body" and "body" not in pull_request:
            url = pull_request.get("url")
            if isinstance(url, str) and url:
                pull_request["body"] = self.client.get_pr_body(url) or ""
                return True
        if key == "files" and "files" not in pull_request:
            number = pull_request.get("number")
            full_name = repo_parts(self._event or {})[0]
            if full_name and number:
                pull_request["files"] = list(
                    self.client.get_pr_files(full_name, number)
                )
                return True
        return False

    def authorized(self, rule, repo, event):
        """check the authorization of the sender for the rule.

        Every event inherits the repository and then the top-level auth
        when the rule does not define its own, so enabling the
        authorization anywhere filters every event kind, and an event
        carrying no sender login is denied. A rule can opt out and apply
        to every sender with an explicit empty auth (auth: {}).
        """
        spec = rule.auth or repo.auth or self.config.auth
        if spec is None or not spec.active:
            return True
        login = sender_login(event)
        full_name, org, name = repo_parts(event)
        if self.auth.allowed(spec, org, name, login):
            return True
        if event.get("event_name") != KIND_COMMENT:
            LOG.info(
                "%s#%s: %s unauthorized for rule %s",
                full_name,
                pr_number(event),
                login or "an unknown sender",
                rule.name,
            )
            return False
        self.refuse(rule, event, login)
        return False

    def refuse(self, rule, event, sender):
        "comment on the pull request to explain that the sender is not allowed"
        if sender:
            body = REFUSAL_FORMAT.format(sender=sender, command=rule.name)
        else:
            body = REFUSAL_NO_SENDER_FORMAT.format(command=rule.name)
        LOG.info(
            "%s#%s: refusing %s for %s",
            repo_parts(event)[0],
            pr_number(event),
            rule.name,
            sender or "an unknown sender",
        )
        self.client.post_comment(comments_url(event), body)

    def apply(self, rule, repo, event):
        "apply the action of a rule"
        results = [{"rule": rule.name, "index": rule.index, "action": rule.action}]
        if rule.action == ACTION_IGNORE:
            LOG.debug("%s: nothing to do", rule.name)
            return results
        comment = self.render(rule.comment, event) if rule.comment else None
        if rule.action == ACTION_COMMENT:
            self.client.post_comment(comments_url(event), comment or "")
            return results
        code = self.render(repo.commands[rule.command], event)
        stdin_text = self.render(rule.stdin, event) if rule.stdin else ""
        description = self.pending_description(rule, repo, event)
        if comment:
            self.client.post_comment(comments_url(event), comment)
        if stdin_text:
            result = self.runner.command_pr_body(code, stdin_text)
        else:
            result = self.runner.command(code)
        if not getattr(self.runner, "dry_run", False):
            for stream, output in (
                ("stdout", result.stdout),
                ("stderr", result.stderr),
            ):
                for line in output.splitlines():
                    LOG.info(
                        "%s#%s: command %s (%s) %s: %s",
                        repo_parts(event)[0],
                        pr_number(event),
                        rule.command,
                        rule.name,
                        stream,
                        line,
                    )
            LOG.info(
                "%s#%s: command %s (%s) exited with code %s",
                repo_parts(event)[0],
                pr_number(event),
                rule.command,
                rule.name,
                result.rc,
            )
        results.append(
            {
                "rule": rule.name,
                "index": rule.index,
                "action": "command",
                "rc": result.rc,
            }
        )
        emitted_success = self.replay(
            rule,
            event,
            result.actions,
            description,
            emit_statuses=repo.voting and result.rc == 0,
        )
        if repo.voting and result.rc == 0 and not emitted_success:
            if getattr(self.runner, "dry_run", False):
                # nothing was launched, so the pending status is only a
                # reported intention: posting it would leave a permanent
                # pending status on the pull request.
                results.append(
                    {
                        "rule": rule.name,
                        "index": rule.index,
                        "action": "status",
                        "state": STATE_PENDING,
                        "dry_run": True,
                    }
                )
            else:
                self.client.set_status(pulls_url(event), STATE_PENDING, description)
                results.append(
                    {
                        "rule": rule.name,
                        "index": rule.index,
                        "action": "status",
                        "state": STATE_PENDING,
                    }
                )
        return results

    def pending_description(self, rule, repo, event):
        "return the pending status description of a rule, expanded for the event"
        template = rule.pending_description or repo.pending_description
        return self.render(template, event) or DEFAULT_PENDING_DESCRIPTION

    def replay(self, rule, event, actions, description, emit_statuses=True):
        """send the actions recorded by a command, return True if one succeeded.

        The commit statuses are only posted when the command succeeded and
        when the repository is voting, so that a command failing after a
        send_pending_msg cannot leave a permanent pending status. The
        comments are always posted.
        """
        emitted_success = False
        status_url = pulls_url(event)
        comment_url = comments_url(event)
        for action in actions:
            kind = action.get("action")
            text = action.get("description") or ""
            if kind == "pending":
                if emit_statuses:
                    self.client.set_status(
                        status_url, STATE_PENDING, text or description
                    )
                else:
                    LOG.debug("not posting the pending status of %s", rule.name)
            elif kind == "success":
                emitted_success = True
                if emit_statuses:
                    self.client.set_status(
                        status_url, STATE_SUCCESS, text or SUCCESS_DESCRIPTION
                    )
                else:
                    LOG.debug("not posting the success status of %s", rule.name)
            elif kind == "comment":
                self.client.post_comment(comment_url, text)
            else:
                LOG.warning("ignoring the unknown action '%s' of %s", kind, rule.name)
        return emitted_success


#
# Main loop
#


def log_decision(event, results):
    """log one stable decision line per selected rule.

    A rule with continue: true can be followed by another matching rule,
    so an event may produce several lines. An event no rule selected is
    reported once with effect=none.
    """
    repo = repo_parts(event)[0] or "-"
    action = event_action(event) or "-"
    if not results:
        LOG.debug(
            "decision: repo=%s action=%s rule=- effect=%s rc=-",
            repo,
            action,
            EFFECT_NONE,
        )
        return
    grouped = {}
    for item in results:
        grouped.setdefault(item.get("index"), []).append(item)
    for index, items in grouped.items():
        effect = EFFECT_NONE
        rc = "-"
        for item in items:
            if item.get("action") in ACTIONS:
                effect = item["action"]
            elif item.get("action") == "command":
                rc = item.get("rc", "-")
        LOG.info(
            "decision: repo=%s action=%s rule=%s effect=%s rc=%s",
            repo,
            action,
            "-" if index is None else index,
            effect,
            rc,
        )


def process_stream(lines, config_path, client, runner, auth):
    "process a stream of events, never raising for a single event"
    for line_number, line in enumerate(lines, 1):
        LOG.debug("received stream line %s", line_number)
        try:
            event = parse_event(line)
            if event is None:
                continue
            LOG.debug(
                "%s#%s: processing %s event, action=%s",
                repo_parts(event)[0],
                pr_number(event),
                event.get("event_name") or "unknown",
                event_action(event) or "-",
            )
            config = load_config(config_path)
            engine = Engine(
                config,
                client,
                runner,
                auth,
                list_hints(
                    config.hint_command, dry_run=getattr(client, "dry_run", False)
                ),
            )
            results = engine.process(event)
        except ConfigError as exc:
            LOG.error("%s", exc)
            continue
        except Exception as exc:  # noqa: BLE001 - the stream must survive anything
            LOG.exception("error while processing an event: %s", exc)
            continue
        if results:
            log_decision(event, results)
        else:
            LOG.debug("%s#%s: no rule selected", repo_parts(event)[0], pr_number(event))
            log_decision(event, results)


def check_config(path):
    """load and validate the configuration file, return a process exit code.

    No token, no network access and no hint command are needed: the file
    is only parsed and validated, and the error is printed on the
    standard error when it is not valid.
    """
    try:
        config = load_config(path)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    rules = sum(len(repo.rules) for repo in config.repos)
    LOG.info(
        "%s: configuration is valid (%d repository pattern(s), %d rule(s))",
        config.path,
        len(config.repos),
        rules,
    )
    return 0


def main(argv=None):
    """main entry point"""
    if argv is None:
        argv = sys.argv
    parser = argparse.ArgumentParser(
        prog=os.path.basename(argv[0]),
        description="run DCI jobs from a stream of GitHub events",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--config",
        default=None,
        help=(
            "configuration file "
            f"(default: ${CONFIG_ENV}, then {DEFAULT_CONFIG_PATH})"
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log received events and rule selection decisions",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "print the intended GitHub API calls, commands and hint discovery "
            "instead of executing them"
        ),
    )
    parser.add_argument(
        "--log-file",
        default=None,
        metavar="PATH",
        help=(
            "append the decision/event log to a file with size-based rotation "
            "(journald/stdout stays the second sink)"
        ),
    )
    parser.add_argument(
        "--log-max-bytes",
        type=int,
        default=10485760,
        metavar="N",
        help="rotate --log-file when it grows past N bytes (default: 10485760)",
    )
    parser.add_argument(
        "--log-backups",
        type=int,
        default=3,
        metavar="N",
        help="number of rotated --log-file generations to keep (default: 3)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help=(
            "only load and validate the configuration file, then exit: "
            "0 when it is valid, 1 otherwise (no token, no network, no command)"
        ),
    )
    parser.add_argument(
        "infile",
        nargs="?",
        type=argparse.FileType("r"),
        default=sys.stdin,
        help="stream of GitHub events, one JSON object per line (default: STDIN)",
    )
    args = parser.parse_args(argv[1:])

    handlers = [logging.StreamHandler()]
    if args.log_file:
        # the writer owns the file: the handler rotates it on every write, so
        # a long-running instance never grows past --log-max-bytes
        log_path = pathlib.Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_path,
                maxBytes=args.log_max_bytes,
                backupCount=args.log_backups,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    if args.check_config:
        return check_config(args.config)
    # validate the configuration before connecting the stream: a broken
    # file must stop the tool instead of skipping every event
    try:
        load_config(args.config)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    client = GitHubClient(
        dry_run=args.dry_run, api_url=os.environ.get(API_URL_ENV) or API_URL
    )
    try:
        process_stream(
            args.infile,
            args.config,
            client,
            CommandRunner(dry_run=args.dry_run),
            AuthResolver(client),
        )
    except BaseException:
        # report uncaught errors through the logger so that the traceback
        # reaches the RotatingFileHandler(--log-file) instead of only the
        # interpreter's stderr, which the unit redirects to the same file
        LOG.exception("uncaught error while processing the stream")
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())

# github_stream.py ends here
