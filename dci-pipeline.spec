Name:           dci-pipeline
# to keep in sync with setup.py and Dockerfile
Version:        0.23.0
Release:        1.VERS%{?dist}
Summary:        CI pipeline management for DCI jobs
License:        ASL 2.0
URL:            https://github.com/redhat-cip/%{name}
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

# directory of the systemd user unit templates, not provided by older
# rpm macro sets
%{!?_userunitdir:%global _userunitdir %{_prefix}/lib/systemd/user}

Requires:       jq
Requires:       dci-queue = %{version}-%{release}

BuildRequires:  python3-devel
BuildRequires:  python3-setuptools
Requires:       python3-PyYAML
Requires:       python3-jinja2
# the dataclasses module is only a backport on EL8 / Python 3.6; it is part
# of the Python standard library on newer distributions
%if 0%{?rhel} && 0%{?rhel} <= 8
Requires:       python3-dataclasses
%endif
Requires:       python3-dciclient >= 4.2.0
Requires:       python3-ansible-runner
Requires:       python3-libselinux
Requires:       python3-virtualenv

BuildRequires:  systemd
%{?systemd_requires}
Requires(pre):  shadow-utils
Requires:       dci-ansible >= 0.8.0
Requires:       /usr/bin/sudo

%description
CI pipeline management for DCI jobs

%package podman
Summary:        dci-pipeline podman flavour
Requires:       podman
Requires:       dci-queue = %{version}-%{release}

%description podman
CI pipeline management for DCI jobs (via podman)

%package -n dci-queue
Summary:        dci-queue utility
Requires:       cronie
Requires:       python3

%description -n dci-queue
Queue management for dci-pipeline. Standalone: does not require the
dci-pipeline package (Python modules and CLI ship in this subpackage).

%prep
%autosetup -n %{name}-%{version}

%build
%py3_build

%install
%py3_install

install -p -D -m 644 systemd/%{name}.service %{buildroot}%{_unitdir}/%{name}.service
install -p -D -m 644 systemd/%{name}.timer %{buildroot}%{_unitdir}/%{name}.timer
install -p -D -m 644 systemd/dci-github-stream@.service %{buildroot}%{_userunitdir}/dci-github-stream@.service
install -p -D -m 644 sysconfig/%{name} %{buildroot}%{_sysconfdir}/sysconfig/%{name}
install -d -m 755 %{buildroot}%{_sysconfdir}/%{name}
install -d -m 755 %{buildroot}%{_sysconfdir}/bash_completion.d
install -d -m 755 %{buildroot}%{_datadir}/%{name}/
for tool in alert dci-pipeline-helper extract-dependencies get-config-entry loop_until_failure loop_until_success send_status send_comment test-runner yaml2json; do
    install -m 755 tools/$tool %{buildroot}%{_datadir}/%{name}/$tool
    install -m 755 tools/$tool %{buildroot}%{_datadir}/%{name}/$tool-podman
done
install -m 644 tools/common %{buildroot}%{_datadir}/%{name}/common
install -m 644 tools/common %{buildroot}%{_datadir}/%{name}/common-podman
install -d -m 755 %{buildroot}%{_datadir}/%{name}/hooks/
for hook in commit-msg post-rewrite pre-commit; do
    install -m 754 hooks/$hook %{buildroot}%{_datadir}/%{name}/hooks/$hook
done
install -m 755 tools/dci-install-git-hooks %{buildroot}%{_bindir}/dci-install-git-hooks
install -m 755 tools/dci-pipeline-schedule %{buildroot}%{_bindir}/dci-pipeline-schedule
install -m 755 tools/dci-pipeline-schedule %{buildroot}%{_bindir}/dci-pipeline-schedule-podman
install -m 755 tools/dci-pipeline-check %{buildroot}%{_bindir}/dci-pipeline-check
install -m 755 tools/dci-pipeline-check %{buildroot}%{_bindir}/dci-pipeline-check-podman
install -p -D -m 644 dciqueue/dci-queue.bash_completion %{buildroot}%{_sysconfdir}/bash_completion.d/dci-queue
install -d -m 700 %{buildroot}/var/lib/%{name}
install -d -m 700 %{buildroot}/var/lib/dci-queue
install -p -D -m 440 %{name}.sudo %{buildroot}%{_sysconfdir}/sudoers.d/%{name}

for cmd in dci-create-component dci-diff-pipeline dci-find-latest-component dci-pipeline dci-queue dci-rebuild-pipeline dci-rhel-latest-kernel-version dci-vault-client dci-vault dcictl; do
    install -v -m 755 container/$cmd-podman %{buildroot}%{_bindir}/
done

cat > %{buildroot}%{_sysconfdir}/%{name}/pipeline.yml <<EOF
---
EOF

%pre
getent group %{name} >/dev/null || groupadd -r %{name}
getent passwd %{name} >/dev/null || \
    useradd -m -g %{name} -d %{_sharedstatedir}/%{name} -s /bin/bash \
            -c "%{summary}" %{name}
exit 0

%post
%systemd_post %{name}.service
%systemd_preun %{name}.timer

%preun
%systemd_preun %{name}.service
%systemd_preun %{name}.timer

%postun
%systemd_postun %{name}.service
%systemd_postun %{name}.timer

%pre -n dci-queue
getent group dci-queue >/dev/null || groupadd -r dci-queue
exit 0

%files
%license LICENSE
%doc README.md
%{python3_sitelib}/*
%exclude %{python3_sitelib}/dciqueue
%{_bindir}/dci-pipeline
%{_bindir}/dci-auto-launch
%{_bindir}/dci-github-stream
%{_bindir}/dci-pipeline-schedule
%{_bindir}/dci-pipeline-check
%{_bindir}/dci-agent-ctl
%{_bindir}/dci-rebuild-pipeline
%{_bindir}/dci-settings2pipeline
%{_bindir}/dci-diff-pipeline
%attr(770, %{name}, %{name}) /var/lib/%{name}
%config(noreplace) %{_sysconfdir}/sysconfig/%{name}
%config(noreplace) %{_sysconfdir}/%{name}/pipeline.yml
%config(noreplace) %{_sysconfdir}/bash_completion.d/dci-queue
%{_unitdir}/dci-pipeline.service
%{_unitdir}/dci-pipeline.timer
%{_userunitdir}/dci-github-stream@.service
%{_sysconfdir}/sudoers.d/%{name}
%{_datadir}/%{name}/alert
%{_datadir}/%{name}/common
%{_datadir}/%{name}/dci-pipeline-helper
%{_datadir}/%{name}/extract-dependencies
%{_datadir}/%{name}/get-config-entry
%{_datadir}/%{name}/loop_until_failure
%{_datadir}/%{name}/loop_until_success
%{_datadir}/%{name}/send_status
%{_datadir}/%{name}/send_comment
%{_datadir}/%{name}/test-runner
%{_datadir}/%{name}/yaml2json
%{_bindir}/dci-install-git-hooks
%{_bindir}/dci-install-github-stream-service
%{_bindir}/dci-pipeline-lint
%{_datadir}/%{name}/hooks/

%files podman
%{_bindir}/*-podman
%{_datadir}/%{name}/*-podman

%files -n dci-queue
%{_bindir}/dci-queue
%{python3_sitelib}/dciqueue
%config(noreplace) %{_sysconfdir}/bash_completion.d/dci-queue
%attr(2770, dci-queue, dci-queue) /var/lib/dci-queue

%changelog
* Tue Dec 29 2026 Coding Agent <dcibot@redhat.com> 0.23.0-1
- dci-github-stream: authorize explicit GitHub logins in the auth policy
  with a new auth.users key of the configuration

* Wed Dec 16 2026 Coding Agent <dcibot@redhat.com> 0.22.0-1
- dci-github-stream: open the events of the DCI control server to the
  rules (breaking configuration format change: the GitHub webhooks live
  under data.github.payload and the repository blocks can match the
  routing keys of the repository-less events)

* Fri Dec 11 2026 Pierre Blanc <pblanc@redhat.com> 0.21.0-1
- Make dci-queue standalone: ship dciqueue Python modules and a direct
  CLI wrapper so dci-pipeline-podman works without the dci-pipeline RPM

* Tue Dec 08 2026 Coding Agent <dcibot@redhat.com> 0.20.0-1
- dci-github-stream: config-driven event handling with JSON-field match
  conditions and Jinja templates (breaking configuration format change)

* Tue Dec 08 2026 Coding Agent <dcibot@redhat.com> 0.19.0-1
- ship a systemd user unit template and an installer for dci-github-stream
- dci-github-stream: add --check-config and one decision log line per selected rule

* Mon Dec 07 2026 Coding Agent <dcibot@redhat.com> 0.18.0-1
- dci-queue: add a --json output to the list command

* Sun Dec 06 2026 Coding Agent <dcibot@redhat.com> 0.17.0-1
- dci-queue: include the pool specification in booking and export bare pool names
- dci-auto-launch: accept a pool specification in a Test hint

* Fri Aug 21 2026 Tony Garcia <tonyg@redhat.com> 0.16.0-1
- Bump to use dciclient with support to redacted files

* Thu Jun 25 2026 Tony Garcia <tonyg@redhat.com> 0.15.0-1
- Add vault file option to decrypt

* Tue Jun  9 2026 Tony Garcia <tonyg@redhat.com> 0.14.0-1
- Add more post-rewrite git hook

* Wed Feb 18 2026 Frederic Lepied <flepied@redhat.com> 0.13.0-1
- add dci-install-git-hooks command to install gitleaks-based git hooks

* Mon Dec 29 2025 Frederic Lepied <flepied@redhat.com> 0.12.1-1
- add multiple paths to PIPELINES_DIR
- add support for INVENTORIES_DIR in config

* Fri Dec 19 2025 Frederic Lepied <flepied@redhat.com> 0.12.0-1
- add automatic type conversion for command line arguments (int, float, bool)

* Mon Jun 02 2025 Frederic Lepied <flepied@redhat.com> 0.11.1-1
- add support for multi-pool in dci-queue commands

* Thu May 28 2025 Pierre Blanc <pblanc@redhat.com> 0.10.0-1
- Remove doa and doaa deprecated ctl
- Add custom mount option for dci in podman

* Fri Jan 24 2025 Tony Garcia <tonyg@redhat.com> 0.9.0-1
- Satisfy ansible or ansible-core through dci-ansible

* Fri Jul 19 2024 Frederic Lepied <flepied@redhat.com> 0.9.0-1
- require dci-ansible >= 0.8.0 to get the dcijunit plugin

* Mon Feb 12 2024 Frederic Lepied <flepied@redhat.com> 0.8.4-1
- fix ~ expansion in yaml2json

* Fri Feb  9 2024 Frederic Lepied <flepied@redhat.com> 0.8.3-1
- fix detection of dci-openshift-app-agent in schedule and test-runner

* Tue Feb  6 2024 Frederic Lepied <flepied@redhat.com> 0.8.2-1
- fix dci-queue add-crontab for initial content

* Mon Feb  5 2024 Frederic Lepied <flepied@redhat.com> 0.8.1-1
- fix dci-queue package: descriptions and dependencies

* Sat Feb  3 2024 Frederic Lepied <flepied@redhat.com> 0.8.0-1
- add dci-pipeline-helper

* Wed Jan 17 2024 Frederic Lepied <flepied@redhat.com> 0.7.0-1
- replace send-feedback with send_status and send_comment

* Tue Jan  2 2024 Frederic Lepied <flepied@redhat.com> 0.6.1-1
- send-feedback: support gerrit voting needed by dci-openshift-agent

* Wed Dec  6 2023 Frederic Lepied <flepied@redhat.com> 0.6.0-1
- add dci-auto-launch

* Thu Jul 20 2023 Frederic Lepied <flepied@redhat.com> 0.5.0-1
- add the get-config-entry utility

* Tue Jun 27 2023 Tony Garcia <tonyg@redhat.com> 0.4.0-1
- add alert tool

* Fri Apr 28 2023 Frederic Lepied <flepied@redhat.com> 0.3.0-1
- requires dci-ansible >= 0.3.1 and dciclient >= 3.1.0 for the new
  fields of components

* Thu Nov 17 2022 Frederic Lepied <flepied@redhat.com> 0.2.0-1
- add a dci-queue sub-package
- add dci-pipeline-check-podman and dci-pipeline-schedule-podman to
  the podman package

* Thu Nov  3 2022 Frederic Lepied <flepied@redhat.com> 0.1.0-1
- create the podman sub-package
- add a dependency on python-libselinux

* Fri Oct 28 2022 Frederic Lepied <flepied@redhat.com> - 0.0.11-1
- add common lib

* Thu Oct 27 2022 Frederic Lepied <flepied@redhat.com> - 0.0.10-1
- add yaml2json

* Wed Oct 19 2022 Frederic Lepied <flepied@redhat.com> - 0.0.9-1
- dci-queue is using /var/lib/dci-queue by default

* Wed Oct 12 2022 Frederic Lepied <flepied@redhat.com> - 0.0.8-1
- add dci-pipeline-schedule and dci-pipeline-check
- add jq as a required package

* Thu Sep 15 2022 Frederic Lepied <flepied@redhat.com> - 0.0.7-1
- depends on dci-ansible >= 0.3.0 to have the filter_plugins available

* Thu Mar 24 2022 Frederic Lepied <flepied@redhat.com> - 0.0.6-1
- make use of dci-vault-client

* Mon Dec 13 2021 Frederic Lepied <flepied@redhat.com> 12 2021 - 0.0.5-1
- add dci-settings2pipeline

* Thu Dec  2 2021 Frederic Lepied <flepied@redhat.com> - 0.0.4-1
- add dci-agent-ctl

* Fri May  7 2021 Frederic Lepied <flepied@redhat.com> - 0.0.3-4
- requires junit-xml

* Tue Jan 12 2021 Yassine Lamgarchal <ylamgarc@redhat.com> - 0.0.3-3
- add dci-diff-pipeline

* Mon Jan 11 2021 Yassine Lamgarchal <ylamgarc@redhat.com> - 0.0.3-2
- add dci-rebuild-pipeline

* Fri Sep 25 2020 Frederic Lepied <flepied@redhat.com> - 0.0.3-1
- provide a bash completion file

* Thu Sep 10 2020 Frederic Lepied <flepied@redhat.com> - 0.0.2-1
- add dci-queue files

* Fri Aug 21 2020 Frederic Lepied <flepied@redhat.com> - 0.0.1-2
- add /var/lib/dci-pipeline directory

* Tue Aug 11 2020 Jorge A Gallegos <jgallego@redhat.com> - 0.0.1-1
- Initial build
