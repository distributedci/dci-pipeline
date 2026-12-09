#
# Copyright (C) 2023-2024 Red Hat, Inc.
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

"""
%(prog)s - Parse stdin for strings like:

Test<name>: <dci-pipeline args>
Test<name>+<attr>=<value>: <dci-pipeline args>

The optional +<attr>=<value> specification is appended to the pool given
with the -p option of the configured command, so that a single section
can book a pool with a requirement, for example:

Test<name>+installed=true: <dci-pipeline args>

According to the configuration in the file ~/.config/dci-pipeline/auto.conf
which is an ini file with sections like:

[<name>]
cmd = dci-pipeline-check @URL -p <dci-queue>

The command takes the URL of the change (GitHub PR or Gerrit change) as argument.

Example:

$ dci-pipeline-auto https://example.com/r/c/dci-openshift-agent/+/30337 <<< <description of the change>

will launch:

dci-pipeline-check https://example.com/r/c/dci-openshift-agent/+/30337 -p <dci-queue> <dci-pipeline args>

%(prog)s --list-sections only prints the section names of the
configuration file, one per line, and exits. It is meant to be consumed
by tools that need to know which Test<name>: strings are handled.
"""

import argparse
import configparser
import os.path
import re
import shlex
import subprocess
import sys

_TEST_PIPELINE_RE = re.compile(
    r"Test(?P<name>\w+)(?:\+(?P<spec>[^:\s]+))?:\s*(?P<args>.*)"
)

CONFIG_PATH = "~/.config/dci-pipeline/auto.conf"


def load_config(path=None):
    "load the config file"
    cfg = configparser.ConfigParser()
    cfg.read(os.path.expanduser(path or CONFIG_PATH))
    return cfg


def list_sections(config):
    "return the section names of the configuration"
    return config.sections()


def cleanup(args):
    "clean shell injection"
    return args.replace(";", "").replace("&", "").replace("|", "").strip()


def parse_description(description):
    """Extract lines like Test<name>: <dci-pipeline args>.

    Return a mapping keyed by (name, spec, args) where spec is the empty
    string when the hint carries no +<attr>=<value> specification. Two
    hints for the same section are kept apart when their specification or
    their arguments differ, so that both of them launch a job; an exactly
    duplicated line only launches one job.
    """
    ret = {}
    for line in description.splitlines():
        match = _TEST_PIPELINE_RE.match(line)
        if match:
            args = shlex.split(cleanup(match.group("args")))
            key = (
                match.group("name"),
                cleanup(match.group("spec") or ""),
                tuple(args),
            )
            ret[key] = args
    return ret


def apply_spec(cmd, spec):
    """append a hint specification to the -p pool of a command.

    Return the updated command, or None when the command has no -p
    option to carry the specification.
    """
    try:
        index = cmd.index("-p")
    except ValueError:
        return None
    if index + 1 >= len(cmd):
        return None
    cmd = list(cmd)
    cmd[index + 1] = f"{cmd[index + 1]}+{spec}"
    return cmd


def main(argv=sys.argv):
    """main"""
    parser = argparse.ArgumentParser(
        prog=os.path.basename(argv[0]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--list-sections",
        action="store_true",
        help="print the section names of the configuration file and exit",
    )
    parser.add_argument("url", nargs="?", help="URL of the change")
    parser.add_argument(
        "infile",
        nargs="?",
        type=argparse.FileType("r"),
        default=sys.stdin,
        help="STDIN",
    )
    args = parser.parse_args(argv[1:])

    if args.list_sections:
        for name in list_sections(load_config()):
            print(name)
        return 0

    if not args.url:
        parser.error("the following arguments are required: url")

    config = load_config()
    pipelines = parse_description(args.infile.read())
    nb = 0
    for (name, spec, _), pipeline_args in pipelines.items():
        if name in config and "cmd" in config[name]:
            cmd = (
                shlex.split(config[name]["cmd"].replace("@URL", args.url))
                + pipeline_args
            )
            if spec:
                spec_cmd = apply_spec(cmd, spec)
                if spec_cmd is None:
                    print(
                        f"warning: no '-p <pool>' option in the command for "
                        f"Test{name}+{spec}, skipping the hint",
                        file=sys.stderr,
                    )
                    continue
                cmd = spec_cmd
            print(
                f"+ {' '.join(cmd)}",
                file=sys.stderr,
            )
            # avoid shell injection by using shell=False
            subprocess.check_call(cmd, shell=False)
            nb += 1
    return 0 if nb else 1


if __name__ == "__main__":
    sys.exit(main())

# auto.py ends here
