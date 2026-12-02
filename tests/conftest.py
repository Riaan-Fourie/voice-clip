"""Keep the test suite out of the live app's state (Jarvis #767).

utils resolves ~/.voice-clip when it is imported, and main.py points its logging
at that folder, so a test run used to write fake "recording via ..." lines into
the live debug log, where they read like real dictations. HOME is swapped here,
before any test module imports a project module.

The start-up gate can kickstart the live launchd job (Jarvis #1107, opened by
hand while closed). So `launchctl` is stubbed at the front of PATH for the whole
run, and XPC_SERVICE_NAME is set to the job's label, as launchd sets it. A test
shell inherits the terminal's own value (in VS Code, "application.com.microsoft.
VSCode..."), which the gate would read as a start by hand."""
import os
import tempfile

_HOME = tempfile.mkdtemp(prefix="voiceclip-test-home-")
os.environ["HOME"] = _HOME

_BIN = os.path.join(_HOME, "stub-bin")
os.makedirs(_BIN)
LAUNCHCTL_CALLS = os.path.join(_HOME, "launchctl.calls")
with open(os.path.join(_BIN, "launchctl"), "w") as fh:
    fh.write('#!/bin/bash\n'
             f'echo "$*" >> "{LAUNCHCTL_CALLS}"\n'
             'exit "${FAKE_LAUNCHCTL_RC:-0}"\n')
os.chmod(os.path.join(_BIN, "launchctl"), 0o755)
os.environ["PATH"] = _BIN + os.pathsep + os.environ.get("PATH", "")
os.environ["XPC_SERVICE_NAME"] = "com.riaanfourie.voiceclip"

import utils  # noqa: E402

assert utils.STATE_DIR.startswith(_HOME), utils.STATE_DIR
