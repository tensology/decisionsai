"""Project coordinator only. Workers have no handle to the learning or evaluation tables."""
import json
import sqlite3
import time
from dataclasses import asdict, dataclass

from distr.core.evals.engineering_baseline import digest


@dataclass(frozen=True)
class LearningScope:
    project: str
    category: str
    risk: str
    environment: str
    interface: str
    simulation: bool = False

    def key(self):
        if type(self.simulation) is not bool or not all(isinstance(v, str) and v.strip()
                for k, v in asdict(self).items() if k != "simulation"):
            raise ValueError("missing learning scope")
        return digest(asdict(self))


BASE = {"version": "incumbent-v1"}


class LearningLedger:
    """Mixin for EarnedAutonomyStore. All mutations run on the coordinator connection."""

    def init_learning(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS learning_trials(
                id TEXT PRIMARY KEY, scope TEXT, plan TEXT, state TEXT, packet_set TEXT, results TEXT);
            CREATE TABLE IF NOT EXISTS learning_exposed(
                family TEXT PRIMARY KEY, case_id TEXT UNIQUE, request TEXT UNIQUE, trial TEXT);
            CREATE TABLE IF NOT EXISTS learning_policies(
                seq INTEGER PRIMARY KEY, scope TEXT, trial TEXT UNIQUE, action TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS learning_runs(
                attempt TEXT PRIMARY KEY, project TEXT, scope TEXT, account TEXT, body TEXT, status TEXT);
            CREATE TABLE IF NOT EXISTS learning_followup(
                id TEXT PRIMARY KEY, attempt TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS learning_lessons(
                id TEXT PRIMARY KEY, scope TEXT, topic TEXT, body TEXT, state TEXT);
            CREATE UNIQUE INDEX IF NOT EXISTS learning_current ON learning_lessons(scope, topic)
                WHERE state='active';
        """)

    def _current(self, scope):
        row = self.conn.execute("SELECT body FROM learning_policies WHERE scope=? ORDER BY seq DESC LIMIT 1",
                                (scope.key(),)).fetchone()
        return json.loads(row[0]) if row else dict(policy=BASE, cohort=[], disabled=False)

    def policy_for(self, scope, ticket):
        state = self._current(scope)
        return state["policy"] if str(ticket) in state["cohort"] else BASE.copy()

    def propose(self, scope, change, *, maximum, objective, minimum=30, saving=.15):
        if (len(change) != 1 or not set(change) <= {"route", "context", "regression"}
                or not all(isinstance(x, str) and x.strip() for x in change.values())
                or change.get("context", "omit_retry_detail") != "omit_retry_detail"):
            raise ValueError("one bounded change required")
        if (type(maximum) is not int or maximum <= 0 or type(minimum) is not int or minimum < 30
                or not .15 <= saving <= 1 or not objective.strip()):
            raise ValueError("invalid thresholds")
        current = self._current(scope)
        incumbent = current["policy"]
        if all(incumbent.get(k) == v for k, v in change.items()):
            raise ValueError("no change")
        spec = dict(scope=asdict(scope), incumbent=incumbent, objective=objective, maximum=maximum,
                    minimum=minimum, saving=saving, parent=digest(current), created=time.time_ns(),
                    quality="no new critical miss, no fewer verified outcomes, no more escaped defects",
                    challenger=dict(incumbent, **change))
        spec["challenger"]["version"] = digest(spec)
        key = digest(spec)
        with self.conn:
            self.conn.execute("INSERT INTO learning_trials VALUES (?,?,?,'frozen',NULL,NULL)",
                              (key, scope.key(), json.dumps(spec)))
        return key

    def frozen(self, key):
        row = self.conn.execute("SELECT plan FROM learning_trials WHERE id=? AND state='frozen'", (key,)).fetchone()
        if not row or digest(json.loads(row[0])) != key:
            raise ValueError("missing or exposed trial")
        return json.loads(row[0])

    def consume(self, key, packets):
        try:
            with self.conn:
                if not self.conn.execute("""UPDATE learning_trials SET state='exposed',packet_set=?
                        WHERE id=? AND state='frozen'""", (json.dumps(packets), key)).rowcount:
                    raise ValueError("trial already exposed")
                self.conn.executemany("INSERT INTO learning_exposed VALUES (?,?,?,?)",
                    [(f, p["id"], digest(" ".join(p["request"].casefold().split())), key) for f, p in packets])
        except sqlite3.IntegrityError as exc:
            raise ValueError("replenish exposed families") from exc

    def finish(self, key, rows, report):
        with self.conn:
            if not self.conn.execute("""UPDATE learning_trials SET state=?, results=?
                    WHERE id=? AND state='exposed'""",
                    ("shadow" if report["qualified"] else "rejected",
                     json.dumps(dict(rows=rows, report=report)), key)).rowcount:
                raise ValueError("trial closed")

    def pilot(self, key, tickets, *, human, authorize):
        from distr.core.evals.learning import paired_report
        row = self.conn.execute("SELECT plan,results,packet_set FROM learning_trials WHERE id=? AND state='shadow'",
                                (key,)).fetchone()
        if (not row or not human.strip() or not isinstance(tickets, (list, tuple)) or not 1 <= len(tickets) <= 5
                or any(not isinstance(t, str) or not t.strip() for t in tickets)):
            raise ValueError("qualified shadow and limited opt-in cohort required")
        plan, results, packets = map(json.loads, row)
        expected = [(family, packet["id"], digest(packet)) for family, packet in packets]
        if expected != [(r["family"], r["id"], r["contract"]) for r in results["rows"]]:
            raise ValueError("exposure mismatch")
        scope = LearningScope(**plan["scope"])
        report = paired_report(results["rows"], plan)
        if digest(plan) != key or not report["qualified"] or report != results["report"]:
            raise ValueError("invalid evidence")
        body = dict(policy=plan["challenger"], cohort=list(tickets), human=human, evidence=digest(results),
                    previous=self._current(scope), disabled=False)
        if authorize(key, digest(body)) is not True:
            raise ValueError("human approval required")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if digest(self._current(scope)) != plan["parent"] or digest(body["previous"]) != plan["parent"]:
                raise ValueError("stale incumbent")
            self.conn.execute("INSERT INTO learning_policies(scope,trial,action,body) VALUES (?,?,'pilot',?)",
                              (scope.key(), key, json.dumps(body)))
            self.conn.execute("UPDATE learning_trials SET state='pilot' WHERE id=?", (key,))

    def rollback(self, scope, reason):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            state = self._current(scope)
            previous = state.get("previous", state)
            body = dict(previous, disabled=True, reason=reason, reverted=state["policy"]["version"])
            self.conn.execute("INSERT INTO learning_policies(scope,action,body) VALUES (?,'rollback',?)",
                              (scope.key(), json.dumps(body)))
            self.conn.execute("UPDATE learning_lessons SET state='quarantined' WHERE scope=? AND state='active'",
                              (scope.key(),))

    def start_run(self, run):
        scope = run.policy.learning
        if (scope.project != str(run.plan.project_key) or scope.project != str(run.spec.get("project_id"))
                or not run.policy.verification_suite or run.spec.get("relay_approval") != run.approval):
            raise ValueError("unapproved learning scope")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            policy = self.policy_for(scope, run.token["ticket_id"])
            if run.policy.comparison:
                policy = BASE.copy()  # comparisons keep their own frozen routing
            data = dict(scope=asdict(scope), policy=policy, ticket=run.token["ticket_id"],
                        thread=run.chat_id, approval=run.approval, suite=run.policy.verification_suite)
            self.conn.execute("INSERT INTO learning_runs VALUES (?,?,?,?,?,'abandoned')",
                              (run.attempt, scope.project, scope.key(), run.policy.account, json.dumps(data)))
        return policy

    def end_run(self, attempt, status):
        with self.conn:
            self.conn.execute("UPDATE learning_runs SET status=? WHERE attempt=?", (status, attempt))

    def follow_up(self, scope, attempt, *, kind, evidence):
        if kind not in ("correction", "defect", "critical") or not evidence.strip():
            raise ValueError("invalid follow-up")
        body = dict(kind=kind, evidence=evidence)
        with self.conn:
            if not self.conn.execute("SELECT 1 FROM learning_runs WHERE scope=? AND attempt=?",
                                     (scope.key(), attempt)).fetchone():
                raise ValueError("unknown attempt")
            self.conn.execute("INSERT OR IGNORE INTO learning_followup VALUES (?,?,?)",
                              (digest([attempt, body]), attempt, json.dumps(body)))
            self.conn.execute("""UPDATE learning_lessons SET state='quarantined'
                WHERE scope=? AND state='active' AND json_extract(body,'$.attempt')=?""", (scope.key(), attempt))

    def history(self, project, *, scope=None, window=100):
        """Read current proof state and settlements, never assume staged means verified."""
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        key = scope.key() if scope else None
        rows = self.conn.execute("""SELECT attempt,account,body,status FROM learning_runs
            WHERE project=? AND (? IS NULL OR scope=?) ORDER BY rowid DESC LIMIT ?""",
            (project, key, key, window))
        history = []
        for attempt, account, body, status in rows:
            item = json.loads(body)
            calls = []
            if "relay_calls" in tables:
                for quote, cost, outcome in self.conn.execute("""SELECT quote,settled,outcome FROM relay_calls
                        WHERE account=? AND json_extract(quote,'$.attempt')=? ORDER BY rowid""", (account, attempt)):
                    result = json.loads(outcome) if outcome else {}
                    calls.append(dict(model=result.get("actual"), status=result.get("status"),
                                      cost_microusd=cost, option=json.loads(quote).get("option")))
            proof = "relay_proofs" in tables and self.conn.execute("""SELECT id,state,body FROM relay_proofs
                WHERE attempt=? ORDER BY seq DESC LIMIT 1""", (attempt,)).fetchone()
            receipt = None
            if proof:
                candidate = json.loads(proof[2])["candidate"]
                if (proof[1] in ("verified", "landed") and candidate["attempt"] == attempt
                        and candidate["approval"] == item["approval"]
                        and candidate["policy_version"] == item["policy"]["version"]):
                    status, receipt = "verified", proof[0]
                else:
                    status = proof[1]
            alternatives = []
            if "relay_experiments" in tables:
                decision = self.conn.execute("SELECT decision FROM relay_experiments WHERE attempt=? AND account=?",
                                             (attempt, account)).fetchone()
                if decision:
                    result = json.loads(decision[0])
                    alternatives = [dict(kind=r["kind"], passed=r["passed"], reason=r.get("reason"),
                                         selected=bool(result["selected"] and result["selected"] == r.get("digest")))
                                    for r in result["options"]]
            changes = [json.loads(r[0]) for r in self.conn.execute(
                "SELECT body FROM learning_followup WHERE attempt=?", (attempt,))]
            costs = [c["cost_microusd"] for c in calls]
            history.append(dict(item, attempt=attempt, calls=calls, status=status, receipt=receipt,
                                cost_microusd=sum(costs) if costs and None not in costs else None,
                                followup=changes, alternatives=alternatives))
        return history

    def teach(self, scope, topic, text, *, attempt, confidence, expires):
        if not 0 < confidence <= 1 or not time.time() < expires < float("inf") or not text.strip():
            raise ValueError("invalid lesson")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            item = next((r for r in self.history(scope.project, scope=scope)
                         if r["attempt"] == attempt and r["receipt"] and not r["followup"]), None)
            if not item or self._current(scope)["disabled"]:
                raise ValueError("current verified evidence required")
            body = dict(topic=topic, text=text, attempt=attempt, evidence=item["receipt"],
                        confidence=confidence, expires=expires, interface=scope.interface)
            self.conn.execute("""UPDATE learning_lessons SET state='superseded'
                WHERE scope=? AND topic=? AND state='active'""", (scope.key(), topic))
            self.conn.execute("INSERT INTO learning_lessons VALUES (?,?,?,?,'active')",
                              (digest([scope.key(), body]), scope.key(), topic, json.dumps(body)))

    def lessons(self, scope, *, permitted):
        if not permitted or self._current(scope)["disabled"]:
            return []
        allowed = {r["receipt"] for r in self.history(scope.project, scope=scope)
                   if r["receipt"] and not r["followup"]}
        rows = self.conn.execute("SELECT body FROM learning_lessons WHERE scope=? AND state='active'",
                                 (scope.key(),))
        return [lesson for (body,) in rows if (lesson := json.loads(body))["topic"] in permitted
                and lesson["expires"] > time.time() and lesson["evidence"] in allowed]

    def invalidate(self, scope):
        with self.conn:
            self.conn.execute("UPDATE learning_lessons SET state='invalidated' WHERE scope=? AND state='active'",
                              (scope.key(),))

    def recommendations(self, scope, *, permitted=()):
        """Advisory only. Do not combine costs across retries, mixed routes or missing settlements."""
        groups = {}
        for item in self.history(scope.project, scope=scope):
            models = {c["model"] for c in item["calls"] if c["model"]}
            if item["cost_microusd"] is None or item["status"] == "staged":
                return []
            if len(models) != 1:
                continue
            group = groups.setdefault(models.pop(), [])
            group.append(item)
        ranked = []
        for model, items in groups.items():
            verified = sum(bool(i["receipt"]) for i in items)
            if (verified >= 30 and all(i["cost_microusd"] is not None and not i["followup"] for i in items)):
                ranked.append((sum(i["cost_microusd"] for i in items) / verified, model))
        if self._current(scope)["disabled"]:
            return []
        ranked.sort()
        proposals = []
        if len(ranked) >= 2 and ranked[0][0] < ranked[1][0]:
            proposals.append({"route": ranked[0][1]})
        for lesson in self.lessons(scope, permitted=permitted):
            topic = lesson["topic"]
            if topic == "context:omit_retry_detail":
                proposals.append({"context": "omit_retry_detail"})
            if topic.startswith("regression:") and topic.partition(":")[2].strip():
                proposals.append({"regression": topic.partition(":")[2]})
        return proposals
