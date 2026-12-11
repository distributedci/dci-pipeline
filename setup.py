#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright Red Hat, Inc.
#
# Licensed under the Apache License, Version 2.0 (the 'License'); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import os

import setuptools

root_dir = os.path.dirname(os.path.abspath(__file__))
readme = open(os.path.join(root_dir, "README.md")).read()

setuptools.setup(
    name="dci-pipeline",
    version="0.21.0",  # keep in sync with dci-pipeline.spec and Dockerfile
    packages=setuptools.find_packages(exclude=("tests")),
    author="Distributed CI team",
    author_email="distributed-ci@redhat.com",
    description="DCI Pipeline",
    long_description=readme,
    install_requires=[],
    url="https://github.com/redhat-cip/dci-pipeline",
    license="Apache v2.0",
    classifiers=[
        "Intended Audience :: Developers",
        "Intended Audience :: Information Technology",
        "License :: OSI Approved :: Apache Software License",
        "Operating System :: POSIX :: Linux",
        "Programming Language :: Python :: 3",
    ],
    # Use a plain script for dci-queue so the host binary does not look up the
    # setuptools distribution named "dci-pipeline" (needed when only the
    # dci-queue RPM is installed, e.g. with dci-pipeline-podman).
    scripts=["scripts/dci-queue"],
    entry_points={
        "console_scripts": [
            "dci-pipeline=dcipipeline.main:main",
            "dci-auto-launch=dcipipeline.auto:main",
            "dci-github-stream=dcipipeline.github_stream:main",
            "dci-install-github-stream-service=dcipipeline.github_stream_service:main",
            "dci-rebuild-pipeline=dcipipeline.rebuild_pipeline:main",
            "dci-diff-pipeline=dcipipeline.diff_pipeline:main",
            "dci-agent-ctl=dciagent.main:main",
            "dci-settings2pipeline=dciagent.main:main_s2p",
            "dci-pipeline-lint=dcipipelinelint.main:main",
        ],
    },
    package_data={
        "dcipipelinelint": ["data/*.yml"],
    },
)
