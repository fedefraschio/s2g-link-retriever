#!/usr/bin/env python3
"""
Print diagnostic statistics about the structure of the Stack Overflow KG.

Reports the number of questions, how many have an accepted answer, the number
of so:linkedTo and so:duplicateOf links (and how many connect two posts of the
analysed graph), their average per question, and the share of questions that
have at least one of them, also among those with an accepted answer. Covers the
whole KG, or a single named graph with --graph.

Usage:
    python3 kg_diagnostics.py --endpoint <sparql-endpoint-url>
    QLEVER_ENDPOINT=<sparql-endpoint-url> python3 kg_diagnostics.py
    python3 kg_diagnostics.py --graph http://stackoverflow.com/python
"""
from dotenv import load_dotenv

load_dotenv()  # load environment variables from .env file if present

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

PREFIXES = "PREFIX so: <http://stackoverflow.com/schema#>\n"

# Each query returns a single row with a single ?count: (counted expression, graph pattern).
QUERIES = {
    "questions": ("*", "?question a so:Question"),
    "accepted": ("*", "?question a so:QuestionWithAcceptedAnswer"),
    "linkedTo": ("*", "?s so:linkedTo ?t"),
    "duplicateOf": ("*", "?s so:duplicateOf ?t"),
    # Links whose source and target are both posts of the analysed graph.
    "linkedTo_internal": ("*", "?s so:linkedTo ?t . ?s a so:Post . ?t a so:Post"),
    "duplicateOf_internal": ("*", "?s so:duplicateOf ?t . ?s a so:Post . ?t a so:Post"),
    # Questions that are the source of at least one link.
    "outgoing": ("DISTINCT ?question", """\
  ?question a so:Question .
  { ?question so:linkedTo ?t } UNION { ?question so:duplicateOf ?t }"""),
    # Questions that are the source or the target of at least one link.
    "any_direction": ("DISTINCT ?question", """\
  ?question a so:Question .
  { ?question so:linkedTo ?t } UNION { ?question so:duplicateOf ?t }
  UNION { ?s so:linkedTo ?question } UNION { ?s so:duplicateOf ?question }"""),
    # Same two counts, restricted to questions with an accepted answer.
    "accepted_outgoing": ("DISTINCT ?question", """\
  ?question a so:QuestionWithAcceptedAnswer .
  { ?question so:linkedTo ?t } UNION { ?question so:duplicateOf ?t }"""),
    "accepted_any_direction": ("DISTINCT ?question", """\
  ?question a so:QuestionWithAcceptedAnswer .
  { ?question so:linkedTo ?t } UNION { ?question so:duplicateOf ?t }
  UNION { ?s so:linkedTo ?question } UNION { ?s so:duplicateOf ?question }"""),
}


def build_query(counted, pattern, graph=None):
    """Build a count query over the whole KG, or over one named graph only."""
    if graph:
        pattern = f"GRAPH <{graph}> {{\n{pattern}\n}}"
    return f"{PREFIXES}SELECT (COUNT({counted}) AS ?count) WHERE {{\n{pattern}\n}}"


def graph_iri(value):
    """Validate a graph IRI, accepting it with or without angle brackets."""
    iri = value.strip().removeprefix("<").removesuffix(">")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^\x00-\x20<>\"{}|^`\\]+", iri):
        raise argparse.ArgumentTypeError(f"not an absolute IRI: {value!r}")
    return iri


def run_count(endpoint, query, timeout):
    request = urllib.request.Request(
        endpoint,
        data=query.encode("utf-8"),
        headers={
            "Content-Type": "application/sparql-query",
            "Accept": "application/sparql-results+json",
            "User-Agent": "kg-diagnostics/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        row = json.load(response)["results"]["bindings"][0]
    return int(row["count"]["value"])


def percentage(part, total):
    return f"{part / total:.2%}" if total else "n/a"


def average(total, count):
    return f"{total / count:.4f}" if count else "n/a"


def print_link_coverage(title, outgoing, any_direction, total, total_label):
    print(f"{title} with at least one linkedTo or duplicateOf:")
    for label, count in (("outgoing", outgoing), ("outgoing or incoming", any_direction)):
        print(f"  {label + ':':<22}{count:>12,}  ({percentage(count, total)} of {total_label})")


def print_report(counts, graph=None):
    questions = counts["questions"]
    print(f"Graph: {graph or 'whole KG'}")
    print()
    print(f"Questions:              {questions:>12,}")
    print(f"  with accepted answer: {counts['accepted']:>12,}  "
          f"({percentage(counts['accepted'], questions)} of questions)")
    print(f"linkedTo links:         {counts['linkedTo']:>12,}")
    print(f"  both posts in graph:  {counts['linkedTo_internal']:>12,}  "
          f"({percentage(counts['linkedTo_internal'], counts['linkedTo'])} of linkedTo links)")
    print(f"duplicateOf links:      {counts['duplicateOf']:>12,}")
    print(f"  both posts in graph:  {counts['duplicateOf_internal']:>12,}  "
          f"({percentage(counts['duplicateOf_internal'], counts['duplicateOf'])} of duplicateOf links)")
    print()
    print("Average links per question (all questions):")
    print(f"  linkedTo:             {average(counts['linkedTo'], questions):>12}")
    print(f"  duplicateOf:          {average(counts['duplicateOf'], questions):>12}")
    print()
    print_link_coverage("Questions", counts["outgoing"], counts["any_direction"],
                        questions, "questions")
    print()
    print_link_coverage("Questions with accepted answer", counts["accepted_outgoing"],
                        counts["accepted_any_direction"], counts["accepted"],
                        "questions with accepted answer")


def main():
    parser = argparse.ArgumentParser(description="Print diagnostic statistics about the Stack Overflow KG.")
    parser.add_argument("--endpoint", default=os.getenv("QLEVER_ENDPOINT"),
                        help="SPARQL endpoint URL (default: $QLEVER_ENDPOINT)")
    parser.add_argument("--graph", type=graph_iri,
                        help="IRI of the named graph to analyse (default: the whole KG)")
    parser.add_argument("--timeout", type=float, default=60,
                        help="timeout in seconds for each query (default: 60)")
    args = parser.parse_args()
    if not args.endpoint:
        parser.error("no endpoint: pass --endpoint or set QLEVER_ENDPOINT")

    try:
        counts = {
            name: run_count(args.endpoint, build_query(counted, pattern, args.graph), args.timeout)
            for name, (counted, pattern) in QUERIES.items()
        }
    except urllib.error.HTTPError as error:
        sys.exit(f"HTTP {error.code} from the endpoint: {error.read().decode('utf-8', 'replace')[:500]}")
    except OSError as error:  # connection errors and timeouts
        sys.exit(f"Cannot reach the endpoint: {error}")

    if args.graph and not counts["questions"]:
        sys.exit(f"No questions found in graph <{args.graph}>: check the IRI")

    print_report(counts, args.graph)


if __name__ == "__main__":
    main()
