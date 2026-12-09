"""Loading a release into the triple store, which runs in its own container.

Two standard protocols cover the supported stores:

* SPARQL 1.1 Update + Graph Store Protocol (Oxigraph, Apache Jena Fuseki, ...): the store is
  emptied with ``DROP ALL``, then each file is posted. Until the load ends (about 30 s for
  6 million quads on Oxigraph), queries see partial data.
* RDF4J REST API (GraphDB, RDF4J): the data are replaced inside one transaction, so
  queries see either the old or the new release: ``CLEAR ALL``, then ``ADD`` requests,
  then ``COMMIT``.

The RDF4J server, also inside GraphDB, forgets a transaction, and rolls it back, when no
request has touched it for ``rdf4j.server.txn.registry.timeout`` seconds (60 by default). A
request touches it when it starts and when it ends, not while it runs, and GraphDB holds
the other requests on a transaction (pings included) until the running one ends. One ADD of
a whole release (27 minutes for the 9.2 million quads of the CCKG on GraphDB with
rdfsplus-optimized) outlives the timeout, and the commit then fails with "transaction with
id ... not registered". So:

* N-Triples and N-Quads files are sent in chunks of ``KG_STORE_CHUNK_STATEMENTS`` lines
  (100,000 by default: about 20 s each at the rate above), one ADD per chunk, so the
  transaction is touched at least at every chunk (see ``iter_line_chunks``). Blank node
  labels are scoped to a document, and each ADD is parsed as a document: they are made
  unique to the file and sent with ``preserveNodeId=true``, so a blank node used in two
  chunks stays one node (see ``relabel_blank_nodes``). Other formats go in one ADD per
  file: convert large ones to N-Triples or N-Quads.
* Between requests, the transaction is pinged (see ``TransactionKeepAlive``). The first ping
  answers with the timeout; an ADD that takes more than half of it is logged as a warning.

Inference (``inference`` in config.json), where the store offers it:

* GraphDB: the regime is the ruleset of the repository, and inferences are materialised
  when loading. A repository with another ruleset is recreated, then loaded.
* Fuseki: the regime is set when the store starts (fuseki/entrypoint.sh reads config.json)
  on the service "kg", a Jena reasoner over the union of the graphs. Jena reasoners cache
  their deductions, so after each load the sync makes it start again from the new data.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import IO, Callable, Iterator

from . import http
from .config import StoreConfig
from .hashindex import LINE_FORMATS
from .http import with_params
from .rdffiles import LoadItem

log = logging.getLogger(__name__)

# Count of the quads in named graphs: portable across stores whose default graph is (or is
# not) the union of the named graphs.
NAMED_COUNT_QUERY = "SELECT (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } }"
DEFAULT_COUNT_QUERY = "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }"
NOT_EMPTY_QUERY = "ASK { { ?s ?p ?o } UNION { GRAPH ?g { ?s ?p ?o } } }"

#: Optional wrapper of each file's stream on its way to the store (see hashindex.py).
Tap = Callable[[LoadItem, IO[bytes]], IO[bytes]]

#: Read size when splitting line-based files (LINE_FORMATS: one statement per line) in chunks.
READ_SIZE = 1 << 20

# The tokens of an N-Triples / N-Quads line that may contain "_:" without being a blank node
# (IRIs, literals, comments), or a blank node label's "_:".
_BLANK_NODE_TOKEN = re.compile(rb'<[^>\n]*>|"(?:[^"\\\n]|\\.)*"|#[^\n]*|_:')


def iter_line_chunks(stream: IO[bytes], lines: int) -> Iterator[bytes]:
    """Read ``stream`` (only with ``read(size)``, so through a tap) and yield its content in
    pieces of ``lines`` complete lines, the last one possibly shorter."""
    parts: list[bytes] = []
    count = 0
    while data := stream.read(READ_SIZE):
        start = 0
        while True:
            need = lines - count
            found = data.count(b"\n", start)
            if found < need:
                parts.append(data[start:])
                count += found
                break
            end = start
            for _ in range(need):
                end = data.index(b"\n", end) + 1
            parts.append(data[start:end])
            yield b"".join(parts)
            parts, count, start = [], 0, end
    rest = b"".join(parts)
    if rest.strip():
        yield rest


def relabel_blank_nodes(data: bytes, prefix: bytes) -> bytes:
    """Prefix the blank node labels of N-Triples / N-Quads lines (``_:b1`` -> ``_:<prefix>b1``),
    leaving IRIs, literals and comments as they are."""
    if b"_:" not in data:
        return data

    def relabel(match: re.Match) -> bytes:
        token = match.group()
        return b"_:" + prefix if token == b"_:" else token

    lines = data.split(b"\n")
    for i, line in enumerate(lines):
        if b"_:" in line:
            lines[i] = _BLANK_NODE_TOKEN.sub(relabel, line)
    return b"\n".join(lines)


def graphdb_ruleset(inference: str) -> str:
    return "empty" if inference == "none" else inference


class Store:
    def __init__(self, config: StoreConfig, inference: str = "none"):
        self.config = config
        self.inference = inference
        # Counts and statistics are about the explicit statements.
        self.query_endpoint = config.explicit_query
        self.auth = config.auth

    def select(self, query: str, timeout: float = 600) -> list[dict]:
        return http.select(self.query_endpoint, query, auth=self.auth, timeout=timeout)

    def wait_until_up(self) -> None:
        http.wait_until_up(with_params(self.query_endpoint, query="ASK {}"), auth=self.auth)

    def is_empty(self) -> bool:
        resp = http.sparql(self.query_endpoint, NOT_EMPTY_QUERY, auth=self.auth)
        return not json.loads(resp.body)["boolean"]

    def count(self) -> int:
        named = int(self.select(NAMED_COUNT_QUERY)[0]["n"]["value"])
        # Data in the default graph only (e.g. triplesGraph "default"): count those instead.
        return named or int(self.select(DEFAULT_COUNT_QUERY)[0]["n"]["value"])

    def load(self, items: list[LoadItem], tap: Tap | None = None) -> dict:
        """Replace the content of the store with ``items``."""
        self.wait_until_up()
        started = time.monotonic()
        opener = (lambda item: tap(item, item.open())) if tap else (lambda item: item.open())
        if self.config.type == "graphdb":
            self._load_rdf4j(items, opener)
        else:
            self._load_gsp(items, opener)
            if self.config.type == "fuseki" and self.inference != "none":
                self._refresh_fuseki_inference()
        return {"triples": self.count(), "load_seconds": round(time.monotonic() - started, 1)}

    # -- Inference ---------------------------------------------------------------------------

    def check_inference(self) -> bool:
        """Whether the store serves the configured inference regime.

        GraphDB: ``False`` if the repository is missing or has another ruleset; the next load
        recreates it. Fuseki takes the regime from config.json when it starts, so a store
        started with another one is an error, solved by restarting the store.
        """
        if self.config.type == "graphdb":
            exists, ruleset = self._graphdb_repository()
            return exists and ruleset in (None, graphdb_ruleset(self.inference))
        if self.config.type == "fuseki" and self.config.inference_service:
            # fuseki/entrypoint.sh names a query endpoint of the service after the regime.
            url = with_params(f"{self.config.inference_service.rstrip('/')}/inference-{self.inference}",
                              query="ASK {}")
            try:
                http.request("GET", url, auth=self.auth, timeout=60, ok=(200,))
            except http.HTTPError as err:
                if err.status != 404:
                    raise
                raise RuntimeError(
                    f"The store does not serve inference {self.inference!r}: it reads \"inference\" from "
                    "config.json when it starts, restart it (docker compose restart store)") from None
        return True

    def _refresh_fuseki_inference(self) -> None:
        """Make Fuseki's reasoner start again from the data just loaded.

        A Jena inference graph keeps its deductions and does not see what is written through
        another service. Aborting a write transaction on it discards them (``rebind``). This
        update is refused (the union graph is read-only), which aborts it. Then a first query
        prepares the reasoner (its schema closure), here rather than on a user's query. It asks
        about one subject: an open pattern such as ``?s ?p ?o`` would make the backward engine
        table every deduction (minutes and gigabytes on millions of statements).
        """
        service = self.config.inference_service.rstrip("/")
        if not service:
            log.warning("KG_STORE_INFERENCE is not set: the reasoner may keep deductions of the previous release")
            return
        body, headers = http.form({"update": "DELETE DATA { <urn:x-kgserve:reset> <urn:x-kgserve:reset> <urn:x-kgserve:reset> }"})
        http.request("POST", f"{service}/update", body, headers, auth=self.auth, timeout=600, ok=(200, 204, 403))
        started = time.monotonic()
        try:
            http.sparql(f"{service}/sparql", "ASK { <urn:x-kgserve:warm-up> a ?class }", auth=self.auth, timeout=3600)
            log.info("Inference %s ready in %.1f s", self.inference, time.monotonic() - started)
        except Exception as err:  # noqa: BLE001 - the first user query will compute them instead
            log.warning("Inference %s: first query failed (%s)", self.inference, err)

    # -- SPARQL Update + Graph Store Protocol ------------------------------------------------

    def _load_gsp(self, items: list[LoadItem], opener: Callable[[LoadItem], IO[bytes]]) -> None:
        body, headers = http.form({"update": "DROP ALL"})
        http.request("POST", self.config.update, body, headers, auth=self.auth)
        for item in items:
            log.info("Loading %s", item.key)
            if item.format.dataset:
                url = self.config.data  # quads: graphs come from the data
            elif item.graph:
                url = with_params(self.config.data, graph=item.graph)
            else:
                url = with_params(self.config.data, default="")
            with opener(item) as stream:
                http.request("POST", url, stream, {"Content-Type": item.format.media_type}, auth=self.auth)

    # -- RDF4J REST API (GraphDB) ------------------------------------------------------------

    def _graphdb_repository(self) -> tuple[bool, str | None]:
        """Whether the repository exists, and its ruleset (``None`` if it cannot be read)."""
        server = self.config.data.rstrip("/")
        repository = self.config.repository
        listing = json.loads(http.request("GET", f"{server}/repositories", auth=self.auth,
                                          headers={"Accept": "application/sparql-results+json"}).body)
        if not any(row.get("id", {}).get("value") == repository for row in listing["results"]["bindings"]):
            return False, None
        try:
            config = json.loads(http.request("GET", f"{server}/rest/repositories/{repository}", auth=self.auth,
                                             headers={"Accept": "application/json"}, timeout=60).body)
            ruleset = (config.get("params") or {}).get("ruleset")
            ruleset = ruleset.get("value") if isinstance(ruleset, dict) else ruleset
            if isinstance(ruleset, str) and ruleset:
                return True, ruleset
        except (http.HTTPError, ValueError, AttributeError) as err:
            log.warning("Could not read the configuration of GraphDB repository %s: %s", repository, err)
            return True, None
        log.warning("No ruleset in the configuration of GraphDB repository %s", repository)
        return True, None

    def _ensure_graphdb_repository(self) -> None:
        server = self.config.data.rstrip("/")
        repository = self.config.repository
        ruleset = graphdb_ruleset(self.inference)
        exists, current = self._graphdb_repository()
        if exists and current in (None, ruleset):
            return
        if exists:
            # The ruleset of a repository is set when it is created: start again with the new one.
            log.info("Recreating GraphDB repository %s with ruleset %s (was %s)", repository, ruleset, current)
            http.request("DELETE", f"{server}/repositories/{repository}", auth=self.auth)
        else:
            log.info("Creating GraphDB repository %s with ruleset %s", repository, ruleset)
        http.request("PUT", f"{server}/repositories/{repository}",
                     GRAPHDB_REPOSITORY_TEMPLATE.format(id=repository, ruleset=ruleset).encode(),
                     {"Content-Type": "text/turtle"}, auth=self.auth)

    def _load_rdf4j(self, items: list[LoadItem], opener: Callable[[LoadItem], IO[bytes]]) -> None:
        self._ensure_graphdb_repository()
        repository = f"{self.config.data.rstrip('/')}/repositories/{self.config.repository}"
        txn = http.request("POST", f"{repository}/transactions", auth=self.auth).headers["location"]
        try:
            with TransactionKeepAlive(txn, self.auth) as keep_alive:
                http.request("PUT", with_params(txn, action="UPDATE"), b"CLEAR ALL",
                             {"Content-Type": "application/sparql-update"}, auth=self.auth)
                for index, item in enumerate(items):
                    params = {"action": "ADD"}
                    if item.graph and not item.format.dataset:
                        params["context"] = f"<{item.graph}>"
                    chunked = item.format.ext in LINE_FORMATS and self.config.chunk_statements > 0
                    with opener(item) as stream:
                        if not chunked:
                            log.info("Loading %s", item.key)
                            self._rdf4j_add(txn, params, stream, item, keep_alive, item.key)
                            continue
                        log.info("Loading %s in chunks of %d statements", item.key, self.config.chunk_statements)
                        # Blank nodes: unique to the file, kept across its chunks.
                        params["preserveNodeId"] = "true"
                        prefix = b"kgs%d_" % index
                        started, statements, number = time.monotonic(), 0, 0
                        for number, chunk in enumerate(iter_line_chunks(stream, self.config.chunk_statements), 1):
                            statements += chunk.count(b"\n")
                            self._rdf4j_add(txn, params, relabel_blank_nodes(chunk, prefix), item, keep_alive,
                                            f"{item.key} (chunk {number}, line {statements})")
                        log.info("Loaded %s: %d lines in %d chunks, %.0f s", item.key, statements, number,
                                 time.monotonic() - started)
                http.request("PUT", with_params(txn, action="COMMIT"), auth=self.auth)
        except BaseException:
            try:
                http.request("DELETE", txn, auth=self.auth)
            except Exception:  # noqa: BLE001 - best-effort rollback
                log.exception("Could not roll back transaction %s", txn)
            raise

    def _rdf4j_add(self, txn: str, params: dict[str, str], body: bytes | IO[bytes], item: LoadItem,
                   keep_alive: TransactionKeepAlive, what: str) -> None:
        started = time.monotonic()
        http.request("PUT", with_params(txn, **params), body, {"Content-Type": item.format.media_type},
                     auth=self.auth)
        elapsed = time.monotonic() - started
        log.debug("Added %s in %.1f s", what, elapsed)
        if keep_alive.timeout and elapsed > keep_alive.timeout / 2:
            if item.format.ext not in LINE_FORMATS:
                advice = "publish large files as N-Triples or N-Quads, which are sent in chunks"
            elif self.config.chunk_statements:
                advice = f"lower KG_STORE_CHUNK_STATEMENTS (now {self.config.chunk_statements})"
            else:
                advice = "set KG_STORE_CHUNK_STATEMENTS (now 0: whole files)"
            log.warning("Adding %s took %.1f s, more than half the transaction timeout (%.1f s): the transaction "
                        "may expire before the commit; %s.", what, elapsed, keep_alive.timeout, advice)


class TransactionKeepAlive:
    """Pings an RDF4J transaction while it is open, so that the server keeps it.

    The RDF4J server forgets a transaction left untouched for its timeout (see the module
    docstring). The protocol's ``PING`` touches it (as the RDF4J Java client does), and
    answers with the timeout in milliseconds (``timeout``, in seconds; ``None`` if unknown):
    the transaction is pinged at a third of it, from a thread, until the commit or rollback.
    GraphDB answers a ping only once the running request on the transaction has ended, so
    pings do not help during a long ADD: the loads keep each ADD short (chunks).
    """

    def __init__(self, txn: str, auth: tuple[str, str] | None = None):
        self.txn = txn
        self.auth = auth
        self.interval = 20.0
        self.timeout: float | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="rdf4j-txn-ping", daemon=True)

    def _ping(self) -> bytes:
        return http.request("PUT", with_params(self.txn, action="PING"), auth=self.auth, timeout=60).body

    def __enter__(self) -> TransactionKeepAlive:
        try:
            timeout_ms = int(self._ping().strip())
            self.timeout = timeout_ms / 1000
            self.interval = min(max(timeout_ms / 3000, 0.1), 20.0)
            log.debug("Transaction %s: timeout %.0f s, pinged every %.1f s", self.txn, self.timeout, self.interval)
        except (http.HTTPError, OSError, ValueError) as err:
            log.warning("Ping of transaction %s failed (%s): pinging every %.0f s", self.txn, err, self.interval)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._ping()
            except Exception as err:  # noqa: BLE001 - the next ping may succeed
                if not self._stop.is_set():
                    log.warning("Ping of transaction %s failed: %s", self.txn, err)

    def __exit__(self, *exc_info) -> None:
        self._stop.set()
        self._thread.join(timeout=1)


GRAPHDB_REPOSITORY_TEMPLATE = """\
@prefix config: <tag:rdf4j.org,2023:config/> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix graphdb: <http://www.ontotext.com/config/graphdb#> .
[] a config:Repository ;
   config:rep.id "{id}" ;
   rdfs:label "{id}" ;
   config:rep.impl [
      config:rep.type "graphdb:SailRepository" ;
      config:sail.impl [
         config:sail.type "graphdb:Sail" ;
         graphdb:ruleset "{ruleset}" ;
         graphdb:disable-sameAs "true" ;
         graphdb:query-timeout "60"
      ]
   ] .
"""
