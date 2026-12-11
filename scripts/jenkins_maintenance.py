#!/usr/bin/env python3
"""Record, stop and relaunch Jenkins builds around a controller shutdown.

  jenkins_maintenance.py record   -o builds.json
  jenkins_maintenance.py stop     builds.json [--kill]
  jenkins_maintenance.py relaunch builds.json [--queue] [--dry-run]

Credentials come from a jenkins-job-builder ini ([jenkins] user/password/url).
"""
import argparse
import base64
import configparser
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_INI = "~/.jenkins_jobs_jenkins.ceph.com.ini"
BUILD_TREE = ("building,result,timestamp,number,url,"
              "actions[parameters[name,value],causes[shortDescription]]")
QUEUE_TREE = ("items[id,why,inQueueSince,task[name,url],"
              "actions[parameters[name,value]]]")
EXEC_TREE = ("computer[displayName,"
             "executors[currentExecutable[url]],"
             "oneOffExecutors[currentExecutable[url]]]")


class Jenkins:
    def __init__(self, ini):
        cp = configparser.ConfigParser()
        if not cp.read(os.path.expanduser(ini)):
            sys.exit("cannot read %s" % ini)
        j = cp["jenkins"]
        self.base = j.get("url", "https://jenkins.ceph.com").rstrip("/")
        token = "%s:%s" % (j["user"], j["password"])
        self.auth = "Basic " + base64.b64encode(token.encode()).decode()

    def call(self, path, data=None, post=False):
        url = path if path.startswith("http") else self.base + path
        if data is not None:
            data = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(
            url, data=data, method="POST" if post or data else "GET")
        req.add_header("Authorization", self.auth)
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                # nginx rate limit
                if e.code == 429 and attempt < 4:
                    time.sleep(5 * (attempt + 1))
                    continue
                return e.code, e.read()

    def get_json(self, path, tree):
        code, body = self.call(
            "%s/api/json?tree=%s" % (path.rstrip("/"), urllib.parse.quote(tree)))
        if code != 200:
            sys.exit("GET %s: HTTP %s" % (path, code))
        return json.loads(body)


def parameters(actions):
    """Return (params, names of parameters whose value the API hides)."""
    params, hidden = {}, []
    for a in actions or []:
        for p in a.get("parameters") or []:
            if "value" not in p or p["value"] is None:
                hidden.append(p["name"])
            elif isinstance(p["value"], bool):
                params[p["name"]] = "true" if p["value"] else "false"
            else:
                params[p["name"]] = str(p["value"])
    return params, hidden


def job_path(url):
    """https://host/job/a/job/b/12/ -> ('/job/a/job/b', 'a/b', 12)"""
    path = urllib.parse.urlparse(url).path.rstrip("/")
    m = re.match(r"^(.*)/(\d+)$", path)
    if not m:
        return None
    jp = m.group(1)
    name = "/".join(urllib.parse.unquote(s)
                    for s in jp.split("/job/")[1:])
    return jp, name, int(m.group(2))


def record(jk, args):
    urls = set()
    for c in jk.get_json("/computer", EXEC_TREE)["computer"]:
        for kind in ("executors", "oneOffExecutors"):
            for e in c.get(kind) or []:
                x = e.get("currentExecutable") or {}
                if x.get("url"):
                    urls.add(x["url"])
    running = []
    for url in sorted(urls):
        jp = job_path(url)
        if not jp:
            continue
        b = jk.get_json(jp[0] + "/%d" % jp[2], BUILD_TREE)
        if not b.get("building"):
            continue
        params, hidden = parameters(b.get("actions"))
        causes = [c["shortDescription"] for a in b.get("actions") or []
                  for c in a.get("causes") or []]
        running.append({
            "job": jp[1], "job_path": jp[0], "number": jp[2], "url": url,
            "started": b["timestamp"], "causes": causes,
            "params": params, "hidden_params": hidden,
            # matrix configuration runs are restarted through their parent
            "matrix_child": "=" in jp[0],
        })
    queue = []
    for i in jk.get_json("/queue", QUEUE_TREE)["items"]:
        task = i.get("task") or {}
        if not task.get("url"):
            continue
        params, hidden = parameters(i.get("actions"))
        tp = urllib.parse.urlparse(task["url"]).path.rstrip("/")
        queue.append({
            "id": i["id"], "job": task.get("name"), "job_path": tp,
            "since": i["inQueueSince"], "why": i.get("why"),
            "params": params, "hidden_params": hidden,
        })
    out = {"recorded": int(time.time() * 1000), "jenkins": jk.base,
           "running": running, "queue": queue}
    with open(args.output, "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
    for r in running:
        print("running %s #%d %s" % (r["job"], r["number"], r["params"]))
    print("%d running, %d queued -> %s" % (len(running), len(queue), args.output))


def stop(jk, args):
    rec = json.load(open(args.file))
    todo = [r for r in rec["running"] if not r["matrix_child"]]
    for verb in ["stop"] + (["term", "kill"] if args.kill else []):
        for r in todo:
            code, _ = jk.call("%s/%d/%s" % (r["job_path"], r["number"], verb),
                              post=True)
            print("%s %s #%d: HTTP %s" % (verb, r["job"], r["number"], code))
        deadline = time.time() + args.wait
        while todo and time.time() < deadline:
            time.sleep(10)
            todo = [r for r in todo if jk.get_json(
                "%s/%d" % (r["job_path"], r["number"]), "building")["building"]]
        if not todo:
            break
    for r in todo:
        print("STILL BUILDING %s #%d" % (r["job"], r["number"]))
    sys.exit(1 if todo else 0)


def same_params(a, b):
    """Jenkins drops parameters a job does not define, so compare the rest."""
    return all(a[k] == b[k] for k in set(a) & set(b)) and bool(a) == bool(b)


def started_since(jk, job_path_, params, since):
    """True if the job already has a newer build with the same parameters."""
    # allBuilds: "builds" stops at 100, and a drained queue can start more
    tree = "allBuilds[number,timestamp,actions[parameters[name,value]]]{0,500}"
    for b in jk.get_json(job_path_, tree).get("allBuilds") or []:
        if b["timestamp"] <= since:
            break
        if same_params(parameters(b.get("actions"))[0], params):
            return b["number"]
    return None


def relaunch(jk, args):
    rec = json.load(open(args.file))
    current = record_queue(jk)
    items = [("running", r) for r in rec["running"] if not r["matrix_child"]]
    if args.queue:
        items += [("queued", q) for q in rec["queue"]]
    for kind, r in items:
        label = "%s %s%s" % (kind, r["job"],
                             " #%d" % r["number"] if "number" in r else "")
        if any(q["job_path"] == r["job_path"]
               and same_params(q["params"], r["params"]) for q in current):
            print("skip %s: in the queue" % label)
            continue
        since = r.get("started", rec["recorded"])
        dup = started_since(jk, r["job_path"], r["params"], since)
        if dup:
            print("skip %s: build #%d already has these parameters" % (label, dup))
            continue
        if r["hidden_params"]:
            print("note %s: job defaults used for %s"
                  % (label, ",".join(r["hidden_params"])))
        if args.dry_run:
            print("would start %s %s" % (label, r["params"]))
            continue
        if r["params"]:
            code, _ = jk.call(r["job_path"] + "/buildWithParameters", r["params"])
        else:
            code, _ = jk.call(r["job_path"] + "/build", post=True)
        print("start %s: HTTP %s" % (label, code))


def record_queue(jk):
    out = []
    for i in jk.get_json("/queue", QUEUE_TREE)["items"]:
        task = i.get("task") or {}
        if task.get("url"):
            out.append({
                "job_path": urllib.parse.urlparse(task["url"]).path.rstrip("/"),
                "params": parameters(i.get("actions"))[0]})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ini", default=DEFAULT_INI)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("record", help="save running builds and the queue")
    p.add_argument("-o", "--output", required=True)
    p.set_defaults(fn=record)
    p = sub.add_parser("stop", help="abort the recorded running builds")
    p.add_argument("file")
    p.add_argument("--kill", action="store_true",
                   help="escalate to term, then kill, for builds that ignore stop")
    p.add_argument("--wait", type=int, default=120,
                   help="seconds to wait after each request (default 120)")
    p.set_defaults(fn=stop)
    p = sub.add_parser("relaunch", help="start the recorded builds again")
    p.add_argument("file")
    p.add_argument("--queue", action="store_true",
                   help="also start recorded queue items missing from the queue")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=relaunch)
    args = ap.parse_args()
    args.fn(Jenkins(args.ini), args)


if __name__ == "__main__":
    main()
