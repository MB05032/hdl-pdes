#!/usr/bin/env python3
"""Runs the programs of several dies at the same time, connected: they exchange messages through rings in shared memory (HDLPDES_LINK, see
tools/boundary.py), and for each pair of computers tools/relay.cpp keeps the rings at both ends the same. tools/autosplit.py uses it (connect,
dies --apart).

  run(dies, env, hosts)      a run, from here
  command(host, cmd, say)    any other command on another computer
  tools/connect.py           what both start there: its job is the first line of stdin, and if stdin ends before the job does, it stops everything

The computers have to have the same files under the same names, and start a command from here without asking: with ssh, or with what HDLPDES_RSH
names instead (it gets the host and one command line). The relays connect to the hosts by the same names, to ports from HDLPDES_PORT on
(default: chosen at random, 20000 to 30000), one for each pair.
"""
import contextlib
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Failed(Exception):
    "Program number .die (None: something between them) ended with .code; what it wrote to stderr."

    def __init__(self, die, code, text):
        super().__init__(text)
        self.die, self.code = die, code


def relay():
    exe, src = os.path.join(ROOT, "build", "relay"), [os.path.join(ROOT, "tools", x) for x in ("relay.cpp", "wire.h")]
    if not os.path.exists(exe) or os.path.getmtime(exe) < max(map(os.path.getmtime, src)):
        new = f"{exe}.{os.getpid()}"
        subprocess.run(["g++", "-std=c++20", "-O2", "-pthread", src[0], "-o", new], check=True)
        os.rename(new, exe)
    return exe


def part(job, stop):
    """The programs of one computer and its relays, until all have ended, one has failed or the event stop comes:
    [(exit code, None if it was stopped because of something else, stdout, stderr)]."""
    shm = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()
    for x in os.listdir(shm):                    # (what a run has left there that was killed: it takes memory)
        if (m := re.match(r"hdlpdes\.(\d+)\.", x)) and not os.path.exists(f"/proc/{m[1]}"):
            shutil.rmtree(os.path.join(shm, x), ignore_errors=True)
    rings = tempfile.mkdtemp(prefix=f"hdlpdes.{os.getpid()}.", dir=shm)
    free = len(os.sched_getaffinity(0)) >= sum(d["threads"] for d in job["dies"]) + len(job["relays"])
    ps = []
    try:
        for cmd, cpus in [(d["cmd"], d["threads"]) for d in job["dies"]] + [([job["relay"], rings, *r], 1) for r in job["relays"]]:
            out = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
            env = {**os.environ, "HDLPDES_LINK": rings, "HDLPDES_CPUS": str(cpus if free else 0), "HDLPDES_RUN": job["run"], **job["env"]}
            ps.append((subprocess.Popen(cmd, cwd=job["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=out[0], stderr=out[1]), out))
        while not stop.is_set() and (codes := [p.poll() for p, _ in ps]) and None in codes and not any(codes):
            time.sleep(0.01)
        codes = [p.poll() for p, _ in ps]
    finally:
        for p, _ in ps:
            p.kill()
            p.wait()
        shutil.rmtree(rings, ignore_errors=True)
    for _, out in ps:
        for f in out:
            f.seek(0)
    return [(c, *(f.read() for f in out)) for c, (_, out) in zip(codes, ps)]


def start(host, job):
    "main() on another computer, with its job."
    p = subprocess.Popen([*shlex.split(os.environ.get("HDLPDES_RSH") or "ssh"), host, f"exec python3 {shlex.quote(os.path.abspath(__file__))}"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    with contextlib.suppress(BrokenPipeError):   # (what went wrong is on stderr)
        p.stdin.write(json.dumps(job) + "\n")
        p.stdin.flush()
    return p


def end(p):
    with contextlib.suppress(BrokenPipeError):
        p.stdin.close()
    return p.wait()


def settings():
    return {k: v for k, v in os.environ.items() if k.startswith("HDLPDES_")}


def command(host, cmd, say):
    """Runs a command on another computer, in the same directory and with the same settings (HDLPDES_*). say: gets every line that it prints. Returns
    its exit code."""
    p = start(host, {"cmd": cmd, "cwd": os.getcwd(), "env": settings()})
    try:
        for x in p.stdout:
            say(x)
    finally:
        code = end(p)
    return code


def remote(host, job, stop):
    "part() on another computer."
    p = start(host, job)
    try:
        text = []
        t = threading.Thread(target=lambda: text.append(p.stdout.read()))
        t.start()
        while t.is_alive() and not stop.is_set():
            t.join(0.01)
        code = end(p)                            # (it stops its programs, if they have not ended)
        t.join()
        return json.loads(text[0]) if text[0] else [(code or 1, "", f"{host}: nothing came back from there")]
    finally:
        p.kill()
        p.wait()


def run(dies, env, hosts=None):
    """One run of the programs of all dies: [(stdout, stderr)]. dies: [{"cmd", "threads", "gives", "needs"}], the last two are the numbers of the channels to
    other dies and from them. env: more of the environment, for all of them. hosts: the computer of each die (default: all here)."""
    hosts = hosts or [None] * len(dies)
    jobs, port = {}, int(os.environ.get("HDLPDES_PORT") or random.randrange(20000, 30000))
    env, tag = {**settings(), **env}, f"{random.getrandbits(64):016x}"
    for h in hosts:
        jobs[h] = jobs.get(h) or {"cwd": os.getcwd(), "env": env, "run": tag, "dies": [d for d, x in zip(dies, hosts) if x == h], "relays": []}
    for i, x in enumerate(jobs):
        for y in list(jobs)[i + 1:]:
            there, back = ([c for d in jobs[p]["dies"] for c in d["gives"] if any(c in e["needs"] for e in jobs[q]["dies"])] for p, q in ((x, y), (y, x)))
            if there or back:
                jobs[x]["relays"].append([",".join(there), ",".join(back), str(port)])
                jobs[y]["relays"].append([",".join(back), ",".join(there), str(port), x.split("@")[-1]])
                jobs[x]["relay"] = jobs[y]["relay"] = relay()
                port += 1
    stop, out = threading.Event(), {}

    def one(h):
        try:
            out[h] = part(jobs[h], stop) if h is None else remote(h, jobs[h], stop)
        finally:
            if any(c for c, *_ in out.get(h, [(1,)])):
                stop.set()
    ts = [threading.Thread(target=one, args=(h,)) for h in jobs]
    try:
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    finally:
        stop.set()
    at = {h: [i for i, x in enumerate(hosts) if x == h] for h in jobs}
    got = [(i, *r) for h in jobs for i, r in zip(at[h] + [None] * len(jobs[h]["relays"]), out.get(h, ()))]
    bad = sorted((i is None, c, i, e) for i, c, _, e in got if c)
    if bad or len(got) < len(dies):
        raise Failed(*(bad[0][2], bad[0][1], bad[0][3]) if bad else (None, 1, "stopped"))
    return [(o, e) for i, _, o, e in sorted(x for x in got if x[0] is not None)]


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))                      # (not without the finally clauses)
    job, stop = json.loads(sys.stdin.readline()), threading.Event()
    threading.Thread(target=lambda: (os.read(0, 1), stop.set()), daemon=True).start()
    if "cmd" not in job:
        return json.dump(part(job, stop), sys.stdout)
    p = subprocess.Popen(job["cmd"], cwd=job["cwd"], env={**os.environ, **job["env"]}, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, start_new_session=True)
    while p.poll() is None and not stop.is_set():
        time.sleep(0.05)
    if p.returncode is None:
        os.killpg(p.pid, signal.SIGTERM)
    sys.exit(p.wait())


if __name__ == "__main__":
    main()
