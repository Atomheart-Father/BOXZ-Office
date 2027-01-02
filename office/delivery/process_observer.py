"""Conservative local process evidence for one controlled native shell call."""
import os
import subprocess
import time

from lib.watchdog import ToolObservation

#: Awake seconds without activity before a call counts as stuck.
QUIET_SECONDS = 1500.0
#: Share of one CPU that timers and idle loops use.
QUIET_CPU = 0.0075
#: A shell hands its process to a lone simple command, so what started with the call is also the call's command.
START_SECONDS = 10.0


def _ps(*args):
    """What `ps` prints. Its dates follow the system language; here they are read and compared as English."""
    return subprocess.run(['/bin/ps', *args], capture_output=True, text=True, timeout=3,
                          env={**os.environ, 'LC_ALL': 'C'})


def snapshot():
    try:
        listed = _ps('-axo', 'pid=,ppid=,lstart=,time=,state=,comm=')
        listed.check_returncode()
        result = {}
        for line in listed.stdout.splitlines():
            parts = line.split(None, 9)
            if len(parts) != 10:
                return None
            pid, parent = int(parts[0]), int(parts[1])
            birth = ' '.join(parts[2:7])
            started = time.mktime(time.strptime(birth, '%a %b %d %H:%M:%S %Y'))
            cpu = parts[7].split(':')
            seconds = sum(float(part) * 60 ** power for power, part in enumerate(reversed(cpu)))
            result[pid] = (parent, birth, started, seconds, parts[8], parts[9])
        return result
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


def births(pids):
    """{pid: birth} for those still running, or None if the system could not be asked."""
    pids = {pid for pid in pids if type(pid) is int and pid > 0}
    if not pids:
        return {}
    try:
        lines = _ps('-p', ','.join(map(str, pids)), '-o', 'pid=,lstart=').stdout.splitlines()
        return {int(line.split()[0]): ' '.join(line.split()[1:]) for line in lines if line.strip()}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def birth(pid):
    return (births([pid]) or {}).get(pid)


def tree(table, root):
    seen = {root}
    while True:
        expanded = seen | {pid for pid, row in table.items() if row[0] in seen}
        if expanded == seen:
            return seen
        seen = expanded


def commands(table, pid, started):
    """The commands a host has had running since one call began, oldest first."""
    return sorted((p for p in tree(table, pid) - {pid}
                   if (table[p][2] <= started + START_SECONDS
                       or os.path.basename(table[p][5]) in ('sh', 'bash', 'zsh', 'dash', 'fish'))
                   and table[p][2] >= started - 1 and not table[p][4].startswith(('T', 'Z'))),
                  key=lambda p: (table[p][2], p))


def observe(call, payload):
    """Compare the host's commands with the sample its deadline keeps; busy ones return a new sample."""
    pid, started, expected = payload.get('process_pid'), payload.get('tool_started'), payload.get('process_birth')
    if type(pid) is not int or type(started) not in (int, float) or not expected:
        return None
    table = snapshot()
    if not table or pid not in table or table[pid][1] != expected:
        return None
    running = commands(table, pid, started)
    if not running:
        return None
    # UI rendering and unrelated host helpers are independent of these commands' progress.
    watched = set().union(*(tree(table, p) for p in running))
    cpu = {'%s %s' % (p, table[p][1]): table[p][3] for p in watched}
    root = (running[0], table[running[0]][1])
    # On macOS this clock stops while the machine sleeps, so sleep is not mistaken for silence.
    at = time.monotonic()
    since, before = payload.get('quiet_since'), payload.get('quiet_cpu') or {}
    if since is not None and at >= since:
        used = sum(max(0, seconds - before.get(p, 0)) for p, seconds in cpu.items())
        if used <= QUIET_CPU * (at - since):
            return ToolObservation(call, at - since >= QUIET_SECONDS, root)
    return ToolObservation(call, False, root, {'quiet_since': at, 'quiet_cpu': cpu})
