"""Project-scoped, revision-aware overlay on the existing Code Graph.

Keys are local to a project, e.g. field:Customer.email, symbol:auth.py#login.
Approved links run from the consumer to its dependency. No graph operation
executes source or treats a check label as permission to run a command.
"""
from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from collections import defaultdict, deque
from pathlib import Path

from .indexer import index_workspace, iter_source_files
from .store import GraphStore, workspace_key

KINDS = {"requirement", "journey", "screen", "model", "field", "endpoint",
         "symbol", "test", "ticket", "release"}
RELATIONS = {"implements", "calls", "reads", "writes", "verifies", "supersedes", "tracks"}
RESOURCE = {"field": "schema", "model": "schema", "endpoint": "api", "requirement": "rule"}


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def degraded(reason):
    return dict(status="degraded", reason=reason, resources=[], checks=[], consumers=[],
                risks=[reason], evidence=[], omissions=[reason], requires_review=True)


def _head(root):
    if not (root / ".git").exists():
        return "local"
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                   text=True, timeout=5).strip()


def _inventory(root):
    result = {}
    for name, path, *_ in iter_source_files(root):
        if path.is_symlink():
            raise ValueError(f"unresolved source alias: {name}")
        stat = path.stat()
        result[name] = [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]
    return result


def _field_links(path, text, fields, symbols):
    """Direct typed attributes are evidence. Name-only matches require review."""
    tree = ast.parse(text, filename=path)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        owner = symbols.get((fn.name, fn.lineno))
        if not owner:
            continue
        types = {arg.arg: arg.annotation.id for arg in
                 [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
                 if isinstance(arg.annotation, ast.Name)}
        stack = list(fn.body)
        while stack:
            attr = stack.pop()
            if isinstance(attr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.extend(ast.iter_child_nodes(attr))
            if not isinstance(attr, ast.Attribute) or not isinstance(attr.value, ast.Name):
                continue
            var = attr.value.id
            for model, field in fields.get(attr.attr, []):
                typed = types.get(var) == model
                if typed or (var not in types and var.casefold() == model.casefold()):
                    yield dict(src=owner, dst=field, kind="reads" if isinstance(attr.ctx, ast.Load) else "writes",
                               source=f"{path}:{attr.lineno}", method="typed-attribute" if typed else "inferred",
                               confidence=1.0 if typed else 0.5)


class ProjectGraph:
    """Use with a caller-owned GraphStore. The optional loader returns an approved snapshot."""

    def __init__(self, root, project_id, store: GraphStore, *, loader=None):
        self.root = Path(root).resolve(strict=True)
        self.project = str(project_id)
        self.ws = workspace_key(self.root)
        self.scope = f"{self.ws}/{self.project}"
        self.store = store
        self._cached = None
        if loader is None:
            from distr.core.planning.sections import approved_graph_spec
            loader = approved_graph_spec
        self.loader = loader
        store.conn.executescript("""
            CREATE TABLE IF NOT EXISTS project_facts (
                scope TEXT, type TEXT, key TEXT, data TEXT, retired TEXT,
                PRIMARY KEY(scope,type,key));
            CREATE TABLE IF NOT EXISTS project_evidence (
                scope TEXT, digest TEXT, data TEXT, PRIMARY KEY(scope,digest));
        """)

    def _facts(self, kind):
        return {key: json.loads(data) for key, data in self.store.conn.execute(
            "SELECT key,data FROM project_facts WHERE scope=? AND type=? AND retired IS NULL ORDER BY key",
            (self.scope, kind))}

    def _sync(self, kind, records, revision):
        old = self._facts(kind)
        self.store.conn.executemany(
            "UPDATE project_facts SET retired=? WHERE scope=? AND type=? AND key=?",
            [(revision, self.scope, kind, key) for key in old.keys() - records.keys()])
        self.store.conn.executemany(
            "INSERT OR REPLACE INTO project_facts VALUES (?,?,?,?,NULL)",
            [(self.scope, kind, key, encoded(data)) for key, data in records.items() if old.get(key) != data])

    def mark_stale(self):
        self._cached = None
        with self.store.conn:
            self.store.set_meta(self.scope, "stale", "1")

    def refresh(self, *, full=False):
        self.mark_stale()
        spec = self.loader(self.project)
        if str(spec["project"]) != self.project:
            raise ValueError("approval belongs to another project")
        inventory = _inventory(self.root)
        head = _head(self.root)
        stats = index_workspace(self.root, store=self.store, full=full, verify_content=True)
        files = self.store.existing_files(self.ws)
        revisions = {key: value["sha256"] for key, value in files.items()}
        watermark = digest([head, revisions, spec])
        nodes, links, omissions = {}, {}, []
        fields, by_path = defaultdict(list), defaultdict(dict)
        for item in spec["nodes"]:
            key = item["key"]
            kind, _, label = key.partition(":")
            if kind not in KINDS or not label or key in nodes or kind == "symbol":
                raise ValueError(f"invalid or duplicate planning key: {key}")
            nodes[key] = dict(item, kind=kind, revision=digest(item), id=f"{self.project}/{key}")
            if kind == "field" and "." in label:
                model, field = label.rsplit(".", 1)
                fields[field].append((model, key))

        def link(record, revision):
            edge = {"method": "approved", "confidence": 1.0, **record, "revision": revision}
            src, dst = edge["src"], edge["dst"]
            if edge["kind"] not in RELATIONS or not 0 <= edge["confidence"] <= 1:
                raise ValueError("invalid relationship")
            if src not in nodes or dst not in nodes:
                omissions.append({"src": src, "dst": dst, "reason": "missing endpoint"})
                return
            edge["uncertain"] = (not edge.get("source") or edge["confidence"] < 1
                                 or edge["method"] == "inferred")
            links[digest(edge)] = edge

        sql = self.store.conn.execute
        ids = {}
        for row in sql("SELECT * FROM symbols WHERE workspace=? ORDER BY path,start_line", (self.ws,)):
            path, name = row["path"], row["qualified_name"]
            key = f"symbol:{path}#{name}"
            ids[row["id"]] = key
            by_path[path][row["name"], row["start_line"]] = key
            nodes[key] = dict(kind="symbol", path=path, title=name, id=f"{self.project}/{key}",
                              revision=revisions[path], source=f"{path}:{row['start_line']}")
        for row in sql("SELECT * FROM edges WHERE workspace=? AND kind IN ('call','dynamic')", (self.ws,)):
            src, dst = ids.get(row["src_symbol_id"]), ids.get(row["dst_symbol_id"])
            if src and dst:
                link(dict(src=src, dst=dst, kind="calls", method="codegraph",
                          source=f"{row['path']}:{row['line']}", confidence=0.5 if row["dynamic"] else 1.0),
                     revisions[row["path"]])
        confirmed = set()
        for edge in spec["edges"]:
            link(edge, digest(edge))
            if edge.get("source") and edge.get("method", "approved") == "approved" and edge.get("confidence", 1) == 1:
                confirmed.add((edge["src"], edge["kind"], edge["dst"]))

        previous = {} if full else self._facts("attributes")
        attributes = {}
        field_revision = digest(fields)
        for path, symbols in by_path.items():
            if not fields or not path.endswith(".py"):
                continue
            version = digest([revisions[path], field_revision])
            cached = previous.get(path)
            if not cached or cached["version"] != version:
                text = (self.root / path).read_text(encoding="utf-8")
                cached = dict(version=version, edges=list(_field_links(path, text, fields, symbols)))
            attributes[path] = cached
            for edge in cached["edges"]:
                if (edge["src"], edge["kind"], edge["dst"]) in confirmed:
                    continue
                link(edge, revisions[path])

        if inventory != _inventory(self.root) or head != _head(self.root):
            raise ValueError("source changed while indexing")
        meta = dict(watermark=watermark, head=head, plan=digest(spec), inventory=inventory,
                    index=stats["index_hash"], omissions=sorted(omissions, key=encoded))
        with self.store.conn:
            self._sync("node", nodes, watermark)
            self._sync("edge", links, watermark)
            self._sync("attributes", attributes, watermark)
            self.store.set_meta(self.scope, "projection", encoded(meta))
            self.store.set_meta(self.scope, "stale", "0")
        return {"watermark": watermark, "indexed": stats["files_indexed"], "removed": stats["files_removed"]}

    def journey_edges(self, graph, reviews=None):
        """Read-only projection. Navigation evidence never grants code dependencies."""
        from distr.core.planning.journeys import project_edges
        if str(graph["project"]) != self.project:
            raise ValueError("wrong journey project")
        return list(project_edges(graph, reviews))

    def snapshot(self):
        meta = json.loads(self.store.get_meta(self.scope, "projection", "{}"))
        if not meta or self.store.get_meta(self.scope, "stale") != "0":
            raise ValueError("project graph unavailable or marked stale")
        if (self.store.get_meta(self.ws, "index_hash") != meta["index"]
                or digest(self.loader(self.project)) != meta["plan"]
                or _head(self.root) != meta["head"] or _inventory(self.root) != meta["inventory"]):
            raise ValueError("stale project graph: refresh or review a wider explicit scope")
        if self._cached is None or self._cached[0]["watermark"] != meta["watermark"]:
            nodes = self._facts("node")
            edges = list(self._facts("edge").values())
            if (self.store.get_meta(self.scope, "stale") != "0" or
                    self.store.get_meta(self.scope, "projection") != encoded(meta)):
                raise ValueError("project graph changed during query")
            self._cached = meta, nodes, edges
            self._incoming, self._outgoing = defaultdict(list), defaultdict(list)
            for edge in edges:
                if edge["kind"] != "supersedes":
                    self._outgoing[edge["src"]].append(edge)
                    self._incoming[edge["dst"]].append(edge)
        return self._cached

    def save_evidence(self, detail):
        fingerprint = digest(detail)
        with self.store.conn:
            self.store.conn.execute("INSERT OR IGNORE INTO project_evidence VALUES (?,?,?)",
                                    (self.scope, fingerprint, encoded(detail)))
        return fingerprint

    def evidence(self, key):
        row = self.store.conn.execute("SELECT data FROM project_evidence WHERE scope=? AND digest=?",
                                      (self.scope, key)).fetchone()
        if row is None:
            raise KeyError(key)
        return json.loads(row[0])


    def impact(self, refs=(), *, paths=(), read_only=False):
        return self.impact_at(self.snapshot(), refs, paths=paths, read_only=read_only)

    def impact_at(self, snapshot, refs=(), *, paths=(), read_paths=(), read_only=False):
        """Reuse one validated snapshot within a coordinator reconciliation batch."""
        if snapshot is not self._cached:
            raise ValueError("stale graph snapshot")
        meta, nodes, _ = snapshot
        if isinstance(refs, str):
            refs = [refs]
        if isinstance(paths, str):
            paths = [paths]
        selected = {key.removeprefix(self.project + "/") for key in refs}
        def file_symbols(scopes):
            return {key for key, node in nodes.items() if node.get("path") and
                    any(node["path"] == path or node["path"].startswith(path.rstrip("/") + "/")
                        for path in scopes)}
        selected.update(file_symbols(paths))
        writes = set() if read_only else set(selected)
        selected.update(file_symbols(read_paths))
        if not selected or selected - nodes.keys():
            return degraded("unknown graph subjects: " + ", ".join(sorted(selected - nodes.keys())))
        outgoing, incoming = self._outgoing, self._incoming

        # A producer owns its contract. A caller only reads it, so changes to
        # one caller do not invalidate all of the contract's other consumers.
        for key in list(writes):
            writes.update(e["dst"] for e in outgoing[key] if e["kind"] in ("implements", "writes"))
        affected = selected | writes
        queue = deque(sorted(affected))
        while queue:
            for edge in incoming[queue.popleft()]:
                if edge["src"] not in affected:
                    affected.add(edge["src"])
                    queue.append(edge["src"])
        relevant = set(affected)
        queue = deque(sorted(relevant))
        while queue:
            for edge in outgoing[queue.popleft()]:
                if edge["dst"] not in relevant:
                    relevant.add(edge["dst"])
                    queue.append(edge["dst"])
        evidence = sorted((dict(e) for k in relevant for e in outgoing.get(k, ()) if e["dst"] in relevant),
                          key=encoded)
        omissions = [e for e in meta["omissions"] if e["src"] in relevant or e["dst"] in relevant]
        risks = sorted({e["src"] + " -> " + e["dst"] for e in evidence if e["uncertain"]})
        resources, checks = [], set()
        for key in sorted(relevant):
            node = nodes[key]
            if node["kind"] in RESOURCE:
                resources.append(dict(kind=RESOURCE[node["kind"]], name=key,
                                      mode="write" if key in writes else "read"))
            if node["kind"] == "test":
                checks.add(node.get("check") or node.get("title") or key)
            labels = node.get("checks", [])
            if not isinstance(labels, list) or any(not isinstance(c, str) for c in labels):
                raise ValueError("invalid check labels")
            checks.update(labels)
        records = {k: nodes[k] for k in sorted(relevant)}
        detail = dict(project=self.project, nodes=records, edges=evidence, omissions=omissions)
        fingerprint = self.save_evidence(detail)
        return dict(status="current", project=self.project, watermark=meta["watermark"],
                    revision=fingerprint, subjects=sorted(selected), consumers=sorted(affected - selected),
                    resources=resources, checks=sorted(checks), risks=risks, omissions=omissions,
                    requires_review=bool(risks or omissions), evidence=evidence,
                    paths=sorted({n["path"] for n in records.values() if n.get("path")}))

    def gaps(self, verified=None):
        """Only a receipt for the current impact can satisfy existing work."""
        _, nodes, edges = self.snapshot()
        verified = verified or {}
        implemented, linked, tested = set(), set(), set()
        for edge in edges:
            if edge["uncertain"]:
                continue
            if edge["kind"] == "implements" and nodes[edge["dst"]]["kind"] == "requirement":
                implemented.add(edge["dst"])
                linked.add(edge["src"])
            if edge["kind"] == "verifies" and nodes[edge["src"]]["kind"] == "test":
                tested.add(edge["dst"])
        def keys(kind):
            return {k for k, n in nodes.items() if n["kind"] == kind}
        satisfied = []
        for key in sorted(implemented & tested & verified.keys()):
            result = self.impact([key])
            proof = verified[key]
            if (proof.get("receipt") and proof.get("revision") == result["revision"]
                    and not result["requires_review"]):
                satisfied.append(key)
        return dict(unimplemented=sorted(keys("requirement") - implemented),
                    unlinked_code=sorted(keys("symbol") - linked),
                    untested_journeys=sorted(keys("journey") - tested), satisfied=satisfied)
