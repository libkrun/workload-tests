#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Prepare a native Linux test environment and run the version comparison."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workload_tests.host_environment import main

if __name__ == '__main__':
    raise SystemExit(main())
