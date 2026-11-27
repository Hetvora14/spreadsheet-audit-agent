"""Syntax/reference-integrity check for ontology/core.ttl.

Not a design validator — it proves the Turtle is well-formed and that every
class/property name used in a subClassOf/domain/range/onProperty/
someValuesFrom/subPropertyOf position is actually declared somewhere else
in the file (catches a typo'd class name that silently created a new,
disconnected term instead of referencing the intended one). It does NOT
check whether the ontology's DESIGN is good, complete, or grounded — that
stays a manual review (see ontology_eval/ for the competency questions),
since nothing in this repo runs an OWL reasoner.

Requires rdflib (see ontology/requirements.txt); not a dependency of
structured_agent/ — install only when checking this file.

Run: pip install -r ontology/requirements.txt && python3 ontology/validate.py
"""
from __future__ import annotations

import os
import sys

try:
    import rdflib
    from rdflib import OWL, RDF, RDFS
except ImportError:
    print("rdflib not installed — run: pip install -r ontology/requirements.txt")
    sys.exit(1)

CORE = rdflib.Namespace("https://w3id.org/municipal-spreadsheet-audit/core#")
TTL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core.ttl")

DECLARING_TYPES = (
    OWL.Class, OWL.ObjectProperty, OWL.DatatypeProperty,
    OWL.FunctionalProperty, OWL.NamedIndividual,
)
REFERENCING_PREDICATES = (
    RDFS.subClassOf, RDFS.domain, RDFS.range,
    OWL.onProperty, OWL.someValuesFrom, RDFS.subPropertyOf,
)


def validate(path: str = TTL_PATH) -> bool:
    graph = rdflib.Graph()
    try:
        graph.parse(path, format="turtle")
    except Exception as exc:
        print("PARSE ERROR: %s - %s" % (type(exc).__name__, exc))
        return False
    print("Parsed OK - %d triples" % len(graph))

    declared = {s for s, _, o in graph.triples((None, RDF.type, None))
                if o in DECLARING_TYPES}
    referenced = set()
    for predicate in REFERENCING_PREDICATES:
        for subject, _, obj in graph.triples((None, predicate, None)):
            for term in (subject, obj):
                if isinstance(term, rdflib.URIRef) and str(term).startswith(str(CORE)):
                    referenced.add(term)
    undeclared = sorted(t for t in referenced if t not in declared)

    counts = {}
    for _, _, o in graph.triples((None, RDF.type, None)):
        counts[o] = counts.get(o, 0) + 1
    for kind in (OWL.Class, OWL.ObjectProperty, OWL.DatatypeProperty,
                 OWL.NamedIndividual, OWL.Restriction):
        print("%s: %d" % (str(kind).rsplit("#", 1)[-1], counts.get(kind, 0)))

    if undeclared:
        print("\nReferenced-but-never-declared terms: %d" % len(undeclared))
        for term in undeclared:
            print(" - %s" % term)
        return False
    print("\nNo undeclared references - every used term is declared somewhere.")
    return True


if __name__ == "__main__":
    # Optional path arg so a work-in-progress file (e.g. a from-scratch rebuild
    # under ontology/regrounding/) can be checked before it replaces core.ttl.
    target = sys.argv[1] if len(sys.argv) > 1 else TTL_PATH
    sys.exit(0 if validate(target) else 1)
