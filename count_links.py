#!/usr/bin/env python3
"""
Count the so:linkedTo and so:duplicateOf links in the Stack Overflow KG.

Standalone: needs only Python 3 (no third-party packages).

Usage:
    python3 count_links.py --endpoint <sparql-endpoint-url>
    QLEVER_ENDPOINT=<sparql-endpoint-url> python3 count_links.py
"""
from dotenv import load_dotenv

load_dotenv()  # load environment variables from .env file if present

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

QUERY = """\
PREFIX so: <http://stackoverflow.com/schema#>
SELECT ?linkedTo ?duplicateOf WHERE {
  { SELECT (COUNT(*) AS ?linkedTo) WHERE { ?s1 so:linkedTo ?t1 } }
  { SELECT (COUNT(*) AS ?duplicateOf) WHERE { ?s2 so:duplicateOf ?t2 } }
}
"""


def count_links(endpoint, timeout):
    request = urllib.request.Request(
        endpoint,
        data=QUERY.encode("utf-8"),
        headers={
            "Content-Type": "application/sparql-query",
            "Accept": "application/sparql-results+json",
            "User-Agent": "count-links/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        row = json.load(response)["results"]["bindings"][0]
    return {name: int(row[name]["value"]) for name in ("linkedTo", "duplicateOf")}


def main():
    parser = argparse.ArgumentParser(description="Count so:linkedTo and so:duplicateOf links.")
    parser.add_argument("--endpoint", default=os.getenv("QLEVER_ENDPOINT"),
                        help="SPARQL endpoint URL (default: $QLEVER_ENDPOINT)")
    parser.add_argument("--timeout", type=float, default=60, help="timeout in seconds (default: 60)")
    args = parser.parse_args()
    if not args.endpoint:
        parser.error("no endpoint: pass --endpoint or set QLEVER_ENDPOINT")

    QLEVER_ENDPOINT = os.getenv("QLEVER_ENDPOINT")
    if not QLEVER_ENDPOINT:
        parser.error("no endpoint: pass --endpoint or set QLEVER_ENDPOINT")

    try:
        counts = count_links(QLEVER_ENDPOINT, args.timeout)
    except urllib.error.HTTPError as error:
        sys.exit(f"HTTP {error.code} from the endpoint: {error.read().decode('utf-8', 'replace')[:500]}")
    except OSError as error:  # connection errors and timeouts
        sys.exit(f"Cannot reach the endpoint: {error}")

    for name, count in counts.items():
        print(f"{name}: {count}")


if __name__ == "__main__":
    main()
