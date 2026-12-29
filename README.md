# CI pipeline management for DCI jobs

## Installation

To install dci-pipeline on a RHEL 8 system, do the following as root:

```ShellSession
# dnf install -y https://packages.distributed-ci.io/dci-release.el8.noarch.rpm
# cat > /etc/yum.repos.d/ansible-runner.repo <<EOF
[ansible-runner]
name=Ansible Runner for EL 8 - $basearch
baseurl=https://releases.ansible.com/ansible-runner/rpm/epel-8-x86_64/
enabled=1
gpgcheck=1
gpgkey=https://releases.ansible.com/keys/RPM-GPG-KEY-ansible-release.pub
EOF
# dnf install -y dci-pipeline
```

### Folders and files location

Once `dci-pipeline` package is installed, the files and resources you can find in this repository will be placed in the following locations:

- `/etc/dci-pipeline` only contains an empty `pipeline.yml` file.
- `/etc/sysconfig` folder contains the content of `sysconfig` folder, which is `dci-pipeline` file.
- `/etc/bash_completion.d` contains a `dci-queue` file related to this tool, which comes from `dciqueue/dci-queue.bash_completion` file.
- `/usr/share/dci-pipeline` contains the following scripts from `tools` folder in this repo: `alert`, `common`, `dci-pipeline-helper`, `extract-dependencies`, `get-config-entry`, `loop_until_failure`, `loop_until_success`, `send_status`, `send_comment`, `test-runner` and `yaml2json`. If `podman` flavour is selected, then `<script>-podman` scripts are placed here too.
- `/usr/bin` folder holds scripts such as `dci-pipeline`, `dci-auto-launch`, `dci-pipeline-schedule`, `dci-pipeline-check`, `dci-queue`, `dci-agent-ctl`, `dci-rebuild-pipeline`, `dci-settings2pipeline`, `dci-diff-pipeline`, `dci-install-git-hooks` and `dci-install-github-stream-service`. If `podman` flavour is selected, then `<script>-podman` scripts are placed here too. Note that some of these scripts come from `tools` folder, and others are generated from folders like `dciagent`, `dcipipeline` or `dciqueue`, and their podman flavours are located in `container` folder.

Also, have in mind that:

- `dci-pipeline` user (with sudo permissions) and group are created. There's also a group for `dci-queue`.
- Files under `systemd` folder in this repo will be used to create the corresponding system service for `dci-pipeline`. The `systemd/dci-github-stream@.service` template is a systemd *user* unit: it is installed in `/usr/lib/systemd/user` and started by each user, never by the system manager. The `dci-install-github-stream-service` command manages the per-user instances.

## dci-pipeline command

The `dci-pipeline` command allows to execute multiple DCI jobs using
different credentials. Jobs are grouped by stage. Each stage must
complete successfully before the next stage is started. The jobs with
their stages are described in YAML files that are passed to the
`dci-pipeline` command line. For example:

```ShellSession
$ dci-pipeline dcipipeline/pipeline.yml
...
$ dci-pipeline dcipipeline/pipeline-retry.yml dcipipeline/cnf-pipeline.yml
...
```

Here is a pipeline example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp?tags:build:ga&name:4.14.1
      - plugin=1.1.1
```

Pipeline jobs can be split in multiple files to ease re-usability. To
do so the pipeline names must be identical in the 2 files and the
files must be loaded in order.

Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp?tags%3abuild%3aga&name:4.14.1
```

and the next file could be like that to have same result as the first
pipeline example:

```YAML
  - name: openshift-vanilla
    components:
      - plugin=1.1.1
```

### Select components with wildcards

This feature allows to select a component from one of its fields using wildcards. For example, to select using a prefix:

```YAML
  - name: openshift-vanilla
  components:
    - "repo?name:Microshift 4.14*"
```

### Schedule components by priority tags and age

this feature allows to select more precisely the components based on their tags and their age. Here is an example:

```YAML
  - name: openshift-vanilla
  components:
    - type: ocp
      priority_tags:
        - build:ga
        - build:rc
        - build:dev
        - build:nightly
      max_age: 1
```

- `type` the component type as usual
- `max_age` variable indicates the maximum age the component in term of days
- `priority_tags` this is the list of tags ordered by priority

### Changing settings from the command line

Any part in the pipeline files can be overridden on the command line
using the syntax `<job name>:<field>=<value>`. For example if you want
to change the playbook to use in the `openshift-vanilla` job from the
previous example, use:

```ShellSession
$ dci-pipeline openshift-vanilla:ansible_playbook=/tmp/myplaybook.yml ~/pipelines/ocp-vanilla-pipeline.yml
...
```

### Changing the name of the pipeline

To change the name of the pipeline, you can use the special setting
`@pipeline:name=<pipeline name>`. For example:

```ShellSession
$ dci-pipeline @pipeline:name=mypipeline mypipeline.yml
...
```

### Setting the id of the pipeline (advanced)

To set the id of the pipeline, you can use the special setting
`@pipeline:pipeline_id=<pipeline id>`. For example:

```ShellSession
$ dci-pipeline @pipeline:pipeline_id=$PIPELINE_ID mypipeline.yml
...
```

It can be useful if you want to reconnect an existing pipeline. You should also set the `previous_job_id` of your first job to be connected at the right job in the previous pipeline.

### Dynamic inventory (advanced)

If you need to create the inventory dynamically, you can use the `inventory_playbook` to generate the inventory. For example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    inventory_playbook: ~/config/inventory.yml
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    ansible_inventory: ~/inventories/agent.yml
    extra_vars:
      my_var: my_value
    topic: OCP-4.14
    components:
      - ocp
```

The `inventory_playbook` is called before the `ansible_playbook` without inventory so it can only be used to create the inventory file from the localhost. The `inventory_playbook` is called with the `extra_vars`, the `ansible_inventory` variable and, the DCI job information. Its output is visible in the DCI job output.

### Calling ansible-playbook sub commands (advanced)

If you need to call the `ansible-playbook` command in your own playbook, the tasks will be captured automatically by the DCI callback mechanism. If you need to get the `extra_vars` defined in the job definition or passed on the command line of `dci-pipeline`, you can use the `DCI_PLAYBOOK_ARGS` environment variable. Example:

```YAML
    - name: "Start VM and generate inventory"
      ansible.builtin.shell: |
        set -eux -o pipefail
        ansible-playbook $DCI_PLAYBOOK_ARGS {{ samples_dir }}/ocp_on_libvirt/libvirt_up.yml -i {{ inventory_dir }}
        ...
```

### Directory

`dci-pipeline` runs the jobs in their own workspace in
`/var/lib/dci-pipeline/<job name>/<job id>`. Various log files are
saved in this directory to ease debugging the DCI jobs.

### Reproducing a run

`dci-pipeline` attaches a `cmdline.txt` file (MIME type `text/plain`) to
every job it creates, as soon as the job is created. The file is thus
available while the job runs, and even for a job killed right after its
creation.

It holds the exact launch command line, with every argument
shell-quoted. Running it verbatim from the same working directory and
environment relaunches the same pipeline, with the same job
definitions, tags and settings:

```ShellSession
$ dcictl job-list-file 2441f3a5-aa97-45e9-8122-36dfc6f17d84
$ dcictl job-download-file 2441f3a5-aa97-45e9-8122-36dfc6f17d84 --file-id <cmdline-file-id> --target cmdline.txt
$ cat cmdline.txt
dci-pipeline ~/dci/pipelines/my-pipeline.yml 'job:key=a b'
$ dci-pipeline ~/dci/pipelines/my-pipeline.yml 'job:key=a b'
```

Secret redaction is **enabled by default**: the recorded command line is
redacted before the file is uploaded. Set `DCI_REDACT=0` (or `false`/`no`)
to disable it. The default patterns mask GitHub tokens, DCI
`remoteci/<uuid>` and `DCI.*` credentials, and the `auth` field of pull
secrets (JSON, YAML and escaped forms). To cover your own secret formats,
set `DCI_REDACT_PATTERNS` to a colon-separated list of regular
expressions, for example
`DCI_REDACT_PATTERNS='my_password=\S+:my_token=\w+'`; each match is
replaced by `***REDACTED***`. Note that this variable replaces the default
pattern set, so include any default patterns you still need. Values not
matched by a pattern are kept verbatim so the recorded line stays
replayable.

### Sharing information between jobs

The only way to share information between jobs is to use the
output/input mechanism. This mechanism allows a job to export a file
and have another job make use of this exported file.

For example, a first job will export a `kubeconfig` file:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
    outputs:
      kubecfg: "kubeconfig"
```

`dci-pipeline` will export a `job_info.outputs` dictionary with a
`kubecfg` key. Here is an example on how to use it in the
`dci-openshift-agent.yml` playbook specified in the example pipeline:

```YAML
- name: set outputs to be copied
  set_fact:
    outputs:
      kubecfg: "~/clusterconfigs/auth/kubeconfig"

- name: Copy outputs if defined
  delegate_to: "{{ groups['provisioner'][0] }}"
  fetch:
    src: "{{ outputs[item.key] }}"
    dest: "{{ item.value }}"
    flat: true
  with_dict: "{{ job_info.outputs }}"
  when: job_info.outputs is defined and job_info.outputs != None
```

Then to get the file of the `kubecfg` field from a previous job copied
into the job workspace and its path stored into the `kubeconfig_path`
variable, you have to define an `inputs` field and a `prev_stages`
field to specify the stages or names of the previous jobs to lookup for
a corresponding `outputs` like this:

```YAML
- name: example-cnf
  stage: workload
  prev_stages: [install]
  ansible_playbook: /usr/share/dci-openshift-app-agent/dci-openshift-app-agent.yml
  dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
  topic: OCP-4.14
  components: []
  inputs:
    kubecfg: kubeconfig_path
```

The path of the `kubecfg` file will be copied by `dci-pipeline` in
the `kubeconfig_path` variable that is passed to the playbook. Here is
an example on how to use it:

```YAML
- name: "Check if KUBECONFIG exists"
  stat:
    path: "{{ kubeconfig_path }}"
  register: kubeconfig

- name: "Fail if kubeconfig NOT found"
  fail:
    msg: "kubeconfig not found at {{ kubeconfig_path }}"
  when: kubeconfig.stat.exists == False
```

### Tagging and retrying

`dci-pipeline` can tag components on successful jobs by specifying a
`success_tag` in the job definition. Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
    success_tag: ocp-vanilla-4.14-ok
```

If you want the job to restart on failure to the last known good
components, you can specify `fallback_last_success` to lookup
components with these tags. This is useful to be sure to have a
successful job for a group even when a new delivery is broken to
continue testing the next layers in the pipeline. Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
      - cnf
    success_tag: ocp-vanilla-4.14-ok
    fallback_last_success:
      - ocp-vanilla-4.14-ok
      - ocp?build:ga
```

In this example, when a fallback happens, `dci-pipeline` looks up the `ocp-vanilla-4.14-ok` and `build:ga` tags for the `ocp` component and only the `ocp-vanilla-4.14-ok` tag for the `cnf` component.

### Passing environment variables

If you want to pass environment variables to the agent. Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    ansible_extravars:
      answer: 42
    ansible_envvars:
      ENVVAR_42: 42
      ENVVAR_43: 43
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
    success_tag: ocp-vanilla-4.14-ok
    fallback_last_success: ocp-vanilla-4.14-ok
```

### Instrument the pipeline with temporary directories

You can specify the meta value "/@tmpdir" that will be replaced
by an actual path of a temporary directory. Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    ansible_extravars:
      answer: 42
    ansible_envvars:
      ENVVAR_42: 42
      ENVVAR_43: 43
      MY_TMP_DIR: /@tmpdir
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
    success_tag: ocp-vanilla-4.14-ok
    fallback_last_success: ocp-vanilla-4.14-ok
```

This will create a new temporary directory before running the job, at the end of
the job the directory is removed.

### Special environment variables

`dci-pipeline` is setting the following environment variables to
enable the `junit` Ansible callback to work out of the box:

```YAML
  ansible_envvars:
      JUNIT_TEST_CASE_PREFIX: test_
      JUNIT_TASK_CLASS: yes
      JUNIT_OUTPUT_DIR: /@tmpdir
```

You can override them if you need.

### Using Ansible variable files

You can specify extra Ansible variable files using the
`ansible_extravars_files` key in your pipeline file. Example:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    ansible_extravars_files:
      - agents/openshift-vanilla/vars.yml
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
```

### Using a vault password file

By default, `dci-pipeline` uses the `DCI_API_SECRET` from the remoteCI
credentials to decrypt `!vault` encrypted values. If you need to use a
different vault password (for example when not using remoteCI
credentials), you can specify a `dci_vault_file` key pointing to a
plaintext file containing the vault password:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    dci_vault_file: ~/.config/dci-pipeline/vault-password.txt
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    topic: OCP-4.14
    components:
      - ocp
```

The file must contain a single line with the password used to encrypt
the vault values. This is the standard Ansible vault password file
format.

### Feeding variables from the command line

You can feed variables from the command line to the `dci-pipeline-schedule` and `dci-pipeline-check` commands that we explain below.

Variables set this way take the highest precedence and override those set in the pipeline definition files.

Each variable is set with a string of the format:

```<jobdef name>:<key>=<value>```

Where:

- **jobdef name:** is the name set in the pipeline stage definition.

- **key:** is the top name of the stage variable you are overriding. For instance: *topic* or *components*.

- **value:** is the value you want to set.

On the other hand, several formats are accepted for the value that will be handled differently:

- **`<jobdef name>:<key>=<value>`** just a literal text string. For instance, when defining the topic.

- **`<jobdef name>:<key>=<value1>,<value2>,...`** a command-separated list of values with no blank spaces between items is parsed as a string. To define a one element list, the value must be followed by a comma, even if there's not second element. For instance, when defining more than one variables file.

- **`<jobdef name>:<key>=<subkey>:<value>`** a value comprising two strings separated by a colon is parsed as a dictionary with a subkey and a value. If the subkey already exists in the pipeline manifest, it is overridden. If it does not exists, the subkey is added under the key, so any other subkey already existing is kept. For instance, when defining the components.

- **`<jobdef name>:<key>='{"json":"string"}'`** a value formatted as a json text string is parsed as such resulting in a composite object. In this case, surrounding the json string or the entire parameter with single quotes is mandatory or the shell interpreter may try to apply [brace expansion](https://www.gnu.org/software/bash/manual/html_node/Brace-Expansion.html), thus breaking the json formatting.

The following is a usage example:

```ShellSession
$ dci-pipeline-schedule ocp-vanilla workload \
    ocp-vanilla:topic=OCP-4.14 \
    workload:components=operator1,operator2 \
    workload:ansible_extravars=dci_tags:example \
    workload:ansible_extravars='{"user":"jdoe","password":"Pass123$"}'
...
```

A JSON value must be passed quoted on the command line, as in the last
line above. The shell removes the quotes before `dci-pipeline` sees the
argument, and the file attached to the job (see
[Reproducing a run](#reproducing-a-run)) quotes it again, so the
recorded command line stays reproducible as is.

### Previous Topic

In a multi-stage pipeline, you can inherit the `topic` from the
previous stage by using `use_previous_topic` in the
configuration of the job. Example:

```YAML
  - name: workload
    stage: workload
    ansible_playbook: /usr/share/dci-openshift-app-agent/dci-openshift-app-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE-installed"
    dci_credentials: ~/.config/dci-pipeline/dci_credentials.yml
    use_previous_topic: true
```

## dci-pipeline-schedule

`dci-pipeline-schedule` is a wrapper to call `dci-pipeline` without
specifying the paths for the pipeline files and the inventories. This
allows to have a more concise syntax.

For example, to do the equivalent of:

```ShellSession
$ dci-pipeline ~/pipelines/ocp-vanilla-pipeline.yml ~/pipelines/workload-pipeline.yml
...
```

Use:

```ShellSession
$ dci-pipeline-schedule ocp-vanilla workload
...
```

For this to work, you need to configure `PIPELINES_DIRS` in one these
files: `~/.config/dci-pipeline/config` or
`/etc/dci-pipeline/config`. Example:

```Shell
PIPELINES_DIRS=~/my-config-dir/pipelines
```

You can also specify multiple directories separated by colons (`:`),
similar to the PATH environment variable. The directories are searched
in order, and the first match wins, allowing earlier directories to
override later ones:

```Shell
PIPELINES_DIRS=~/base-pipelines:~/project-pipelines:~/custom-pipelines
```

Inventories are looked-up the same way using the `INVENTORIES_DIRS` variable.

You can also define the default `dci-queue` queue with the
`DEFAULT_QUEUE` variable. To schedule on a specific `dci-queue` pool,
use `-p` like this:

```ShellSession
$ dci-pipeline-schedule -p my-pool ocp-vanilla workload
...
```

## dci-pipeline-lint

The `dci-pipeline-lint` utility validates dci-pipeline job definition files
for common issues and best practices. It performs checks such as filename
format validation, stage name validation, topic presence, inventory path
validation, job name consistency with the pipeline filename, correct usage
of `dci_config_dirs` (plural, for dci-openshift-agent) vs `dci_config_dir`
(singular, for dci-openshift-app-agent), and more. Run it on your pipeline
files before committing:

```ShellSession
$ dci-pipeline-lint pipeline.yml
$ dci-pipeline-lint --format json pipeline1.yml pipeline2.yml
$ dci-pipeline-lint --format junit pipeline.yml > results.xml
$ dci-pipeline-lint --severity E pipeline.yml  # Show only errors
```

Notable checks:

- **Inventory paths** (`absolute-inventory`): warns when
  `ansible_inventory` uses an absolute filesystem path (`/...` or
  `~/...`). Prefer relative paths resolved via `INVENTORIES_DIRS` (see
  [Inventory Path Resolution](#inventory-path-resolution)). `@QUEUE` and
  `@RESOURCE` placeholders are allowed. Skipped when `inventory_playbook`
  is set.
- **Inventory mapping** (`inventory-mapping-mismatch`): warns when
  `ansible_inventory` does not match the expected pattern for the
  playbook (`@QUEUE/@RESOURCE` for openshift-agent,
  `@QUEUE/@RESOURCE-installed` for openshift-app-agent). Skipped when
  `inventory_playbook` is set.
- **Job names** (`job-name-mismatch`): warns when the job `name` does not
  match the pipeline filename. A version segment in the filename is
  ignored for matching (for example, job `acm-hub` matches
  `acm-hub-4.20-pipeline.yml`, and job `acm-hub-4.20` matches
  `acm-hub-4.20-pipeline.yml`).

The utility supports three output formats:
- **rpmlint** (default): Human-readable rpmlint-style format
- **json**: Structured JSON format with summary statistics
- **junit**: JUnit XML format for CI/CD integration

Exit code is 0 if no errors are found, 1 if errors are present.

See [PIPELINE_BEST_PRACTICES.md](PIPELINE_BEST_PRACTICES.md) for the
full list of checks, their severities, and how to fix each finding.

## dci-pipeline-check

To test a Github PR, with specific a pipeline you can use
`dci-pipeline-check` utility like that:

```ShellSession
$ dci-pipeline-check https://github.com/dci-labs/pipelines/pull/6 -p my-pool ocp-4.14-vanilla workload
```

If you use private GitHub repositories, you need to set the
`GITHUB_TOKEN` variable in your configuration file to get the details
using the GitHub API about the changes. Then you need either to set
the `GITHUB_SSH_ID` variable to download the pull request using `ssh` or the
`GITHUB_LOGIN` variable to use `https`. The ssh key needs to be
without password for the automation to work.

If your private GitHub repository is accessible via a reverse proxy,
you can set the `REV_PROXY_URL` variable in your configuration file.

For dci-pipeline-check to vote like a regular CI system on GitHub, set
the variable `GITHUB_VOTING_REPOS` to a regexp matching the
repositories you want to vote on in your configuratio file. Your GitHub
token needs the rights to vote for this to work. If you don't want to
have comments in Github, use the variable `GITHUB_NO_COMMENT_REPOS` as
a regexp for the projects where you don't want to receive comments.

Each PR dependency is updated on its own. A base repository matched by
`GITHUB_NO_URL_REPOS` (i.e. cases where we do not want to publish the DCI job
URL, but a custom message) gets the custom description and no job link. Its commit
status description is `DCI job <first 8 characters of the job id> - <STATUS> -
<detail>`. On success, `<detail>` is the entry of the
`GITHUB_SUCCESS_MESSAGE` associative array for that repository name, or
nothing when the entry is absent. On any other result, `<detail>` is
the job `status_reason`. When that field is empty, `<detail>` is the first
failed task in the job's `ansible.log` (`Failed at <task>`). The description
is cut at 140 characters, the limit of a GitHub commit status. Every other
repository in the same change keeps the standard status text and the job link.
Define both variables in the same configuration file as the other `GITHUB_*`
variables; for example:

```bash
GITHUB_NO_URL_REPOS="^my_repo$"
declare -A GITHUB_SUCCESS_MESSAGE
GITHUB_SUCCESS_MESSAGE["my_repo"]="my custom message"
```

If you use multiple Github accounts for different Github projects, you
can use the `~/.config/dci-pipeline/config.yaml` or
`/etc/dci-pipeline/config.yaml` files to define your specific
configuration. Example:

```YAML
https://github.com/org/proj:
    github_token: mytoken
    github_login: mylogin
    github_ssh_id: myid
    git_clone_options: myoption
```

It also works for a Gerrit review from <https://softwarefactory-project.io/r> :

```ShellSession
$ dci-pipeline-check 19837 -p my-pool ocp-4.14-vanilla workload
```

To vote on Gerrit reviews, you need to set the `GERRIT_SSH_ID` to
point to the ssh key name (key without password) and the
`GERRIT_SSH_LOGIN` variables.

`dci-pipeline-check` uses the same configuration files as `dci-pipeline-schedule`.

If no DCI job has been created by `dci-pipeline-check`, it stores its
working directory into `/tmp/test-runner-$DATE-$ID` to ease the debug
later.

### Testing on an existing OCP cluster

To test a change on the `dci-openshift-app-agent` without
re-installing an OCP cluster, you need to pass an extra parameter to
the `dci-pipeline-check` command pointng to the `KUBECONFIG` of the
OCP cluster like this:

```ShellSession
$ dci-pipeline-check 26269 /path/to/kubeconfig workload
```

This bypasses the queue mechanism and directly launches the
application pipelines on the OCP cluster.

### Dependencies between changes

Sometimes you also need multiple changes to be tested at the same
time. To do so, add a `Build-Depends` or `Depends-On` field pointing
to you GitHub PR or Gerrit review in your git commit or GitHub PR
description like this:

```Text
Build-Depends: https://github.com/dci-labs/pipelines/pull/1
Depends-On: https://softwarefactory-project.io/r/c/dci-jobs/+/29071
```

See this example: <https://softwarefactory-project.io/r/c/dci-pipeline/+/26189>

### dci-auto-launch

`dci-auto-launch` allows to automatically schedule pipelines based
on strings in the description of the pull request or gerrit review. It
is meant to be used on the stream of events from Github or Gerrit.

It relies on the configuration file `~/.config/dci-pipeline/auto.conf` in the following format:

```ini
[Lab]
cmd = dci-pipeline-check @URL -p pool

[Workload]
cmd = dci-queue schedule wrkld -- env QUEUE_TOKEN=@RESOURCE dci-pipeline-check @URL -p cluster /path/to/kubeconfig
```

And then you can use a string like that in the description of the change:

```Text
TestLab: ocp-vanilla
TestWorkload: workload
```

That will schedule the pipelines `ocp-vanilla` and `workload` like this:

```ShellSession
$ dci-pipeline-check <change URL> -p pool ocp-vanilla
$ dci-queue schedule wrkld -- env QUEUE_TOKEN=@RESOURCE dci-pipeline-check <change URL> -p cluster /path/to/kubeconfig workload
```

A hint can carry a pool specification using the `Test<name>+<attr>=<value>:`
syntax:

```Text
TestLab+installed=true: ocp-vanilla
```

The specification is appended to the pool given by the `-p` option of the
section command, so the example above runs:

```ShellSession
$ dci-pipeline-check <change URL> -p pool+installed=true ocp-vanilla
```

Two hints for the same section with different specifications both
launch a job. The section command must have a `-p <pool>` option to carry
the specification, otherwise the hint is skipped with a warning on
standard error. Only the booking receives the specification:
`dci-queue run` still takes a bare pool name, and the `DCI_QUEUE` and
`DCI_QUEUE_RES` variables keep the bare pool name.

### no-check and force-check

You can also specify a `Test-Hint:` field in the description of your
change. This will direct `dci-pipeline-check` to test in a specific way:

- `Test-Hint: no-check` do not run a check (useful in CI mode).
- `Test-Hint: force-check` run a check even if there is no code change (useful in CI mode).

## dci-github-stream

`dci-github-stream` consumes the events stream of the DCI control
server and applies the rules of a YAML configuration file to every
event. It is meant to run next to the stream, replacing a hand written
shell loop by a tested tool with a declarative configuration.

```ShellSession
$ dcictl --dci-config ~/.config/dci-pipeline/dci_credentials.yml events | dci-github-stream --config ~/.config/dci-pipeline/github-stream.yml
```

The tool reads one JSON object per line on its standard input, the
events of the stream being fully open to the rules: the event is the
line of the stream as is, with one reserved `event_name` key injected
(resolved from the `data.github.event` key of the GitHub webhooks and
from the `event` routing key of the other events). A GitHub webhook
lives under `data.github.payload`, so its fields are addressed with
paths like `data.github.payload.action` in the match conditions and
`event.data.github.payload.pull_request.html_url` in the templates. The
other events of the stream (the heartbeats, the `dci.*` events) expose
their routing key, their timestamp and their `data` object the same
way. An event no rule selects is simply ignored.
The configuration is reloaded for every event, so the rules can be
changed without restarting the tool, and a malformed event, an API
error or a configuration file broken after the start is logged without
stopping the stream. The configuration is validated once before the
stream is connected: an invalid file stops the tool with a non-zero
exit status.

The configuration file is `~/.config/dci-pipeline/github-stream.yml` by
default, a per-user file: several accounts on the same host can each run
their own instance with their own user systemd unit and their own
configuration. The precedence is `--config <file>`, then the
`GITHUB_STREAM_CONF` environment variable, then that default. Use
`--dry-run` to print the intended GitHub API calls, shell commands and
test hint discovery instead of executing them. The `--dry-run` mode does
not need a token nor a network access.

After each rule command finishes, its stdout, stderr and exit code are
logged at INFO level, with the repository, command name and rule name.
This includes successful commands and does not require `--verbose`.
Output is captured while the command runs and logged when it completes.

Use `--verbose` (or `-v`) to log every received stream line, unsupported
or unconfigured events, and the selector that rejects each rule. Event
bodies are not included in these selection messages. This also enables
existing debug logs, including commands that are executed.

`--dry-run` is a preview, not a validation: it performs no GitHub API
call, runs no shell command (the commands of the rules and the
`hint_command` are only logged and printed as `+ COMMAND ...` lines), and
therefore discovers no test hint, so rules whose conditions use
`hints_pattern` may not match the same way as in a real run. The
description and the changed files of the pull request are also unknown
(only the intended `+ GET` calls are printed), so the conditions on
`event.data.github.payload.pull_request.body` and
`event.data.github.payload.pull_request.files` match against
empty values. Authorization is assumed to succeed.
The pending status is not posted (nothing was launched), it is only
reported as an intended action in the results.

Use `--check-config` to load and validate the configuration file without
reading the stream: the command exits 0 on success, or prints the error
on the standard error and exits 1. It needs no GitHub token, makes no
network access and runs no hint command, so it is safe to call from an
installer or from a CI check.

Every handled event is summarised by one stable decision line per
selected rule, logged at INFO level:

```text
decision: repo=dci-labs/grout action=opened rule=0 effect=run rc=0
```

`rule` is the zero-based position of the rule in its repository block,
`effect` is `run`, `comment` or `ignore` (`none` when no rule matched),
and `rc` is the exit code of the command of a run rule (`-` when no
command ran). A rule with `continue: true` followed by another matching
rule produces one line per rule.

A complete commented example is available in
`examples/github-stream.yml.example`, together with two real life
configurations in `examples/github-stream-bos2.yml.example` and
`examples/github-stream-vcp.yml.example`. The examples are shipped with
a `.yml.example` suffix because they are `dci-github-stream`
configurations, not `dci-pipeline` job definitions: `dci-pipeline-lint`
must not validate them as pipelines. The environment file expected by
the user unit is illustrated by `examples/github-stream.env.example`.

### Run as a service

`dci-pipeline` ships the systemd user unit template
`/usr/lib/systemd/user/dci-github-stream@.service` and the
`dci-install-github-stream-service` installer. An instance is identified
by a name, `github` by default, and uses two per-user data files:

- `~/.config/dci-pipeline/<instance>-stream.yml`: the rules, written by
  hand, as described in this section.
- `~/.config/dci-pipeline/<instance>-stream`: the transport environment
  file, written by the installer. It carries
  `DCI_GITHUB_STREAM_SOURCE`, the command producing the stream (for
  example `mosquitto_sub -h mqtt.example.com -t github/webhooks`), and
  `DCI_GITHUB_STREAM_RULES`, the rules file selected with `--rules`. The
  transport value is evaluated by bash, so arguments, pipes and quoting
  work as in a shell. The GitHub token never goes in this file:
  `dci-github-stream` reads `GITHUB_TOKEN` from its environment or from
  the `GITHUB_TOKEN=` line of `~/.config/dci-pipeline/config`.

Install an instance, look at its state and remove it:

```ShellSession
$ dci-install-github-stream-service install --source 'mosquitto_sub -h mqtt.example.com -t github/webhooks'
$ dci-install-github-stream-service --dry-run install --source 'mosquitto_sub -h mqtt.example.com -t github/webhooks'
$ dci-install-github-stream-service status
$ dci-install-github-stream-service uninstall
```

Before evaluating `DCI_GITHUB_STREAM_SOURCE`, the unit sources
`~/.config/dci-pipeline/config` with `set -a` when that file is readable,
so the transport may reference variables such as `$MQTT_TOKEN` instead of
embedding the secret:

```ShellSession
$ dci-install-github-stream-service install --source 'mosquitto_sub -h mqtt.example.com -p 1883 -t github/webhooks -u "$MQTT_TOKEN"'
```

`status` and `status --json` print the transport command as written,
never its expanded value, so the secret stays out of the journal and the
terminal. Keep the central configuration file private:

```ShellSession
$ chmod 600 ~/.config/dci-pipeline/config
```

`install` validates the rules with `dci-github-stream --check-config`
before writing anything or calling systemd, refuses to run when the unit
template is missing (that is, when the installed `dci-pipeline` is older
than 0.19.0), writes the environment file byte for byte with mode 0600
(nothing is rewritten when the transport and the rules path did not
change), reloads the user manager, enables the unit and starts it only
when it is not already running. `--rules` (or its `--config` alias) is
not only validated: its path is recorded as `DCI_GITHUB_STREAM_RULES` in
the environment file and the unit passes it to `dci-github-stream`, so
`--check-config` validates exactly the file the running service uses.
When the environment file has no `DCI_GITHUB_STREAM_RULES` line, the unit
falls back to `~/.config/dci-pipeline/<instance>-stream.yml`, which keeps
the older environment files working. The installer never uses `sudo` and
never restarts a running unit unless `--restart` is given. After a
`start`/`restart` it polls the unit for up to about 20 seconds (longer
than the 10 s restart delay) and requires it to be active for a few
consecutive polls, because a dying unit is briefly active while it boots. A
unit that is not active when the window ends (including one still
`activating (auto-restart)` because it keeps dying) makes `install` fail
with the `logs` and `journalctl` commands to run, instead of reporting a
success.

Every sub-command accepts the global `--dry-run` option: it prints the
planned actions (environment file path, transport and rules path, unit
template path, the `systemctl --user daemon-reload`, `enable` and `start`
commands, and the linger state) but writes no file and runs no
`systemctl`/`loginctl` command. The `--check-config` validation still
runs, so a broken rules file makes `--dry-run` fail with a non-zero exit
status and the same message as a real install.

A user service stops at logout unless its user has linger enabled. Pass
`--linger` to `install` to try enabling it; when linger stays disabled
the installer exits non-zero after printing the status and the exact
command to run:

```ShellSession
$ sudo loginctl enable-linger <user>
```

Without linger the service does not survive a logout nor a reboot.

`systemctl --user enable` only creates the symlink
`~/.config/systemd/user/default.target.wants/dci-github-stream@<instance>.service`
to the template shipped by the package: no unit file is copied, so
upgrading the package upgrades the unit of every instance. `status
--json` prints exactly one JSON object (unit state, enablement, linger,
rules and environment file paths, log file, transport, last log line)
and exits non-zero when the unit is not active or linger is off.
`uninstall` disables and stops the unit but keeps both data files.

`dci-github-stream` writes the application log records to a file owned by
the user running the service and that file is the one to read: on systemd
239 (EL8) the user journal lives in volatile storage under
`/run/log/journal`, which only root can read, so `journalctl --user -u
dci-github-stream@<instance>` returns nothing for the owning user. `logs`
prints the tail of `~/.local/state/log/dci-github-stream/<instance>.log`:

```ShellSession
$ dci-install-github-stream-service logs -f
decision: repo=dci-labs/grout action=opened rule=0 effect=run rc=0
```

`logs --lines N` prints the last N lines (20 by default) without
following, reading only the tail of the file. `dci-github-stream` owns
and rotates that file itself (`--log-file` plus a
`logging.handlers.RotatingFileHandler`): past 10 MB it renames it to
`<instance>.log.1` and keeps three generations, so a long-running
instance never grows without bound. `.1`/`.2`/`.3` are written while the
service runs, without a restart. The transport's own standard error is
appended to the same file (`2>>`), so a transport crash message is kept
too. That descriptor is opened by the shell before the application starts
and keeps the pre-rotation inode, so after a rotation the transport's
standard error does not follow the active file: it walks through
`<instance>.log.1`, then `.2`, then `.3` across successive rotations and
is discarded on the fourth, while the application's own records always
stay in the active `<instance>.log`. `status` and `logs` only fall back to
`.1`, so a transport line that already moved to a later generation is only
visible in the file itself. `logs` and `logs --follow` survive a rotation:
`tail -F` re-opens the file by name, and when the active file is missing
or empty (right after a rotation) `logs` without `--follow` reads the
first generation.

journald stays a second sink: the application's logging `StreamHandler`
writes to standard error, and journald captures both streams, kept tagged
by `SyslogIdentifier=`. On
systemd 239, splitting the journal by user requires persistent storage
(`Storage=persistent` in `journald.conf`) and root rights, so reading the
second copy means:

```ShellSession
$ sudo journalctl -t dci-github-stream-<instance> -f
```

To roll back to a hand written loop, disable the unit (or run
`dci-install-github-stream-service uninstall`) and pipe the stream
yourself: `dci-github-stream --config
~/.config/dci-pipeline/github-stream.yml` accepts the same rules file, so
the legacy `github-stream` launcher of a site configuration keeps working
unchanged.

### Configuration file

```YAML
---
auth:
  orgs:
    - dci-labs
    - distributedci

commands:
  # dci-auto-launch parses the description of the pull request from its
  # stdin: a rule running it must set a stdin template, otherwise no job
  # is launched.
  launch: dci-auto-launch {{ event.data.github.payload.pull_request.html_url }}
  no-check: |
    send_pending_msg "waiting for a DCI job"
    send_success_msg "SUCCESS"
    send_comment "no check (not a code change)"

repos:
  "dci-labs/pipelines":
    voting: true
    auth:
      orgs:
        - dci-labs
    commands:
      check: dci-pipeline-check {{ event.data.github.payload.pull_request.html_url }} -p my-pool
    rules:
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\s*/dci-rerun'
        action: run
        command: launch
        stdin: "{{ event.data.github.payload.pull_request.body }}"
      - name: no-check
        match:
          - 'data.github.payload.action =~ ^(opened|synchronize|reopened)$'
          - 'data.github.payload.pull_request.body =~ (?i)^\s*Test-Hints?:\s*no-check'
        action: run
        command: no-check
```

Top level keys:

- `auth`: default authorization of the senders (see below).
- `commands`: named shell scripts referenced by the rules. A command
  runs with `bash`, its value is a Jinja template expanded with the
  event, and the `send_pending_msg`, `send_success_msg` and
  `send_comment` helpers record the actions to perform once the command
  completed. `dci-auto-launch` parses the description of the pull
  request from its stdin — a rule running it must set a `stdin`
  template, otherwise no job is launched. `dci-pipeline-check` does not
  read stdin and must not be given it.
- `hint_command`: command returning the handled test hint names, used by
  the `hints_pattern` template variable (default:
  `dci-auto-launch --list-sections`).
- `repos`: the repositories handled by the tool.

Keys of a repository:

- the key itself is a regular expression matched against the *whole*
  `<org>/<repo>` name (`re.fullmatch` semantics), so `dci-labs/grout`
  does not capture `dci-labs/grout-config`: use `(dci-labs|distributedci)/.*`
  or `.*grout.*` when a pattern must match more than one name;
  the repositories are evaluated in the order of the file and the first
  match wins, so the catch-all entries must come last;
- `skip`: ignore every event of the repository;
- `skip_labels`: ignore the pull requests carrying one of these labels;
- `voting`: post the `DCI / DCI Job` commit statuses (default: `true`);
- `auth`: authorization of the senders of the events of the repository,
  overriding the top level one;
- `pending_description`: description of the pending status;
- `commands`: commands of the repository, merged with the top level ones;
- `rules`: the rules of the repository.

Keys of a rule:

- `name`: name of the rule, quoted in the refusal comments;
- `action`: `run` (run a command), `comment` (post a comment) or `ignore`
  (do nothing);
- `command`: name of the command to run; `stdin`: optional Jinja
  template rendered with the event and given to the command on its
  standard input, `{{ event.data.github.payload.pull_request.body }}` to give the
  description of the pull request to the command. A rule running
  `dci-auto-launch`, which parses the description of the pull request
  from its stdin, must set it: without it, no job is launched. A rule
  whose `stdin` template is absent or renders to an empty string runs
  its command without anything on its standard input;
- `comment`: Jinja template of the comment to post, before running the
  command for the `run` action;
- `continue`: keep evaluating the next rules when the rule matched
  (default: `false`);
- `auth`: authorization of the senders of the events matched by the
  rule, which the rule inherits from the repository and then from the
  top level `auth` unless it defines its own. An explicit empty
  `auth: {}` opts out: the rule then applies to every sender, including
  the events carrying no login;
- `match`: optional list of conditions, all of them must match (see
  below). A rule without `match` applies to every event of the
  repository;
- `pending_description`: Jinja template of the description of the
  pending status.

### Match conditions

A condition is a `'<path> <op> <value>'` string: the path is a dot
separated path into the raw payload of the event (for example
`comment.body`, `pull_request.base.ref`, `sender.login`,
`repository.full_name`), the operator is one of `==` (equal), `!=`
(different), `=~` (regular expression) and `!~` (negated regular
expression), and the value is a Jinja template. One pair of surrounding
quotes around the value is removed, so `'data.github.payload.action == "created"'` and
`'data.github.payload.action == created'` are the same condition.

```YAML
      - name: dci-rerun
        match:
          - 'data.github.payload.action == created'
          - 'data.github.payload.comment.body =~ (?i)^\s*/dci-rerun'
          - 'data.github.payload.sender.login !~ ^dependabot$'
```

The resolved value is compared through its string form: booleans,
numbers and null use their JSON form (`true`, `42`, `null`), so
`'data.github.payload.pull_request.merged == true'` works. A path that does not exist in
the payload never matches, not even with `!=` or `!~`. When the
resolved value is a list (`pull_request.files`, `pull_request.labels`,
...), `==` and `=~` are true when ANY element satisfies the operator,
and `!=`/`!~` when NO element does.

The regular expressions are searched, not anchored, and are case
insensitive by default. Use `(?i)` and `(?-i)` to change the case
sensitivity, and `^`/`$` to anchor them. The repository keys are the
exception: they must match the whole `<org>/<repo>` name.

A rule selecting comment events should gate on `'data.github.payload.action == created'`:
without it, editing or deleting a comment would relaunch the job, since
every action of every event kind now flows through the tool.

### Event model and pull request enrichment

The conditions and the templates see the event as it came from the
stream, with one reserved `event_name` key injected (lowercased,
resolved from the `data.github.event` key of the GitHub webhooks and
from the `event` routing key of the other events, empty when the event
carries no name). The tool does not normalize or filter the events: a
rule selects what it applies to with its conditions, and every field
of the stream is addressable, the GitHub webhooks living under
`data.github.payload`.

Two kinds of comment events deserve attention:

- a PR review comment event (`pull_request_review_comment`) carries a
  `comment` and a `pull_request` object but no `issue` object, so it is
  not handled as an `issue_comment` event; a rule matching on
  `data.github.payload.comment.body` (a `recheck` rule, for example)
  also selects it, and it is authorized like any other non-comment
  event: the inherited `auth` applies and a refusal stays silent. Gate
  such a rule on `'event_name == issue_comment'` (or on the presence of
  `data.github.payload.issue.pull_request.url`) when it must only apply
  to comments on a pull request;
- a comment on a plain issue carries `issue` and `comment` objects and
  no `issue.pull_request`, so it is handled as an `issue_comment`
  event: a matched rule with an inherited `auth` can post an
  `unauthorized` comment on the issue, where the legacy tool stayed
  silent on it.

The description and the changed files of the pull request are lazily
enriched so that
`event.data.github.payload.pull_request.body` and
`event.data.github.payload.pull_request.files` are uniform across the
event kinds: for an `issue_comment` event, a synthetic `pull_request`
is merged into the payload from `issue.pull_request` (url, html_url)
and `issue.number`, and the body and the files are fetched from the
GitHub API the first time a condition or a template references them,
once per event. For the events that already carry a `pull_request`
object (pull_request events, review comments, ...), the existing body
is used as is and only the files are fetched on demand. The parsed
event read from the stream is never mutated. In `--dry-run` mode the
fetches are only printed, the body and the files resolve to empty
values.

### Rule order

For an event, the tool finds the first repository block matching the
`<org>/<repo>` name of the GitHub webhook, or matching the `event`
routing key of the events carrying no repository (the heartbeats, the
`dci.*` events), so a `"dci\\..*"` block selects the `dci.*` events. It
then checks the `skip` flag and its `skip_labels`, and evaluates the
rules in order. The first rule whose conditions match is applied and
the evaluation stops, unless the rule sets `continue: true`.

### Authorization

A rule that runs a command or posts a comment can require the sender to
pass any of the checks of an `auth` specification: collaborator of the
repository of the event (on by default, `auth.collaborator: false`
disables it), collaborator of extra repositories (`auth.repos`, a list
of `<org>/<repo>` names), member of an organization (`auth.orgs`), or
one of the explicitly allowed accounts (`auth.users`, a list of GitHub
logins, typically bot accounts like `coderabbitai[bot]`). Any
non-empty specification checks the collaborators of the repository
of the event unless asked not to, so listing the organizations is all
it takes to combine the repository and the organization checks:

```YAML
auth:
  orgs:
    - dci-labs
    - distributedci
```

The `auth.users` check is the simplest one: the login of the sender is
compared to the entries of the list without calling the GitHub API, so
it is neither cached nor rate limited and it always decides, even when
the token has no access to the repository at all. It is independent of
`collaborator: false` and combines with the other checks in any-match
fashion:

```YAML
auth:
  orgs:
    - dci-labs
  users:
    - coderabbitai[bot]
```

The logins of the `users` list and the login of the sender are
normalized before being compared: a leading `@` (a mention), a
trailing `[bot]` (a bot account) and the case are ignored, so
`@CodeRabbitAI[bot]`, `coderabbitai` and `CodeRabbitAI` all name the
same account.

The collaborator check is the strongest one: it sees the private
members of the owning organization (they get an access to every
repository through its default permissions), the members of its teams
and the outside collaborators of the repository, where the organization
membership check only sees the public members of the configured
organizations. It however requires the token to have push access to the
repository being checked: on a repository owned by an upstream project
where the token only has pull access the check fails closed and the
organization membership decides, so keep both keys in the
specifications covering such repositories.

The `auth` specification of a rule is inherited from the repository and
then from the top level `auth` when the rule does not define its own,
**for every event kind**: enabling the authorization on a repository or
at the top level filters the pull request events too, not only the
comments. An event carrying no sender login is denied by an active
specification, and a rule can opt out with an explicit empty `auth: {}`,
which lets every sender through.

The authorization is resolved with the GitHub API and cached for one
hour; the cache is keyed on the repository and on the sender, so a
collaborator of one repository is never trusted on another one sharing
the same `auth` block, and a membership revoked on GitHub stops being
honored when the cache entry expires. The `users` check alone bypasses
this machinery: it is a static comparison, so it never expires and
never hits the API.

When the sender of a comment on a pull request is not allowed, a single
comment is posted (`<sender> unauthorized to call <rule name>`) and
nothing else is dispatched for the event, not even a later rule. Use an
`'data.github.payload.action == created'` condition to keep an edited or deleted comment
from dispatching anything.

The other events are refused silently: an event that is not an
`issue_comment` denied by the `auth` is treated as a rule that does not
apply — nothing is posted, no status is set, and the next rule is
evaluated. Note that a catch-all rule without its own `auth` inherits
the repository and top level `auth` like any other rule; only an
explicit `auth: {}` makes it really public.

### Commit statuses

In a voting repository, the tool posts a `pending` status with the
`waiting for a DCI job` description once a rule ran a command
successfully and did not report a success itself: a check is pending
until the DCI job reports its result. The commands can change this with
the `send_pending_msg` and `send_success_msg` helpers, which record the
statuses in the order they are called:

```bash
send_pending_msg "waiting for a DCI job"
send_success_msg "SUCCESS"
send_comment "no check (not a code change)"
```

Nothing is posted when the command failed or when the repository is not
voting: in both cases the commit statuses recorded by the command are
skipped, so a failing command cannot leave a permanent `pending` status
behind. The comments recorded by the command are still posted.

### Jinja templates

The commands, the comments, the pending descriptions, the standard
inputs and the match values are Jinja templates expanded with the
event. Two variables are available:

- `event`: the event as it came from the stream, with the reserved
  `event_name` key and the lazily enriched
  `event.data.github.payload.pull_request.body` and
  `event.data.github.payload.pull_request.files` (see the event model
  above), for example
  `{{ event.data.github.payload.pull_request.html_url }}`,
  `{{ event.data.github.payload.repository.full_name }}`,
  `{{ event.data.github.payload.pull_request.head.sha }}` or
  `{{ event.data.github.payload.sender.login }}`;
- `hints_pattern`: a regular expression fragment matching one of the
  test hint names returned by `hint_command`, optionally followed by a
  `+<attr>=<value>` specification, for use inside a regular expression
  condition: `'data.github.payload.pull_request.body =~ ^Test({{ hints_pattern }}):'`.

One filter is available: `shquote` (shlex.quote), to quote a value that
can contain shell metacharacters in a command — a git branch name can
contain `$`, backticks or parentheses:

```YAML
commands:
  check: dci-pipeline-check -b {{ event.data.github.payload.pull_request.head.ref | shquote }}
```

A JSON null renders as an empty string. `@QUEUE` and `@RESOURCE` are
not Jinja syntax: they are left untouched for `dci-queue` and
`dci-pipeline-check`, and so is any other plain text such as
`quay.io/x/y@sha256:...` or `ci@redhat.com`.

The templates are compiled and validated when the configuration is
loaded: a syntax error, or a reference to a variable other than `event`
and `hints_pattern`, stops the tool before the stream is connected
(`--check-config` reports it too). At event time, a template
referencing a field the event does not carry (for example
`event.data.github.payload.pull_request.html_url` on an event without a
pull request) raises a render error: the rule is skipped with an error
log and the stream survives.

The GitHub token is read from the `GITHUB_TOKEN` environment variable,
or from the `GITHUB_TOKEN=` entry of `~/.config/dci-pipeline/config`.

### Going through dci-github-proxy

The GitHub API is reached directly at `https://api.github.com` unless
the `GITHUB_API_URL` environment variable points at another base URL,
for going through
[dci-github-proxy](https://github.com/distributedci/dci-github-proxy):
the `api.github.com` URLs carried by the events are rewritten to that
base, and the credentials that the proxy embeds in the URLs of its
responses are stripped (the token travels in the `Authorization`
header, so it never appears in the logs).

```ShellSession
$ GITHUB_API_URL=http://192.168.12.77:8080/github dci-github-stream --config ~/.config/dci-pipeline/github-stream.yml
```

With the proxy, the token is the base64 of the DCI credentials
(`<remoteci_id>:<api_secret>`), which the proxy translates into the
GitHub PAT of the authorized teams:

```ShellSession
$ echo "GITHUB_TOKEN=$(printf '%s' "<remoteci_id>:<api_secret>" | base64 -w0)" >> ~/.config/dci-pipeline/config
```

The organization membership checks used by the authorization need the
proxy to attach its PAT to the `orgs/...` API paths and the PAT account
to be a member of the organization. The check only sees the public
members of the organization: make the accounts of the authorized teams
publicize their membership, or rely on the collaborator check (on by
default), which sees the private members as well but needs the PAT to
have push access to the repository being checked.

## Link between dci-pipeline and dci-queue: @QUEUE and @RESOURCE

`dci-pipeline-schedule` and `dci-pipeline-check` are the links between `dci-queue` and `dci-pipeline`. These utilities are substituting the strings `@QUEUE` and `@RESOURCE` coming from `dci-queue` in the inventory path, the configuration, and the ansible_extravars of the `dci-pipeline` job definitions. Example:

```YAML
  - name: workload
    stage: workload
    ansible_playbook: /usr/share/dci-openshift-app-agent/dci-openshift-app-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE-installed"
    configuration: "@QUEUE"
    ansible_extravars:
      custom_config: /path/to/config/for/@QUEUE/@RESOURCE-config.yml
    ...
```

### Inventory Path Resolution

To enable reusability of pipeline files across different lab environments,
you can use relative inventory paths that will be resolved via the
`INVENTORIES_DIRS` configuration variable.

**Configuration:**

```Shell
# ~/.config/dci-pipeline/config or /etc/dci-pipeline/config
INVENTORIES_DIRS=~/shared-inventories:~/lab-specific-inventories
```

**Pipeline files with relative inventory paths:**

`dci-pipeline-lint` warns when `ansible_inventory` uses an absolute
filesystem path. Use relative paths instead.

For `openshift-agent` jobs, use the pattern `@QUEUE/@RESOURCE`:

```YAML
  - name: openshift-vanilla
    stage: install
    ansible_playbook: /usr/share/dci-openshift-agent/dci-openshift-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE"
    topic: OCP-4.18
    components:
      - ocp
```

For `openshift-app-agent` jobs, use the pattern `@QUEUE/@RESOURCE-installed`:

```YAML
  - name: example-cnf
    stage: workload
    ansible_playbook: /usr/share/dci-openshift-app-agent/dci-openshift-app-agent.yml
    ansible_inventory: "@QUEUE/@RESOURCE-installed"
    use_previous_topic: true
    components:
      - nfv-example-cnf-index
```

**Resolution behavior:**

- **Absolute paths** (starting with `/`): Used as-is, no resolution attempted (backward compatible)
- **Relative paths**: Resolved by prepending the first directory from `INVENTORIES_DIRS`
  - Example: `@QUEUE/@RESOURCE` → `<INVENTORIES_DIRS>/@QUEUE/@RESOURCE`
  - After resolution, `@QUEUE` and `@RESOURCE` are substituted as usual

This allows sharing pipeline files across git repositories while keeping
inventory files lab-specific.

`dci-pipeline-schedule` and `dci-pipeline-check` are also managing the `topic` of jobs if there are only `dci-openshift-app-agent` job definitions without any `dci-openshift-agent` job definitions in the pipeline. To do so they rely on the running cluster defined by the `KUBECONFIG` environment variable or the ansible variable `kubeconfig_path` defined either in the job definition or in the inventory (`all.vars.kubeconfig_path`). Then they deduce the topic of the job from the OpenShift version of the cluster.

## dci-agent-ctl

`dci-agent-ctl` is thin layer on top of `dci-pipeline` to consume regular
agent settings transparently.

```ShellSession
$ dci-agent-ctl /etc/dci-openshift-agent/settings.yml /etc/dci-openshift-app-agent/settings.yml
```

will translate the settings in `/etc/dci-openshift-agent/settings.yml`
and `/etc/dci-openshift-app-agent/settings.yml` into pipelines and
call `dci-pipeline` on them.

to be compatible with `dci-agent-ctl`, `setting.yml` files must have the
following fields:

```YAML
dci_name: "<job-name-no-space>"
dci_agent: openshift
```

`dci_agent` is the name of the agent: `rhel`, `openstack`, `openshift`
or `openshift-app`.

By default, the DCI credentials will be taken from the same location
as the `settings.yml` file in a YAML file called
`dci_credentials.yml`. The format must be following:

```YAML
  DCI_CLIENT_ID: <remote ci id>
  DCI_API_SECRET: <remote ci secret>
  DCI_CS_URL: https://api.distributed-ci.io/
```

The path to this file can be overridden in the `settings.yml` files like:

```YAML
dci_name: "<job-name-no-space>"
dci_agent: openshift
dci_credentials: "/etc/dci/dci_credentials.yml"
```

### dci-settings2pipeline

To use the parsing capabilities of `dci-agent-ctl` and just output the
pipeline file without executing `dci-pipeline`, use
`dci-settings2pipeline` like this:

```ShellSession
$ dci-settings2pipeline /etc/dci-openshift-agent/settings.yml /etc/dci-openshift-app-agent/settings.yml /tmp/pipelines.yml
```

## dci-queue command

The `dci-queue` command allows to execute commands consuming resources
from pools. These pools are specific to the user executing the
commands.

Create a pool named `8nodes`:

```ShellSession
$ dci-queue add-pool 8nodes
```

Add resources `cluster4` and `cluster6` into the `8nodes` pool:

```ShellSession
$ dci-queue add-resource 8nodes cluster4
$ dci-queue add-resource 8nodes cluster6
```

To make resources in one pool depend on a resource in another pool, add them
after the parent cluster is ready:

```ShellSession
$ dci-queue add-resource hub hub1
$ dci-queue add-resource spoke spoke1 --parent hub/hub1
$ dci-queue add-resource spoke spoke2 --parent hub/hub1
```

Booking `hub1` for a regular job leaves `spoke1` and `spoke2` available.
Soft removing `hub1` also soft removes its linked spoke resources with the
same reason. Adding `hub1` back restores only spokes removed by that parent;
spokes already reserved for their own reason stay reserved. Force removing
`hub1` fully removes all linked spokes, including independently reserved ones.
Soft removing a spoke saves its parent so `add-resource spoke spoke1` restores
the link. Force removing a spoke clears its parent link; specify `--parent`
again when re-adding it.

`dci-queue list` shows parent and dependent resources. Jobs using a linked
resource receive `DCI_QUEUE_PARENT` and `DCI_QUEUE_PARENT_RES`. For each
booked resource, including extra pool resources, indexed variables such as
`DCI_QUEUE_PARENT2` and `DCI_QUEUE_PARENT_RES2` contain its parent when one
exists. Parent values are pool and resource names, respectively.

Schedule a dci-pipeline command on the `8nodes` pool at priority 1
(the highest the priority, the soonest it'll be executed):

```ShellSession
$ dci-queue schedule -p 1 8nodes dci-pipeline openshift-vanilla:ansible_inventory=/etc/inventories/@RESOURCE pipeline.yml
```

The `@RESOURCE` is mandatory in the command line to be executed and it
is replaced by the resource name at execution time.

To remove the selected resource when a scheduled job starts, use `-r`:

```ShellSession
$ dci-queue schedule -r 8nodes echo @RESOURCE
```

This records the reason `Removed by scheduled job`. Use `--force-remove-resource`
to remove the resource fully.

Schedule a dci-pipeline command on the `8nodes` pool waiting for the
command to complete to have its exit code and having all the log on the
console:

```ShellSession

$ dci-queue -c -l DEBUG schedule -b 8nodes dci-pipeline openshift-vanilla:ansible_inventory=/etc/inventories/@RESOURCE pipeline.yml
```

List pools in the host

```ShellSession
$ dci-queue list
The following pools were found:
  8nodes
Run the command below for the list of commands scheduled on your target pool:
  dci-queue list <pool>
```

List dci-queue:

```ShellSession
$ dci-queue list 8nodes
Commands on the 8nodes pool:
1(p1): dci-pipeline openshift-vanilla:ansible_inventory=/etc/inventories/@RESOURCE pipeline.yml (wd: /home/dci-pipeline)
```

Run commands from a pool (using all the available resources):

```ShellSession
$ dci-queue run 8nodes
```

The following environment variables are set when running a job:

- DCI\_QUEUE: name of the pool.
- DCI\_QUEUE\_ID: id of the job.
- DCI\_QUEUE\_JOBID: uniq id with &lt;pool name&gt;.&lt;id of the job&gt;

You can unschedule the command `1` from the pool `8nodes`:

```ShellSession
$ dci-queue unschedule 8nodes 1
```

Remove `cluster4` from available resources in the `8nodes` pool:

```ShellSession
$ dci-queue remove-resource 8nodes cluster4 'reserved to debug blabla (fred)'
```

You can also force the removal of a resource with `dci-queue remove-resource -f`, so that the resource will no
longer be available in the pool (you will need to reinclude it with `dci-queue add-resource` command). Example
with `cluster6`:

```ShellSession
$ dci-queue remove-resource -f 8nodes cluster6 'whatever reason'
```

Remove the `8nodes` pool:

```ShellSession
$ dci-queue remove-pool 8nodes
```

To make resources in one pool relate to a resource in another pool:

```ShellSession
# Parent pool
$ dci-queue add-pool parent
$ dci-queue add-resource parent p1

# Child pool
$ dci-queue add-pool child
$ dci-queue add-resource child c1 --parent parent/p1
$ dci-queue add-resource child c2 --parent parent/p1
```

- Scheduling `p1` for a regular task leaves `c1` and `c2` available.
- Removal of `p1` also removes its linked children (`c1` and `c2`) resources with the same reason.
- Adding `p1` back restores children resources removed by that parent; children already reserved for their own reason stay reserved.
- Force removing `p1` fully removes all linked resources `c1` and `c2`, including independently reserved ones.
- Removing a children saves its parent relationship, so `add-resource child c1` restores the relationship.
- Force removing a children clears its parent link

`dci-queue list` shows parent and dependent resources:

```Shell
# Parent relations
$ dci-queue list parent
Resources on the parent pool: p1
Available resources on the parent pool: p1
Relationships on the parent pool:
 p1 <- child/c1, child/c2
Executing commands on the parent pool:
Queued commands on the parent pool:

# Children relations
$ dci-queue list child
Resources on the child pool: c1 c2
Available resources on the child pool: c1 c2
Relationships on the child pool:
 c1 -> parent/p1
 c2 -> parent/p1
Executing commands on the child pool:
Queued commands on the child pool:
```

Tasks using a linked resource receive `DCI_QUEUE_PARENT` and `DCI_QUEUE_PARENT_RES`.
For each scheduled resource, including extra pool resources, indexed variables such as
`DCI_QUEUE_PARENT2` and `DCI_QUEUE_PARENT_RES2` contain its parent when one exists.
Parent values are pool and resource names, respectively.

### Resource attributes

`dci-queue` can store attribute values on a resource, and show them back.
The store is opt-in: nothing is written until `set-attr` is used, and pools
created before this feature keep working without it.

```ShellSession
$ dci-queue set-attr sno server05-sno has_radio=true cpu=4.18 version=4.18.6
$ dci-queue show-attr sno server05-sno
cpu       = 4.18
has_radio = true
version   = "4.18.6"
```

Values are typed when they are written: an integer is stored as a number, a
finite decimal as a float, `true`/`false` in any case as a boolean, and
anything else as text. When displayed, text values appear between double
quotes, while numbers and booleans (`true`/`false`) appear bare. A value
surrounded by matching quotes is kept as text, which is how a numeric
looking identifier survives:
`dci-queue set-attr sno server05-sno build_id="'0012'"` stores and displays
the text `"0012"` rather than the number `12` (the quotes have to reach the
command, so the shell needs its own quoting). Empty values and non-finite
numbers are refused.

Several assignments can be given in one command, and each `set-attr` call
merges into the values already declared, so previously declared keys are
kept. The values are stored as JSON in
`<top_dir>/attr/<pool>/<resource>`, `<top_dir>` being the value of
`--top-dir` (or of `DCI_QUEUE_DIR`).

The declared values outlive the resource itself: removing a resource (soft,
forced, from a scheduled job, or as a consequence of removing its parent)
leaves its store untouched, and the values are still there when the resource
is added back. Nothing on a removal or cleanup path writes or deletes a
store, so a resource removed by mistake keeps its declared values. Only an
explicit `set-attr` write (`--unset` or `--clear`) changes or erases a
value. Removing a pool is the only operation that deletes stores, and it
deletes the stores of that pool only.

#### The JSON object form

An assignment can also be written as one strict JSON object. The object keeps
the type of every value exactly as written, which contrasts with the
`key=value` form where the dci-queue value dialect decides the type:

```ShellSession
$ dci-queue set-attr sno server05-sno '{"build": "0012", "cpu": 4.18}'
$ dci-queue show-attr sno server05-sno
build = "0012"
cpu   = 4.18
$ dci-queue set-attr sno server05-sno build=0012
$ dci-queue show-attr sno server05-sno
build = 12
cpu   = 4.18
```

The text `"0012"` stays text in the object form, while the pair form reads
`0012` as the number `12`. A call merges into the values already declared, so
mixing the forms across successive calls keeps the type each value was
written with.

The object is read from the command line, from a file with `@path`, or from
standard input with `@-`:

```ShellSession
$ dci-queue set-attr sno server05-sno @attributes.json
$ echo '{"has_radio": true}' | dci-queue set-attr sno server05-sno @-
```

Only one JSON object is accepted per call and it cannot be mixed with
`key=value` pairs, so a value is never typed two different ways. The object
must be a strict JSON object: YAML input, a comment, a trailing comma, a
duplicate key, a non-finite number, a `null` value, a nested object or array
and an empty object are all refused, as is a payload that is an array or a
bare scalar. A path given without the leading `@` is refused with a reminder
to prepend it.

#### Erasing and restoring

`--unset` removes some declared keys, while `--clear` erases everything
declared on the resource before applying the assignments given on the command
line. Both are refused together. A JSON object can replace the whole value
list of a resource in one go.

Every write that changes something prints the command line restoring the
previous values, so a mistaken change can be reverted by pasting it back. A
resource that had nothing declared is restored by a bare `--clear`. Use
`--no-restore` to silence those lines, for instance in a script:

```ShellSession
$ dci-queue set-attr sno server05-sno has_radio=true cpu=4.18
dci-queue set-attr sno server05-sno --clear
$ dci-queue set-attr sno server05-sno --unset cpu
dci-queue set-attr sno server05-sno --clear '{"cpu": 4.18, "has_radio": true}'
$ dci-queue set-attr sno server05-sno --clear '{"installed": false}'
dci-queue set-attr sno server05-sno --clear '{"has_radio": true}'
$ dci-queue set-attr sno server05-sno --clear '{"has_radio": true}'
dci-queue set-attr sno server05-sno --clear '{"installed": false}'
$ dci-queue show-attr sno server05-sno
has_radio = true
```

A destructive write (`--unset` or `--clear`) also reports on standard error
what it removed and what remains, while the restore lines stay the only
standard output. The report names the removed keys (`0 removed` when nothing
was erased) and then lists the resulting values, one `key = value` line per
attribute, exactly as `show-attr` renders them:

```ShellSession
$ dci-queue set-attr sno server05-sno --clear installed=false
4 removed: build_id ocp_series ocp_version version
installed = false
dci-queue set-attr sno server05-sno --clear '{"build_id": "legacy-42", "installed": false, "ocp_series": 4.18, "ocp_version": "4.18.6", "version": "4.18.6"}'
$ dci-queue set-attr sno server05-sno --unset fec
0 removed
installed = false
```

A bare `--clear` erases every declared value, so the resource is left
undeclared and matches no selector until a value is declared again. The
command warns about that on standard error, even when `--no-restore` or
`--json` is used, because the warning is not a restore line.

A text value cannot contain a single quote, because the restore line wraps
the JSON object it prints between single quotes and such a value could not be
read back. The refusal names the offending value, so the error points at the
exact assignment to fix.

The store is plain JSON on a shared host, and the restore lines echo the
declared values, so credentials must never be declared as attributes.

#### Machine-readable write report

`--json` prints the write report as JSON on standard output and nothing else
there: no summary line, no restore line and no removed report (the removed
report stays on standard error). A targeted write prints one object with the
`pool`, the `resource`, the sorted `cleared` keys, the resulting `attributes`
and the `restore` command line, which is `null` when `--no-restore` is used or
when nothing changed:

```ShellSession
$ dci-queue set-attr sno server05-sno --json --clear '{"installed": false}'
{"attributes": {"installed": false}, "cleared": ["cpu", "has_radio"], "pool": "sno", "resource": "server05-sno", "restore": "dci-queue set-attr sno server05-sno --clear '{\"cpu\": 4.18, \"has_radio\": true}'"}
$ dci-queue set-attr sno server05-sno --json --no-restore --unset cpu
{"attributes": {"installed": false}, "cleared": ["cpu"], "pool": "sno", "resource": "server05-sno", "restore": null}
```

With `--all`, the report is an array holding one object per changed resource,
and an empty array (`[]`) when nothing changed. Errors keep going to standard
error with a non-zero status and print no report.

#### Machine-readable listing

`dci-queue list --json` prints the declared values of a whole pool as one
JSON document, on standard output and nothing else there. The flag is
opt-in because the human listing is parsed by scripts: without `--json` the
command prints exactly what it always printed, byte for byte, whether values
are declared or not:

```ShellSession
$ dci-queue list sno
Resources on the sno pool: server05-sno server06-sno
Available resources on the sno pool: server05-sno server06-sno
Executing commands on the sno pool:
Queued commands on the sno pool:

$ dci-queue list sno --json
{
  "pool": "sno",
  "resources": {
    "server05-sno": {
      "installed": true,
      "ocp_version": "4.18.6"
    },
    "server06-sno": {
      "installed": false
    }
  },
  "available": [
    "server05-sno",
    "server06-sno"
  ]
}
```

`resources` holds one member per resource of the pool, in sorted order, with
the declared values exactly as they were stored, and `available` lists the
resources the pool can book right now. A resource with nothing declared maps
to an empty object, so a pool without any declared value is still reported
without an error. Removed resources are not listed.

The values keep their stored type, which is what makes the document usable
directly by `jq`: a boolean compares with `== true` and never with
`== "true"`. `ocp_version` and `ocp_series` stay two separate plain values, so
a filter selects on the exact field it needs:

```ShellSession
$ dci-queue list sno --json | jq -r '.resources | to_entries[] | select(.value.installed == true) | .key'
server05-sno
```

A resource name after the pool reports that resource only, with the same key
names as the write report of `set-attr --json`:

```ShellSession
$ dci-queue list sno server05-sno --json
{
  "pool": "sno",
  "resource": "server05-sno",
  "attributes": {
    "installed": true,
    "ocp_version": "4.18.6"
  }
}
```

Without a pool the document holds the available pool names:

```ShellSession
$ dci-queue list --json
{
  "pools": [
    "sno"
  ]
}
```

The listing is read-only: it reads the stores and reports them, it never
creates, changes or removes a store, and it never books a resource. An
undeclared resource stays undeclared after a `--json` listing, and an unknown
pool fails with a non-zero status and no document on standard output.

#### Applying the same change to a whole pool

`--all` applies the same change to every resource of the pool. The resource
names come from the pool directory, the update is reported by a summary line
and one restore line per changed resource, and a resource whose values would
not change is not written at all:

```ShellSession
$ dci-queue set-attr sno_baremetal --all has_radio=true
5 resources updated: sno1 sno2 sno3 sno4 sno5
dci-queue set-attr sno_baremetal sno1 --clear
dci-queue set-attr sno_baremetal sno2 --clear
dci-queue set-attr sno_baremetal sno3 --clear
dci-queue set-attr sno_baremetal sno4 --clear
dci-queue set-attr sno_baremetal sno5 --clear

$ dci-queue set-attr sno_baremetal --all has_radio=true
0 resources updated

$ dci-queue set-attr sno_baremetal --all --clear '{"installed": false}'
5 resources updated: sno1 sno2 sno3 sno4 sno5
dci-queue set-attr sno_baremetal sno1 --clear '{"has_radio": true}'
dci-queue set-attr sno_baremetal sno2 --clear '{"has_radio": true}'
dci-queue set-attr sno_baremetal sno3 --clear '{"has_radio": true}'
dci-queue set-attr sno_baremetal sno4 --clear '{"has_radio": true}'
dci-queue set-attr sno_baremetal sno5 --clear '{"has_radio": true}'
```

A targeted change prints the restore line of that resource only:

```ShellSession
$ dci-queue set-attr sno_baremetal sno1 has_radio=true
dci-queue set-attr sno_baremetal sno1 --clear '{"installed": false}'
```

`--all` and a resource name are mutually exclusive, and a bulk call with no
assignment, `--unset` or `--clear` is refused. Nothing is written before the
whole command line is understood, an empty pool reports `0 resources updated`
and creates nothing, and `--no-restore` works with `--all` too, which keeps a
bulk change quiet in a script. A bulk destructive write prefixes each line of
the removed report with the resource name, and a bare `--all --clear` warns
once per resource that it is left undeclared.

Two decisions are worth knowing:

- the availability of the pool is never touched, so a powered off machine
  stays unavailable and is not made bookable by declaring attributes on it;
- the values are not remembered for a resource added later: a machine added
  to a pool whose resources received a bulk change carries nothing, stays
  idle, and is not reported by a later bulk call until it is written itself.

#### Selecting a resource by declared values

A pool argument can carry requirements to choose which resource of the pool
to book. The grammar is a pool name followed by `+` and one or more
`name=value` assignments separated by commas:

```text
<pool>+<name>=<value>[,<name>=<value>...]
```

```ShellSession
$ dci-queue schedule 'sno+has_radio=true' dci-pipeline my-pipeline.yml
$ dci-queue schedule 'sno+installed=true,ocp_series=4.18' my-command @RESOURCE
$ dci-queue schedule -e 'spoke+ptp=true' 'hub+installed=true' my-command @RESOURCE
```

All the assignments must match at the same time (a conjunction): a resource
is booked only when every requested value equals the value declared on it.
The comparison is literal, with no coercion between types:

| Requested value | Declared value | Matches |
| --- | --- | --- |
| number `4` | number `4.0` | yes |
| number `4.0` | number `4` | yes |
| text `"4.18.6"` | text `"4.18.6"` | yes, exact and case-sensitive |
| text `"abc"` | text `"ABC"` | no |
| boolean `true` | boolean `true` | yes |
| number `1` | boolean `true` | no |
| boolean `true` | number `1` | no |
| number `12` | text `"12"` | no |
| any value | name not declared | no |

In particular `4` matches `4.0`, while `'0012'` (text) does not match `0012`
(number): quote a numeric looking identifier so that it stays text, exactly
as for `set-attr`:

```ShellSession
$ dci-queue schedule "sno+build_id='0012'" my-command @RESOURCE
```

Only the requested names are inspected, so a value that is not part of the
requirements, even an out-of-date one, never excludes a resource. A resource
with nothing declared matches no requirement at all, because a requested
name that is absent never matches. When no available resource satisfies the
requirements, the job simply stays queued: `run` returns 0 without booking
anything and without printing an error, and there is no fallback to an
arbitrary resource. The same filtering applies to every extra pool given
with `-e`, including the pre-check that decides whether a job can start, so a
job is never launched with a partial booking.

Only the single equality form is accepted. There is no `!=` and no other
comparison operator, so `state!=quarantined` is a parse error rather than an
inequality. The attribute keys may contain letters, digits, `_`, `.` and `-`.
An invalid specification is refused before the job is queued, with the
offending part named and the whole specification quoted:

```ShellSession
$ dci-queue schedule 'sno+has_radio' ...
Invalid pool specification 'sno+has_radio': attribute 'has_radio' is missing '='
$ dci-queue schedule 'sno+installed=' ...
Invalid pool specification 'sno+installed=': attribute 'installed' has an empty value
$ dci-queue schedule 'sno+has_radio=true,,ptp=true' ...
Invalid pool specification 'sno+has_radio=true,,ptp=true': attribute '' is empty
$ dci-queue schedule 'sno+cpu=inf' ...
Invalid pool specification 'sno+cpu=inf': attribute 'cpu' has an invalid value: non finite value
```

`set-attr` uses the same wording for its assignments. No name is reserved and
no naming convention is required or recommended: any syntactically valid name
is accepted, an unknown name is just a new name, and two writers may define the
same name differently. The queue never compares a name against a list of
names, so a misspelt requirement is not reported: it matches nothing and the
job waits silently. Use `dci-queue list <pool>` and `dci-queue show-attr` to
see what the resources of a pool actually carry.

A bare pool name without `+` is unchanged: no attribute store is read, the
first available resource is booked, and jobs scheduled before this feature
keep their recorded pool name. Requirement-aware duplicate detection means
that the same command scheduled with two different requirements creates two
distinct jobs.

The `run` command takes a bare pool name only: the requirement is data on the
scheduled job, not a `run` argument, and `run` refuses a specification
instead of looking for a pool whose name carries one. The exported
`DCI_QUEUE` and `DCI_QUEUE<n>` variables always carry the bare pool name and
`DCI_QUEUE_RES` / `DCI_QUEUE_RES<n>` the booked resource, so a job's own
automation always addresses a real pool.

### Interactions with dci-pipeline-check and dci-pipeline-schedule

When `dci-pipeline-check` and `dci-pipeline-schedule` are used in
conjunction with `dci-queue`, they automatically schedule the commands
to run through `dci-queue`. They also perform the substitution of the
`@QUEUE` and `@RESOURCE` strings in the `ansible_inventory`, the
`configuration` and the `ansible_extravars` settings of the jobs allowing
to have flexible job definitions regarding inventories and configurations
without having to change the command lines.

A `-p <spec>` pool specification is forwarded unchanged as `-e <spec>` when
it names an extra pool, so the pipeline layer never parses or rewrites the
requirement part.

## How to rebuild a pipeline

In case of a pipeline failure, one might need to rebuild the original one. The command `dci-rebuild-pipeline` can
be used for this purpose. To do so, you need to get any job id that was part of the pipeline you want to rebuild.

Once this is get. You need to run, for example, the following command:

```ShellSession
$ dci-rebuild-pipeline --job_id 2441f3a5-aa97-45e9-8122-36dfc6f17d84
```

At the end of the command you will get a file `rebuilt-pipeline.yml` in the current directory.

The rebuilt pipeline will pin the components version to the original one.

For instance instead of having this component list from the original pipeline:

```YAML
components:
  - ocp
  - ose-tests
  - cnf-tests
```

You will got:

```YAML
components:
  - ocp=ocp-4.14.0-0.nightly-20230701
  - ose-tests=ose-tests-20200628
  - cnf-tests=cnf-tests-20200628
```

This rebuilt pipeline can be used as a regular one with the `dci-pipeline` command.

Note that the supported way to reproduce a run is the `cmdline.txt`
file attached to every job and described in
[Reproducing a run](#reproducing-a-run). `dci-rebuild-pipeline`
complements it by pinning the component versions to the ones used by
the original run.

If you do not specify `--job_id`, `dci-rebuild-pipeline` is using the last job that has run.

## How to see components diff between two pipelines

In case of a pipeline failulre, one might check if some components has changed from the previous run. The
command `dci-diff-pipeline` can be used for this purpose. To do so, you need to get two jobs that are part
of each pipeline (it can be any of the pipeline's job).

Once you got the two job ids, you need to use a user that has access to every components of the pipelines, including
teams components.

You can see the component differentiation with the following command:

```ShellSession
$ dci-diff-pipeline --job_id_1 610953f7-ad4a-442c-a934-cd5506127ec9 --job_id_2 f7677627-5780-46f8-b35f-c4bd1f781d90
+--------------------------------------+--------------------------------------+-------------------+------------------+--------------------------------+--------------------------------+
|              pipeline 1              |              pipeline 2              |       stage       |  component type  |          component 1           |          component 2           |
+--------------------------------------+--------------------------------------+-------------------+------------------+--------------------------------+--------------------------------+
| 94a4b04f-4aa5-413b-a86f-eb651b563e0b | ef493b57-a02e-4c74-9f60-e951b181f1d4 | openshift-vanilla |       ocp        |  ocp-4.14.0-0.nightly-20230703  |  ocp-4.14.0-0.nightly-20230701  |
| 610953f7-ad4a-442c-a934-cd5506127ec9 | f7677627-5780-46f8-b35f-c4bd1f781d90 |       rh-cnf      |      rh-cnf      |  rh-cnf-0.1.nightly-20200708   |  rh-cnf-0.1.nightly-20200703   |
+--------------------------------------+--------------------------------------+-------------------+------------------+--------------------------------+--------------------------------+
```

If you do not specify `--job_id_1`, `dci-diff-pipeline` looks up the last job.

If you do not specify `--job_id_2`, `dci-diff-pipeline` looks up the
first job from the last pipeline with the same name as the one from
`--job_id_1`.

## Development

Submit changes to <https://github.com/distributedci/dci-pipeline>

### Tests

To run the tests, you need to have `tox` installed on your system.

There are 3 kinds of tests:

- `lint`: static code checks using `flake8` and `black`.
- `unit`: runs unit tests.
- `functional`: runs functional tests against a local
  [dci-dev-env](https://github.com/distributedci/dci-dev-env) instance
  prepared with `dev-setup/dci-telcoprovisioning`.

### pre-commit

If you want to setup a git pre-commit hook, which verify a few checks
using <https://pre-commit.com/> before accepting a commit, do the following:

```ShellSession
$ tox -epre-commit
```

### dci-install-git-hooks

`dci-install-git-hooks` installs gitleaks-based git hooks (`pre-commit`
and `commit-msg`) into a git repository. These hooks scan staged
changes for hardcoded secrets using
[gitleaks](https://github.com/gitleaks/gitleaks) and embed a
cryptographic signature into each commit message (`Gitleaks-Sign` and
`Gitleaks-Hash` trailers).

The signature binds the gitleaks scan result to the exact commit
content (via the git tree hash), so it cannot be reused across
different commits. A CI workflow can then verify that every PR commit
was scanned locally before being pushed.

#### Prerequisites

[gitleaks](https://github.com/gitleaks/gitleaks) must be installed and
available in your `PATH`.

#### Usage

Install hooks into the current repository:

```ShellSession
$ dci-install-git-hooks
```

Install hooks into a specific repository:

```ShellSession
$ dci-install-git-hooks /path/to/repo
```

The command creates symlinks in `.git/hooks/` pointing to the hook
scripts shipped with `dci-pipeline`. If a hook already exists, it is
skipped.

#### What the hooks do

1. **pre-commit**: runs `gitleaks git --pre-commit` on staged changes.
   If no secrets are found, it generates a signature containing the
   gitleaks version, a UTC timestamp, and the git tree hash of the
   staged content. The signature and its SHA-256 hash are stored in
   `.git/.gitleaks_data`.

2. **commit-msg**: appends the `Gitleaks-Sign` and `Gitleaks-Hash`
   trailers from `.git/.gitleaks_data` to the commit message.

#### CI verification

A GitHub Actions workflow (`.github/workflows/gitleaks-verify.yml`)
verifies the gitleaks signature on every pull request:

- Checks that `Gitleaks-Sign` and `Gitleaks-Hash` are present in the
  last commit message.
- Verifies the SHA-256 hash matches the signature.
- Decodes the signature and checks that the embedded tree hash matches
  the actual commit tree hash.
- Warns if the signature is older than 7 days.
- Runs a full gitleaks scan on the PR diff as a safety net.

### dci-install-github-stream-service

`dci-install-github-stream-service` installs `dci-github-stream` as a
systemd user service and manages its per-user data files. See
[Run as a service](#run-as-a-service) for what the unit reads and how
linger affects it.

Usage:

```ShellSession
$ dci-install-github-stream-service [--instance NAME] [--dry-run] install [--source CMD] [--rules FILE] [--linger] [--restart]
$ dci-install-github-stream-service [--instance NAME] [--dry-run] status [--json]
$ dci-install-github-stream-service [--instance NAME] logs [--lines N] [--follow]
$ dci-install-github-stream-service [--instance NAME] [--dry-run] uninstall
```

The instance name defaults to `github`. It selects the unit instance
(`dci-github-stream@<instance>.service`) and the two data files
`~/.config/dci-pipeline/<instance>-stream.yml` (rules) and
`~/.config/dci-pipeline/<instance>-stream` (transport environment file).
`dci-github-stream` also writes
`~/.local/state/log/dci-github-stream/<instance>.log`,
which `status` (as `log file:` and the `log_file` key of `--json`) and
`logs` report. `logs --lines N` prints the last N lines (20 by default)
and `logs --follow` streams new ones with `tail -F` (it re-opens the file
by name, so a rotation to `<instance>.log.1` does not stop it); both read
the file, never the journal, so no privilege is needed.
`--rules` points `install` at another rules file (`--config` is an
alias): its path is validated with `--check-config`, recorded in the
environment file as `DCI_GITHUB_STREAM_RULES` and then used by the unit,
so the running service reads the file that was validated. Without it the
unit reads `~/.config/dci-pipeline/<instance>-stream.yml`. `--dry-run`
prints the planned actions of the sub-command without writing a file nor
running `systemctl`/`loginctl`; the rules validation still runs.

The installer only works on the current user: it calls `systemctl --user`
and `loginctl`, never `sudo`, and it writes nothing outside the home
directory. It never copies a unit file: `systemctl --user enable` creates
the `default.target.wants` symlink to the template shipped by the
package.

The installed unit sources `~/.config/dci-pipeline/config` (with
`set -a`) when that file is readable before it evaluates
`DCI_GITHUB_STREAM_SOURCE`, so the transport can reference variables like
`$MQTT_TOKEN` and the secret stays out of the per-instance environment
file. `status` prints the transport command unexpanded. Protect the
central file with `chmod 600 ~/.config/dci-pipeline/config`.
