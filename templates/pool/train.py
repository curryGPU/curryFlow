"""The merge train of `ci`: the only way into the mains of the repositories it serves.

ci.json: "train": {"repos": {REPO: RULES...}, "branches": "train/", "testing": "testing/", "jobs": [JOB...], "tells": JOB, "held": {BRANCH: WHY}}

An author pushes a finished commit to the branch train/NAME and is done. The train takes the waiting branches, the oldest
first, and stacks them on the mains: a branch that does not merge goes back to its author. A branch of the same name in several
repositories is one change: together tested, together merged. The stack is tested once, by all of JOBS side by side ("of":
"train" in ci.json: they take its commits). Green: each main moves forward to exactly the tested commit, and the branches go.
Red: the stack is halved until the culprit stands alone; it goes back, the rest is merged. A job without a verdict runs again.
Branches that come meanwhile wait for the next train.

"held" are not taken, at their authors' wish. "order": [BRANCH...]: these come first, and so; the rest by age. The RULES of a repository, all optional:
  "known": [FILE...]           lists of known errors, one a line: what either side has deleted stays deleted (merge-lines), and a
                               line that a repair has made wrong is taken out by the train itself
  "lists": [PATTERN...]        files whose two sides are joined where they conflict
  "before": {FILE: BRANCH}     no other one that changes FILE is taken but behind BRANCH, in its train or a later one
  "review": {"files": [PATTERN...], "passed": {COMMIT: BRANCH}}     a branch whose own commits change such a file is taken only at a
                               commit that stands there, or on top of one

What the authors must hear is in the state's "events"; `ci train` prints them. A branch that went back is looked at again when
it has another commit.
"""
import fnmatch
import logging
import os
import re
import subprocess
import sys
import time

log = logging.getLogger("ci")
ME = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "merge train"), ("EMAIL", "train@localhost"))}
FIXED = re.compile(r"""take the line (['"])(.*)\1 out of (\S+)""")


def short(commits):
    return ", ".join(f"{r} {c[:9]}" for r, c in commits.items())


class Train:
    def __init__(self, ci, flow):
        self.ci, self.flow = ci, flow
        self.conf = ci.conf.get("train")
        self.repos = (self.conf or {}).get("repos", {})
        self.t = ci.state.setdefault("train", {"n": 0, "seen": {}, "back": {}, "groups": [], "run": None, "events": [], "merged": []})
        self.t["back"] = {b: c for b, c in self.t["back"].items() if isinstance(c, dict)}

    # -------- git, in a bare clone of each repository

    def git(self, repo, *args, ok=(0,), timeout=120, **kw):
        bare = os.path.join(self.ci.dir, f"train-{repo}.git")
        if not os.path.isdir(bare):
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        with open(os.path.join(bare, "info", "attributes"), "w") as f:      # lists that only grow: both sides' lines stay
            f.write("".join(f"{x} merge=union\n" for x in self.repos[repo].get("lists", [])) + "".join(f"{x} merge=lines\n" for x in self.repos[repo].get("known", [])))
        driver = os.path.join(os.path.dirname(os.path.realpath(__file__)), "merge-lines")
        args = ("-c", f"merge.lines.driver={sys.executable} {driver} %O %A %B", *args)
        env = {**os.environ, **ME, **kw.pop("env", {}), "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15"}
        r = subprocess.run(["git", "--git-dir", bare, *args], capture_output=True, text=True, timeout=timeout, env=env, **kw)
        if r.returncode not in ok:
            raise OSError(f"{repo}: git {args[2]}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r

    def remote(self, repo, *args):
        """git ARGS with "URL" for the repository, tried three times: GitHub does not always answer."""
        url = self.ci.pool["projects"][repo]["repo"]
        for i in range(3):
            try:
                return self.git(repo, *(url if a == "URL" else a for a in args))
            except (OSError, subprocess.TimeoutExpired) as e:
                if i == 2:
                    raise OSError(str(e)[:300])
                time.sleep(3)

    def main(self, repo):
        return self.remote(repo, "ls-remote", "URL", "refs/heads/main").stdout.split()[0]

    # -------- what waits

    def look(self):
        """{repository: main}, and {branch: {repository: commit}} of what waits."""
        mains, there = {}, {}
        for r in self.repos:
            refs = {ref[11:]: sha for sha, ref in (x.split("\t") for x in self.remote(r, "ls-remote", "URL", "refs/heads/main", f"refs/heads/{self.conf['branches']}*").stdout.splitlines())}
            mains[r] = refs.pop("main")
            for b, c in refs.items():
                there.setdefault(b, {})[r] = c
        now, seen = int(time.time()), self.t["seen"]
        for b in [b for b in seen if b not in there]:
            del seen[b]
        for b in there:
            seen.setdefault(b, now)
        for b in [b for b, c in self.t["back"].items() if there.get(b) != c]:
            del self.t["back"][b]
        return mains, {b: there[b] for b in sorted(there, key=lambda b: (seen[b], b)) if b not in self.t["back"] and b not in self.conf.get("held", {})}

    def event(self, what, text, **more):
        log.info("train %s: %s: %s", self.t["n"], what, text[:300])
        self.t["events"] = [*self.t["events"], {"at": int(time.time()), "train": self.t["n"], "what": what, "text": text, **more}][-200:]

    def send_back(self, what, branch, commits, text):
        self.t["back"][branch] = commits
        r, c = next(iter(commits.items()))
        self.event(what, text, branch=branch, commits=commits, author=self.git(r, "log", "-1", "--format=%an | %s", c).stdout.strip())

    def behind(self, branch, commits, mains, ahead):
        """Whether this branch waits: for its review, or for another one that goes first."""
        waits = None
        for r, commit in commits.items():
            rules, review = self.repos[r].get("before", {}), self.repos[r].get("review", {})
            rules = {f: b for f, b in rules.items() if b not in (branch, *ahead) and not any(s["branch"] == b for m in self.t["merged"] for s in m["stack"])}
            if not rules and not review:
                continue
            # What its own commits change, a merge only where it resolved something: not those in main, nor those named as reviewed
            # that it stands on. What it has of another waiting branch counts, or a change would come in unread with its neighbour.
            read = [x for x in (self.git(r, "rev-parse", "-q", "--verify", f"{c}^{{commit}}", ok=(0, 1, 128)).stdout.strip() for c in review.get("passed", {})) if x]
            changes = lambda *known: sorted(set(self.git(r, "log", "--cc", "--name-only", "--format=", commit, "--not", mains[r], *known).stdout.split("\n")) - {""})
            changed = changes(*read)
            waits = waits or (next((f"{f} is for {b} first" for f, b in rules.items() if f in changes()), None) if rules else None)
            if commit not in read:
                waits = next((f"{commit[:9]} changes {f} and is not named as reviewed" for f in changed for p in review.get("files", []) if fnmatch.fnmatch(f, p)), waits)
                # Where every file needs it, so does every commit: one that a named commit stands on may be held for a reason of its own.
                if review.get("files") == ["*"]:
                    waits = waits or f"{commit[:9]} is not named as reviewed"
        if waits and self.t.setdefault("waits", {}).get(branch) != waits:
            self.event("waits", f"{branch}: {waits}", branch=branch, commits=commits)
        self.t.setdefault("waits", {})[branch] = waits
        return bool(waits)

    # -------- a train

    def couple(self):
        mains, waiting = self.look()
        groups = self.t["groups"] = [g for g in ([b for b in g if b in waiting] for g in self.t["groups"]) if g]
        first = {b for r in self.repos.values() for b in r.get("before", {}).values()}
        order = self.conf.get("order", [])
        take = groups[0] if groups else sorted(waiting, key=lambda b: (b not in first, order.index(b) if b in order else len(order)))
        if not take:
            return
        for r in {r for b in take for r in waiting[b]}:
            self.remote(r, "fetch", "-q", "--no-tags", "URL", "+refs/heads/main:refs/heads/main", f"+refs/heads/{self.conf['branches']}*:refs/heads/{self.conf['branches']}*")
        ahead = []
        for b in take:
            if not self.behind(b, waiting[b], mains, ahead):
                ahead.append(b)
        take = ahead
        if not take:
            return
        self.t["n"] += 1
        tips, stack = dict(mains), []
        for b in take:
            new, bad = {}, None
            for r, c in waiting[b].items():
                tip = tips[r]
                if self.git(r, "merge-base", "--is-ancestor", c, tip, ok=(0, 1)).returncode == 0:
                    continue
                if self.git(r, "merge-base", "--is-ancestor", tip, c, ok=(0, 1)).returncode == 0:
                    new[r] = c
                    continue
                m = self.git(r, "merge-tree", "--write-tree", "--name-only", "--no-messages", tip, c, ok=(0, 1))
                tree, *files = m.stdout.splitlines()
                if m.returncode:
                    bad = f"{b} ({r} {c[:9]}) does not merge with main" + (f" and {', '.join(s['branch'] for s in stack)}" if stack else "") + f": {', '.join(x for x in files if x)}. Rebase it on main and push the branch again"
                    break
                new[r] = self.git(r, "commit-tree", tree, "-p", tip, "-p", c, "-m", f"Merge {b}").stdout.strip()
            if bad:
                self.send_back("conflict", b, waiting[b], bad)
            elif not new:
                self.send_back("nothing new", b, waiting[b], f"{b} is in main already")
            else:
                tips.update(new)
                r, c = next(iter(waiting[b].items()))
                stack.append({"branch": b, "commits": waiting[b], "title": self.git(r, "log", "-1", "--format=%s", c).stdout.strip()})
        if not stack:
            return
        moved = {r: c for r, c in tips.items() if c != mains[r]}
        for r, c in moved.items():
            self.remote(r, "push", "-q", "-f", "URL", f"{c}:refs/heads/{self.conf['testing']}{self.t['n']}")
        self.t["run"] = {"n": self.t["n"], "base": {r: mains[r] for r in moved}, "tips": moved, "stack": stack, "at": int(time.time()), "repairs": 0,
                         "commits": {**{r: self.ci.state["heads"].get(r) for r in self.ci.repos}, **tips}}
        log.info("train %s: %s: %s", self.t["n"], short(moved), ", ".join(s["branch"] for s in stack))

    def commits(self):
        return (self.t["run"] or {}).get("commits") or {}

    def ended(self):
        """{job: its last run} of those that have ended for this train, and what of them is red. A run that somebody cancelled, or
        that has a part without a verdict, or no part, says nothing: its "last" may be of other commits. The job runs again."""
        run, jobs = self.t["run"], self.ci.state["jobs"]
        done = {}
        for j in self.conf["jobs"]:
            last = jobs[j].get("last") or {}
            if jobs[j].get("phase") or not last.get("commits") or any(run["commits"].get(r) != c for r, c in last["commits"].items()):
                continue
            if last.get("cancelled") or not last.get("parts") or any(p["state"] not in ("ok", "open", "flaky", "skip", "fail") for p in last["parts"].values()):
                log.info("train %s: %s has no verdict%s, once more", run["n"], j, " (cancelled)" if last.get("cancelled") else "")
                jobs[j].update(last=None, due=None)
                continue
            done[j] = last
        return done, [(j, k, p) for j, l in done.items() for k, p in l["parts"].items() if p["state"] == "fail"]

    def restack(self):
        """`ci restack [BRANCH...]`: ends the train that runs, and the next one has exactly these, or everything that waits."""
        path = os.path.join(self.ci.dir, "restack")
        if not os.path.exists(path) or getattr(self.ci, "outdated", bool)():        # the new version does it, with the new rules
            return
        with open(path) as f:
            names = [b if b.startswith(self.conf["branches"]) else self.conf["branches"] + b for b in f.read().split()]
        os.unlink(path)
        self.stop(self.conf["jobs"])
        for j in self.conf["jobs"]:
            self.ci.state["jobs"][j].update(last=None)
        for b in names:
            self.t["back"].pop(b, None)
        self.t["groups"] = [names] if names else []
        if self.t["run"]:
            self.leave()
        log.info("train: stacked anew by hand: %s", ", ".join(names) or "what waits")

    def step(self):
        if not self.conf:
            return
        self.restack()
        run = self.t["run"]
        if not run:                         # "hold": {"couple": WHY}: no new one, while other repositories are between two states
            return None if self.ci.conf.get("hold", {}).get("couple") else self.couple()
        done, red = self.ended()
        if not red and self.early():
            return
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
                code, _, err = self.flow("cancel", f"{s['place'][0]}:{s['id']}")
                if code:
                    log.warning("train: %s is not cancelled and holds its slot: %s", j, err)
            s.update(phase=None, due=None, now=None)

    def logs(self, red):
        out = {}
        for j in {j for j, _, _ in red}:
            l = self.ci.state["jobs"][j]["last"]
            out[j] = self.flow("log", f"{l['where'].split('/')[0]}:{l['id']}", "-n", "4000")[1]
        return out

    def known(self, red):
        """[(repository, file, line)] when all that is red are entries of a list of known errors which are right now."""
        return self.wrong_entries("\n".join(self.logs(red).values()), {b for _, _, p in red for b in p["bad"]})

    def wrong_entries(self, text, bad):
        lines = {(line, f) for _, line, f in FIXED.findall(text)}
        found = [(r, f, line) for line, f in lines for r in self.repos if f in self.repos[r].get("known", [])]
        return found if bad and len(lines) >= len(bad) and len(found) == len(lines) else []

    def early(self):
        """A job that still runs and whose only failures are such entries: the train need not wait for its end to take them out."""
        for j in self.conf["jobs"]:
            s = self.ci.state["jobs"][j]
            if s.get("phase") == "run" and "fail" in (s.get("now") or {}).values():
                text = self.flow("log", f"{s['place'][0]}:{s['id']}", "-n", "4000")[1]
                lines = self.wrong_entries(text, set(re.findall(r"^CI-BAD \S+ (.*)$", text, re.M)))
                if lines and self.repair(lines=lines):
                    self.stop(self.conf["jobs"])
                    return True
        return False

    def repair(self, red=(), lines=None):
        run, lines = self.t["run"], lines or self.known(red)
        if not lines or run["repairs"] >= 2:
            return False
        gone = 0
        for r in sorted({r for r, _, _ in lines}):
            index, tip, count = {"GIT_INDEX_FILE": os.path.join(self.ci.dir, "train.index")}, run["commits"][r], 0
            self.git(r, "read-tree", tip, env=index)
            files = sorted({f for x, f, _ in lines if x == r})
            for f in files:
                out = {line for x, g, line in lines if (x, g) == (r, f)}
                text = self.git(r, "show", f"{tip}:{f}").stdout.splitlines(keepends=True)
                left = [x for x in text if x.rstrip("\n") not in out and not any(x.startswith(o + "|") for o in out)]
                count += len(text) - len(left)
                blob = self.git(r, "hash-object", "-w", "--stdin", input="".join(left)).stdout.strip()
                self.git(r, "update-index", "--cacheinfo", f"100644,{blob},{f}", env=index)
            if not count:
                continue
            tree = self.git(r, "write-tree", env=index).stdout.strip()
            new = self.git(r, "commit-tree", tree, "-p", tip, "-m", f"Known errors that are repaired: {count} lines out of {', '.join(files)}").stdout.strip()
            self.remote(r, "push", "-q", "-f", "URL", f"{new}:refs/heads/{self.conf['testing']}{run['n']}")
            run["base"].setdefault(r, tip)
            run["tips"][r] = run["commits"][r] = new
            gone += count
        if not gone:
            return False
        run["repairs"] += 1
        log.info("train %s: %s lines of known errors taken out, again as %s", run["n"], gone, short(run["tips"]))
        return True

    def red(self, red):
        run, groups = self.t["run"], self.t["groups"]
        names = [s["branch"] for s in run["stack"]]
        rest = [g for g in groups if g[0] not in names]
        what = "; ".join(f"{k}: {', '.join(p['bad'][:12]) or 'fails'}" for _, k, p in red)
        if len(names) == 1:
            s, text = run["stack"][0], self.logs(red)
            said = [x for t in text.values() for x in t.splitlines() if re.match(r"\S*(FAIL|error)\b", x) or re.search(r": (fail|timeout|crash|hang): ", x)][:8]
            self.send_back("red", s["branch"], s["commits"], f"{s['branch']} ({short(s['commits'])}) alone on main ({short(run['base'])}) is red: {what}\n" + "\n".join(x[:300] for x in said))
            self.t["groups"] = rest
        else:
            half = (len(names) + 1) // 2
            self.t["groups"] = [names[:half], names[half:], *rest]
            self.event("halved", f"{', '.join(names)} together are red: {what}; now {', '.join(names[:half])} first")
        self.leave()

    def leave(self):
        run, self.t["run"] = self.t["run"], None
        for r in run["tips"]:
            try:
                self.remote(r, "push", "-q", "URL", f":refs/heads/{self.conf['testing']}{run['n']}")
            except OSError:
                pass

    @staticmethod
    def slower(done):
        """What the jobs say of cycles (a part REPO/cycles with NAME=BEFORE-NOW or NAME=untimed), for whoever reads that the train is in."""
        said = []
        for name, value in (w.split("=", 1) for l in done.values() for k, p in l["parts"].items() if k.endswith("/cycles") for w in p.get("with") or []):
            before, _, now = value.partition("-")
            said.append(f"{name} {before} -> {now} (+{int(now) / int(before) - 1:.0%})" if now else f"{name} has no cycles")
        behind = [f"{n} {v}x" for n, v in sorted((w.split("=", 1) for l in done.values() for k, p in l["parts"].items() if k.endswith("/cycles-of-release") for w in p.get("with") or []), key=lambda x: -float(x[1]))]
        return ("; SLOWER by a tenth or more than the main before: " + ", ".join(said) if said else "") + ("; cycles over those of the last release: " + ", ".join(behind) if behind else "")

    def arrive(self, done):
        run = self.t["run"]
        mains = {r: self.main(r) for r in run["tips"]}
        foreign = {r: c for r, c in mains.items() if c not in (run["base"][r], run["tips"][r])}
        if foreign:
            self.event("foreign push", "; ".join(f"{r}: main went from {run['base'][r][:9]} to {c[:9]} without the train" for r, c in foreign.items()) + "; what was tested is stacked again on it", commits=foreign)
            return self.leave()
        for r, c in run["tips"].items():
            if mains[r] != c:
                self.remote(r, "push", "-q", "URL", f"{c}:refs/heads/main")
                if self.main(r) != c:
                    raise OSError(f"{r}: main did not move")
        now = int(time.time())
        for s in run["stack"]:
            for r, c in s["commits"].items():
                self.git(r, "push", "-q", f"--force-with-lease=refs/heads/{s['branch']}:{c}", self.ci.pool["projects"][r]["repo"], f":refs/heads/{s['branch']}", ok=(0, 1, 128))
        self.ci.state["heads"].update(run["tips"])
        times = {j: l["secs"] for j, l in done.items()}
        self.t["merged"] = [*self.t["merged"], {"n": run["n"], "tips": run["tips"], "commits": run["commits"], "at": now, "secs": now - run["at"], "jobs": times, "stack": run["stack"]}][-50:]
        self.event("merged", f"{', '.join(s['branch'] for s in run['stack'])}: main of {short(run['tips'])}, {(now - run['at']) / 60:.0f} min ({', '.join(f'{j} {t / 60:.0f}' for j, t in times.items())})" + self.slower(done), commits=run["tips"])
        tells = self.ci.state["jobs"].get(self.conf.get("tells"))      # the job that stood for these mains before: the page, and the jobs "of" it
        if tells is not None:
            first = next(iter(done.values()))
            tells.update(prev=tells.get("last"), last={**first, "commits": run["commits"], "at": now, "parts": {k: p for l in done.values() for k, p in l["parts"].items()}},
                         green={"at": now, "commits": run["commits"]})
        self.t["groups"] = [g for g in self.t["groups"] if g[0] not in [s["branch"] for s in run["stack"]]]
        self.leave()

    def view(self):
        run = self.t["run"]
        return {"run": run and {k: run[k] for k in ("n", "tips", "stack", "at")}, "back": self.t["back"], "waiting": [b for b in self.t["seen"] if b not in self.t["back"] and b not in [s["branch"] for s in (run or {}).get("stack", [])]],
                "groups": self.t["groups"], "merged": self.t["merged"][-3:]}
