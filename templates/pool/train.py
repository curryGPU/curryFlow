"""The merge train of `ci`: the only way into a repository's main.

ci.json: "train": {"repo": R, "branches": "train/", "testing": "testing/", "jobs": [JOB...], "known": [FILE...], "tells": JOB}

"held": {BRANCH: WHY} are not taken, at their authors' wish. "review": {"files": [PATTERN...], "passed": {COMMIT: BRANCH}}: a branch
that changes such a file is taken only at a commit that stands there. "lists": [PATTERN...]: files whose two sides are joined
where they conflict.

An author pushes a finished commit to the branch train/NAME and is done. The train takes the waiting branches, the oldest
first, and stacks them on main: a branch that does not merge goes back to its author. The stack is tested once, by all of
JOBS side by side ("of": "train" in ci.json: they take its commits). Green: main moves forward to exactly the tested commit,
and the branches go. Red: the stack is halved until the culprit stands alone; it goes back, the rest is merged. Branches that
come meanwhile wait for the next train. A line of a list of known errors (FILE) that a repair has made wrong is taken out by
the train itself.

What the authors must hear is in the state's "events"; `ci train` prints them. A branch that went back is looked at again when
it has another commit.
"""
import fnmatch
import logging
import os
import re
import subprocess
import time

log = logging.getLogger("ci")
ME = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "merge train"), ("EMAIL", "train@localhost"))}
FIXED = re.compile(r"""take the line (['"])(.*)\1 out of (\S+)""")


class Train:
    def __init__(self, ci, flow):
        self.ci, self.flow = ci, flow
        self.conf = ci.conf.get("train")
        self.t = ci.state.setdefault("train", {"n": 0, "seen": {}, "back": {}, "groups": [], "run": None, "events": [], "merged": []})

    # -------- git, in a bare clone of its own

    def git(self, *args, ok=(0,), timeout=120, **kw):
        bare = os.path.join(self.ci.dir, f"train-{self.conf['repo']}.git")
        if not os.path.isdir(bare):
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        with open(os.path.join(bare, "info", "attributes"), "w") as f:      # lists that only grow: both sides' lines stay
            f.write("".join(f"{x} merge=union\n" for x in self.conf.get("lists", [])))
        env = {**os.environ, **ME, **kw.pop("env", {}), "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15"}
        r = subprocess.run(["git", "--git-dir", bare, *args], capture_output=True, text=True, timeout=timeout, env=env, **kw)
        if r.returncode not in ok:
            raise OSError(f"git {args[0]}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r

    def remote(self, *args):
        """git ARGS with "URL" for the repository, tried three times: GitHub does not always answer."""
        url = self.ci.pool["projects"][self.conf["repo"]]["repo"]
        for i in range(3):
            try:
                return self.git(*(url if a == "URL" else a for a in args))
            except (OSError, subprocess.TimeoutExpired) as e:
                if i == 2:
                    raise OSError(str(e)[:300])
                time.sleep(3)

    # -------- what waits

    def look(self):
        """main, and {branch: commit} of what waits."""
        refs = {ref[11:]: sha for sha, ref in (x.split("\t") for x in self.remote("ls-remote", "URL", "refs/heads/main", f"refs/heads/{self.conf['branches']}*").stdout.splitlines())}
        main = refs.pop("main")
        now, seen = int(time.time()), self.t["seen"]
        for b in [b for b in seen if b not in refs]:
            del seen[b]
        for b in refs:
            seen.setdefault(b, now)
        for b in [b for b, c in self.t["back"].items() if refs.get(b) != c]:
            del self.t["back"][b]
        return main, {b: refs[b] for b in sorted(refs, key=lambda b: (seen[b], b)) if b not in self.t["back"] and b not in self.conf.get("held", {})}

    def event(self, what, text, **more):
        log.info("train %s: %s: %s", self.t["n"], what, text[:300])
        self.t["events"] = [*self.t["events"], {"at": int(time.time()), "train": self.t["n"], "what": what, "text": text, **more}][-200:]

    def send_back(self, what, branch, commit, text):
        self.t["back"][branch] = commit
        author = self.git("log", "-1", "--format=%an | %s", commit).stdout.strip()
        self.event(what, text, branch=branch, commit=commit, author=author)

    # -------- a train

    def couple(self):
        main, waiting = self.look()
        groups = self.t["groups"] = [g for g in ([b for b in g if b in waiting] for g in self.t["groups"]) if g]
        first = set(self.conf.get("before", {}).values())
        take = groups[0] if groups else sorted(waiting, key=lambda b: b not in first)
        if not take:
            return
        self.remote("fetch", "-q", "--no-tags", "URL", "+refs/heads/main:refs/heads/main", f"+refs/heads/{self.conf['branches']}*:refs/heads/{self.conf['branches']}*")
        take = [b for b in take if not self.behind(b, waiting[b], main)]
        if not take:
            return
        self.t["n"] += 1
        tip, stack = main, []
        for b in take:
            c = waiting[b]
            if self.git("merge-base", "--is-ancestor", c, tip, ok=(0, 1)).returncode == 0:
                self.event("nothing new", f"{b} is in main already", branch=b, commit=c)
                self.t["back"][b] = c
                continue
            if self.git("merge-base", "--is-ancestor", tip, c, ok=(0, 1)).returncode == 0:
                tip = c
            else:
                r = self.git("merge-tree", "--write-tree", "--name-only", "--no-messages", tip, c, ok=(0, 1))
                tree, *files = r.stdout.splitlines()
                if r.returncode:
                    files = ", ".join(x for x in files if x)
                    self.send_back("conflict", b, c, f"{b} ({c[:9]}) does not merge with main" + (f" and {', '.join(s['branch'] for s in stack)}" if stack else "") + f": {files}. Rebase it on main and push the branch again")
                    continue
                tip = self.git("commit-tree", tree, "-p", tip, "-p", c, "-m", f"Merge {b}").stdout.strip()
            stack.append({"branch": b, "commit": c, "title": self.git("log", "-1", "--format=%s", c).stdout.strip()})
        if not stack:
            return
        self.remote("push", "-q", "-f", "URL", f"{tip}:refs/heads/{self.conf['testing']}{self.t['n']}")
        heads = self.ci.state["heads"]
        self.t["run"] = {"n": self.t["n"], "base": main, "tip": tip, "stack": stack, "at": int(time.time()), "repairs": 0,
                         "commits": {**{r: heads.get(r) for r in self.ci.repos}, self.conf["repo"]: tip}}
        log.info("train %s: %s on %s: %s", self.t["n"], tip[:9], main[:9], ", ".join(s["branch"] for s in stack))

    def behind(self, branch, commit, main):
        """Whether this branch waits, for its review or for another one: "before": {FILE: BRANCH} in ci.json. Until BRANCH is merged no other one that
        changes FILE is taken."""
        rules = {f: b for f, b in self.conf.get("before", {}).items() if b != branch and not any(s["branch"] == b for m in self.t["merged"] for s in m["stack"])}
        review = self.conf.get("review", {})
        # What its own commits change, a merge only where it resolved something: not those in main, nor those named as reviewed that
        # it stands on. What it has of another waiting branch counts, or a change would come in unread with its neighbour.
        read = [r for r in (self.git("rev-parse", "-q", "--verify", f"{c}^{{commit}}", ok=(0, 1, 128)).stdout.strip() for c in review.get("passed", {})) if r]
        changed = sorted(set(self.git("log", "--cc", "--name-only", "--format=", commit, "--not", main, *read).stdout.split("\n")) - {""})
        waits = next((f"{f} is for {b} first" for f, b in rules.items() if f in changed), None)
        if not any(commit.startswith(c) for c in review.get("passed", {})):
            waits = next((f"{commit[:9]} changes {f} and is not named as reviewed" for f in changed for p in review.get("files", []) if fnmatch.fnmatch(f, p)), waits)
        if waits and self.t.setdefault("waits", {}).get(branch) != waits:
            self.event("waits", f"{branch}: {waits}", branch=branch, commit=commit)
        self.t.setdefault("waits", {})[branch] = waits
        return bool(waits)

    def commits(self):
        return (self.t["run"] or {}).get("commits") or {}

    def ended(self):
        """{job: its last run} of those that have ended for this train, and what of them is red. A run that somebody cancelled, or
        that has a part without a verdict, or no part, says nothing: its "last" may be of other commits. The job runs again."""
        run, jobs = self.t["run"], self.ci.state["jobs"]
        done = {}
        for j in self.conf["jobs"]:
            last = jobs[j].get("last") or {}
            if jobs[j].get("phase") or (last.get("commits") or {}).get(self.conf["repo"]) != run["tip"]:
                continue
            if last.get("cancelled") or not last.get("parts") or any(p["state"] not in ("ok", "open", "flaky", "skip", "fail") for p in last["parts"].values()):
                log.info("train %s: %s has no verdict%s, once more", run["n"], j, " (cancelled)" if last.get("cancelled") else "")
                jobs[j].update(last=None, due=None)
                continue
            done[j] = last
        return done, [(j, k, p) for j, l in done.items() for k, p in l["parts"].items() if p["state"] == "fail"]

    def step(self):
        if not self.conf:
            return
        run = self.t["run"]
        if not run:                         # "hold": {"couple": WHY}: no new one, while other repositories are between two states
            return None if self.ci.conf.get("hold", {}).get("couple") else self.couple()
        done, red = self.ended()
        if red and any(b.startswith("did not run") for _, _, p in red for b in p["bad"]):       # the machines' doing: once more
            for j, _, _ in red:
                self.ci.state["jobs"][j].update(last=None)
            return
        if red:
            if len(done) < len(self.conf["jobs"]) and (self.known(red) or len(run["stack"]) == 1):
                return                          # the other jobs may have more to say to the author, or more lines to take out
            self.stop([j for j in self.conf["jobs"] if j not in done])
            if self.repair(red):
                return
            self.red(red)
        elif all(j in done for j in self.conf["jobs"]):
            self.arrive(done)

    def stop(self, jobs):
        for j in jobs:
            s = self.ci.state["jobs"][j]
            if s.get("phase") and s.get("id"):
                self.flow("cancel", f"{s['place'][0]}:{s['id']}")
            s.update(phase=None, due=None, now=None)

    def logs(self, red):
        out = {}
        for j in {j for j, _, _ in red}:
            l = self.ci.state["jobs"][j]["last"]
            out[j] = self.flow("log", f"{l['where'].split('/')[0]}:{l['id']}", "-n", "4000")[1]
        return out

    def known(self, red):
        """Whether all that is red are entries of a list of known errors which are right now."""
        lines = [m for text in self.logs(red).values() for m in FIXED.findall(text)]
        bad = {b for _, _, p in red for b in p["bad"]}
        return lines if bad and len(set(lines)) >= len(bad) and all(f in self.conf.get("known", []) for _, _, f in lines) else []

    def repair(self, red):
        run, lines = self.t["run"], self.known(red)
        if not lines or run["repairs"] >= 2:
            return False
        index = {"GIT_INDEX_FILE": os.path.join(self.ci.dir, "train.index")}
        self.git("read-tree", run["tip"], env=index)
        gone = 0
        for f in {f for _, _, f in lines}:
            out = {x for _, x, g in lines if g == f}
            text = self.git("show", f"{run['tip']}:{f}").stdout.splitlines(keepends=True)
            left = [x for x in text if x.rstrip("\n") not in out and not any(x.startswith(o + "|") for o in out)]
            gone += len(text) - len(left)
            blob = self.git("hash-object", "-w", "--stdin", input="".join(left)).stdout.strip()
            self.git("update-index", "--cacheinfo", f"100644,{blob},{f}", env=index)
        if not gone:
            return False
        tree = self.git("write-tree", env=index).stdout.strip()
        tip = self.git("commit-tree", tree, "-p", run["tip"], "-m", f"Known errors that are repaired: {gone} lines out of {', '.join(sorted({f for _, _, f in lines}))}").stdout.strip()
        self.remote("push", "-q", "-f", "URL", f"{tip}:refs/heads/{self.conf['testing']}{run['n']}")
        run.update(tip=tip, repairs=run["repairs"] + 1, commits={**run["commits"], self.conf["repo"]: tip})
        log.info("train %s: %s lines of known errors taken out, again as %s", run["n"], gone, tip[:9])
        return True

    def red(self, red):
        run, groups = self.t["run"], self.t["groups"]
        names = [s["branch"] for s in run["stack"]]
        rest = [g for g in groups if g[0] not in names]
        what = "; ".join(f"{k}: {', '.join(p['bad'][:12]) or 'fails'}" for _, k, p in red)
        if len(names) == 1:
            s, text = run["stack"][0], self.logs(red)
            said = [x for t in text.values() for x in t.splitlines() if re.match(r"\S*(FAIL|error)\b", x) or re.search(r": (fail|timeout|crash|hang): ", x)][:8]
            self.send_back("red", s["branch"], s["commit"], f"{s['branch']} ({s['commit'][:9]}) alone on main {run['base'][:9]} is red: {what}\n" + "\n".join(x[:300] for x in said))
            self.t["groups"] = rest
        else:
            half = (len(names) + 1) // 2
            self.t["groups"] = [names[:half], names[half:], *rest]
            log.info("train %s: red: %s; halved", run["n"], what[:300])
        self.leave()

    def leave(self):
        run, self.t["run"] = self.t["run"], None
        try:
            self.remote("push", "-q", "URL", f":refs/heads/{self.conf['testing']}{run['n']}")
        except OSError:
            pass

    def arrive(self, done):
        run = self.t["run"]
        main, _ = self.look()
        if main != run["base"]:
            self.event("foreign push", f"main went from {run['base'][:9]} to {main[:9]} without the train; what was tested is stacked again on it", commit=main)
            return self.leave()
        self.remote("push", "-q", "URL", f"{run['tip']}:refs/heads/main")
        if self.look()[0] != run["tip"]:
            raise OSError("main did not move")
        now = int(time.time())
        for s in run["stack"]:
            self.git("push", "-q", f"--force-with-lease=refs/heads/{s['branch']}:{s['commit']}", self.ci.pool["projects"][self.conf["repo"]]["repo"], f":refs/heads/{s['branch']}", ok=(0, 1, 128))
        self.ci.state["heads"][self.conf["repo"]] = run["tip"]
        times = {j: l["secs"] for j, l in done.items()}
        self.t["merged"] = [*self.t["merged"], {"n": run["n"], "tip": run["tip"], "at": now, "secs": now - run["at"], "jobs": times, "stack": run["stack"]}][-50:]
        self.event("merged", f"{', '.join(s['branch'] for s in run['stack'])}: main is {run['tip'][:9]}, {(now - run['at']) / 60:.0f} min ({', '.join(f'{j} {t / 60:.0f}' for j, t in times.items())})", commit=run["tip"])
        tells = self.ci.state["jobs"].get(self.conf.get("tells"))      # the job that stood for this main before: the page, and the jobs "of" it
        if tells is not None:
            first = next(iter(done.values()))
            tells.update(prev=tells.get("last"), last={**first, "commits": run["commits"], "at": now, "parts": {k: p for l in done.values() for k, p in l["parts"].items()}},
                         green={"at": now, "commits": run["commits"]})
        self.t["groups"] = [g for g in self.t["groups"] if g[0] not in [s["branch"] for s in run["stack"]]]
        self.leave()

    def view(self):
        run = self.t["run"]
        return {"run": run and {k: run[k] for k in ("n", "tip", "stack", "at")}, "back": self.t["back"], "waiting": [b for b in self.t["seen"] if b not in self.t["back"] and b not in [s["branch"] for s in (run or {}).get("stack", [])]],
                "groups": self.t["groups"], "merged": self.t["merged"][-3:]}
