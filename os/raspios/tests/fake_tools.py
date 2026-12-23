#!/usr/bin/env python3
"""Stand-ins for the programs boot-test.py runs, for test_boot_test.py.

The tests put links to this file, named after the programs, first in PATH.
$FAKE_SCENARIO is a JSON file that says what each of them does:

    boot_files  the files of the boot partition: name to content
    etc_ssh     the names in /etc/ssh of the root file system
    qemu        exit: the exit code, or null to run until it is stopped;
                ignore_sigterm: true to run until it is killed
    keyscan     silent_calls: the calls that find no sshd; keys: the host
                keys after that, as [type, key] pairs
    guest       what the guest answers over SSH: a list of
                [regular expression, exit code, stdout, stderr, seconds],
                of which the first that matches the command counts
    guest_once  such answers that count only once each, before `guest`

$FAKE_STATE is a directory where they leave what the tests look at: the
arguments of qemu and ssh, the files written to the boot partition, and the
process ID of qemu.
"""
import json
import os
from pathlib import Path
import re
import signal
import sys
import time

SCENARIO = json.loads(Path(os.environ["FAKE_SCENARIO"]).read_text(encoding="utf-8"))
STATE = Path(os.environ["FAKE_STATE"])


def boot_name(arguments):
    """The file of the boot partition an mtools call names, as ::NAME."""
    (name,) = [argument[2:] for argument in arguments if argument.startswith("::")]
    return name


def mtype(arguments):
    sys.stdout.write(SCENARIO["boot_files"][boot_name(arguments)])
    return 0


def mcopy(arguments):
    name = boot_name(arguments)
    if arguments[-1].startswith("::"):  # to the boot partition
        (STATE / f"written-{name}").write_text(Path(arguments[-2]).read_text(encoding="utf-8"), encoding="utf-8")
    elif name in SCENARIO["boot_files"]:
        Path(arguments[-1]).write_text(SCENARIO["boot_files"][name], encoding="utf-8")
    else:
        print(f"File \"::{name}\" not found", file=sys.stderr)
        return 1
    return 0


def debugfs(arguments):
    print("debugfs 1.47.0 (5-Feb-2023)", file=sys.stderr)
    for inode, name in enumerate(SCENARIO["etc_ssh"], start=100):
        print(f"/{inode}/100644/0/0/{name}/1/")
    return 0


def qemu(arguments):
    (STATE / "qemu-arguments").write_text(json.dumps(arguments), encoding="utf-8")
    (STATE / "qemu-pid").write_text(str(os.getpid()), encoding="utf-8")
    (console,) = [argument[5:] for argument in arguments if argument.startswith("file:")]
    Path(console).write_text("Booting Linux on physical CPU 0x0\n", encoding="utf-8")
    behaviour = SCENARIO["qemu"]
    if behaviour.get("exit") is not None:
        print("qemu-system-aarch64: the fake machine gives up")
        return behaviour["exit"]
    if behaviour.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(60)


def keyscan(arguments):
    counter = STATE / "keyscan-calls"
    calls = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(calls + 1))
    behaviour = SCENARIO["keyscan"]
    if calls < behaviour["silent_calls"]:
        return 1
    port = arguments[arguments.index("-p") + 1]
    for kind, key in behaviour["keys"]:
        print(f"[127.0.0.1]:{port} {kind} {key}")
    return 0


def answers():
    """The answers of the guest that still count, each with its mark if it counts once."""
    for index, entry in enumerate(SCENARIO.get("guest_once", [])):
        used = STATE / f"answered-once-{index}"
        if not used.exists():
            yield entry, used
    for entry in SCENARIO["guest"]:
        yield entry, None


def ssh(arguments):
    command = arguments[-1]
    with (STATE / "ssh-calls").open("a", encoding="utf-8") as calls:
        calls.write(json.dumps(arguments) + "\n")
    for (pattern, code, stdout, stderr, seconds), used in answers():
        if re.search(pattern, command):
            if used:
                used.touch()
            time.sleep(seconds)
            sys.stdout.write(stdout)
            sys.stderr.write(stderr)
            return code
    print(f"fake guest: no answer for: {command}", file=sys.stderr)
    return 127


TOOLS = {
    "mtype": mtype,
    "mcopy": mcopy,
    "debugfs": debugfs,
    "qemu-system-aarch64": qemu,
    "ssh-keyscan": keyscan,
    "ssh": ssh,
}

if __name__ == "__main__":
    sys.exit(TOOLS[Path(sys.argv[0]).name](sys.argv[1:]))
