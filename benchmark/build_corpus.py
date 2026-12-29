#!/usr/bin/env python3
"""
Build corpus.jsonl: one document per question with an accepted answer.

Three steps, each writing a file that the next one reads:
  fetch   SPARQL endpoint    -> raw.jsonl          texts as stored in the KG (resumable)
  clean   raw.jsonl          -> corpus_full.jsonl  cleaned, not truncated, with token counts
  cut     corpus_full.jsonl  -> corpus.jsonl       truncated documents, plus sample.txt

Usage:
    python build_corpus.py --limit 1000 --out data/try   # trial run on 1,000 random threads
    python build_corpus.py                               # full run, all steps
    python build_corpus.py --step cut --part-tokens 1024 # only cut the documents to the new limit, nothing is fetched again

Requires: pip install python-dotenv "tokenizers<1"
"""
from dotenv import load_dotenv

load_dotenv()  # load environment variables from .env file if present

import argparse
import html
import http.client
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path

PREFIXES = "PREFIX so: <http://stackoverflow.com/schema#>\n"
DEFAULT_GRAPH = "http://stackoverflow.com/python"
DEFAULT_TOKENIZER = "lightonai/GTE-ModernColBERT-v1"


# ---------------------------------------------------------------- helpers

def read_jsonl(path):
    with open(path, encoding="utf-8") as file:
        for line in file:
            yield json.loads(line)


def write_jsonl(path, rows):
    """Write to a temporary file first, so an interrupted run leaves no partial output."""
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", newline="\n") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(temporary, path)


def batches(items, size):
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


def percentage(part, total):
    return f"{part / total:.2%}" if total else "n/a"


def post_id(iri):
    """Stack Overflow id of a post: the number at the end of its IRI."""
    match = re.search(r"(\d+)/?$", iri)
    if not match:
        sys.exit(f"No numeric id at the end of the question IRI <{iri}>: adapt post_id()")
    return match.group(1)


# ---------------------------------------------------------------- step 1: fetch

def run_select(endpoint, query, timeout, attempts=5):
    """Run a SELECT query and return its rows as {variable: value} dictionaries."""
    request = urllib.request.Request(
        endpoint,
        data=(PREFIXES + query).encode("utf-8"),
        headers={
            "Content-Type": "application/sparql-query",
            "Accept": "application/sparql-results+json",
            "User-Agent": "build-corpus/1.0",
        },
        method="POST",
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                bindings = json.load(response)["results"]["bindings"]
            return [{name: cell["value"] for name, cell in row.items()} for row in bindings]
        except urllib.error.HTTPError as error:
            message = f"HTTP {error.code}: {error.read().decode('utf-8', 'replace')[:500]}"
            if error.code < 500 and error.code != 429:
                sys.exit(message)
        except (OSError, http.client.HTTPException, ValueError) as error:
            message = f"{type(error).__name__}: {error}"  # network error or incomplete response
        if attempt < attempts:
            print(f"  attempt {attempt} failed ({message}), retrying", file=sys.stderr)
            time.sleep(2 ** attempt)
    sys.exit(f"Giving up: {message}\nRun the same command to resume; "
             "if it is a timeout, lower --batch-size or raise --timeout.")


def list_questions(args):
    """IRIs of the questions with an accepted answer, sorted by id and cached on disk."""
    path = args.out / "questions.txt"
    if path.exists():
        return path.read_text(encoding="utf-8").split()
    print("Listing the questions with an accepted answer...")
    rows = run_select(args.endpoint, f"""\
SELECT DISTINCT ?q WHERE {{ GRAPH <{args.graph}> {{ ?q a so:QuestionWithAcceptedAnswer }} }}""",
                      args.timeout)
    if not rows:
        sys.exit(f"No questions found in graph <{args.graph}>: check the IRI")
    iris = sorted((row["q"] for row in rows), key=lambda iri: int(post_id(iri)))
    path.write_text("\n".join(iris) + "\n", encoding="utf-8")
    return iris


def threads_query(graph, iris):
    values = " ".join(f"<{iri}>" for iri in iris)
    return f"""\
SELECT ?q ?title ?question ?answer WHERE {{
  GRAPH <{graph}> {{
    VALUES ?q {{ {values} }}
    ?q so:hasTitle ?title ;
       so:hasBody ?question ;
       so:acceptedAnswer ?a .
    ?a so:hasBody ?answer .
  }}
}}"""


def explain_empty_result(args, iri):
    """The query found nothing: show what the graph really holds for one question."""
    lines = [f"No text found for the first batch. Triples of <{iri}> in the graph:"]
    rows = run_select(args.endpoint, f"SELECT ?p ?o WHERE {{ GRAPH <{args.graph}> {{ <{iri}> ?p ?o }} }} LIMIT 50",
                      args.timeout)
    lines += [f"  {row['p']}  {row['o'][:80]!r}" for row in rows]
    lines.append("Compare them with threads_query(): a predicate may have another name, "
                 "or the answers may be outside this graph.")
    sys.exit("\n".join(lines))


def drop_partial_line(path):
    """Remove an unfinished last line, left by a run that was killed while writing."""
    with open(path, "rb+") as file:
        end = file.seek(0, os.SEEK_END)
        position = end
        while position > 0:
            start = max(0, position - 65536)
            file.seek(start)
            newline = file.read(position - start).rfind(b"\n")
            if newline >= 0:
                file.truncate(start + newline + 1)
                return
            position = start
        file.truncate(0)


def fetch(args):
    if not args.endpoint:
        sys.exit("No endpoint: pass --endpoint or set QLEVER_ENDPOINT")
    iris = list_questions(args)
    print(f"Questions with accepted answer: {len(iris):,}")
    if args.limit and args.limit < len(iris): # if limit set, take a random sample of the questions to fetch
        iris = sorted(random.Random(0).sample(iris, args.limit), key=lambda iri: int(post_id(iri)))
        print(f"  random sample:                {len(iris):,}")

    path = args.out / "raw.jsonl"
    done = set()
    if path.exists():
        drop_partial_line(path) # remove a last line that was being written when the previous run was killed
        done = {row["_id"] for row in read_jsonl(path)}
    todo = [iri for iri in iris if post_id(iri) not in done] # questions that are not in raw.jsonl need to be fetched
    if done:
        print(f"  already fetched:              {len(done):,}")

    started, processed, missing, repeated = time.time(), 0, 0, 0
    with open(path, "a", encoding="utf-8", newline="\n") as file:
        for batch in batches(todo, args.batch_size): # refetching the missing questions in batches of batch_size, to avoid timeouts on large queries
            threads = {}
            for row in run_select(args.endpoint, threads_query(args.graph, batch), args.timeout):
                key = post_id(row["q"])
                if key in threads:  # more than one title, body or accepted answer: keep the first
                    repeated += 1
                    continue
                threads[key] = {"_id": key, "title": row["title"],
                                "question": row["question"], "answer": row["answer"]}
            if not threads and not done and not processed:
                explain_empty_result(args, batch[0])
            for thread in threads.values():
                file.write(json.dumps(thread, ensure_ascii=False) + "\n")
            file.flush()
            processed += len(batch)
            missing += len(batch) - len(threads)
            minutes = (time.time() - started) / processed * (len(todo) - processed) / 60
            print(f"  fetched {processed:,} / {len(todo):,}, about {minutes:.0f} min left")
    print(f"Questions without title, body or answer text: {missing:,}")
    print(f"Repeated rows ignored:                        {repeated:,}")


# ---------------------------------------------------------------- step 2: clean

# Any URL, plus Stack Overflow addresses written without http: they contain the question title.
URL = re.compile(r"""(?:https?|ftp)://[^\s<>"'`]+|\bwww\.[^\s<>"'`]+"""
                 r"""|\b(?:[\w-]+\.)*(?:stackoverflow|stackexchange)\.com/[^\s<>"'`]*""", re.IGNORECASE)
# The "Possible Duplicate" box holds the title of the linked question: drop all of it.
DUPLICATE_BOX = re.compile(r"<blockquote>(?:(?!</?blockquote>).)*?possible\s+duplicate"
                           r"(?:(?!</?blockquote>).)*</blockquote>", re.IGNORECASE | re.DOTALL)
DUPLICATE_LINE = re.compile(r"^\W*possible duplicates?(?: of)?\s*:.*$", re.IGNORECASE | re.MULTILINE)
HTML_TAG = re.compile(r"</(?:p|pre|code|a|li|ul|ol|blockquote|h[1-6]|em|strong)>", re.IGNORECASE)
BLOCK_TAGS = {"p", "pre", "div", "ul", "ol", "li", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
              "hr", "br", "table", "tr", "dl", "dt", "dd"}


class TextExtractor(HTMLParser):
    """Turn a post into plain text, keeping line breaks and indentation inside <pre>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.pre_depth = 0

    def new_line(self):
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in BLOCK_TAGS:
            self.new_line()
        if tag == "pre":
            self.pre_depth += 1
        elif tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag == "pre":
            self.pre_depth = max(0, self.pre_depth - 1)
        if tag in BLOCK_TAGS:
            self.new_line()

    def handle_data(self, data):
        if not self.pre_depth:
            data = re.sub(r"\s+", " ", data)
            if not self.parts or self.parts[-1].endswith(("\n", " ")):
                data = data.lstrip()
        if data:
            self.parts.append(data)


def clean_body(body):
    text = body.replace("\r\n", "\n")
    if HTML_TAG.search(text):  # a body without HTML is left as it is, so "a < b" is not damaged
        extractor = TextExtractor()
        extractor.feed(DUPLICATE_BOX.sub("", text))
        extractor.close()
        text = "".join(extractor.parts)
    text = DUPLICATE_LINE.sub("", text)
    text = URL.sub("", text)
    text = re.sub(r"[ \t]+$", "", text, flags=re.MULTILINE)
    return text.strip("\n")  # not strip(): a first line of code keeps its indentation


def clean_title(title):
    return re.sub(r"\s+", " ", URL.sub("", html.unescape(title))).strip()


def question_part(thread):
    return f"Title: {thread['title']}\nQuestion:\n{thread['question']}"


def answer_part(thread):
    return f"Accepted answer:\n{thread['answer']}"


def load_tokenizer(name):
    from tokenizers import Tokenizer
    if not hasattr(Tokenizer, "encode_batch"):  # removed in tokenizers 1.0
        sys.exit('This script needs the 0.x series: pip install "tokenizers<1"')
    tokenizer = Tokenizer.from_file(name) if os.path.isfile(name) else Tokenizer.from_pretrained(name)
    tokenizer.no_truncation()  # the saved settings may truncate, which would falsify the counts
    tokenizer.no_padding()
    return tokenizer


def clean(args):
    tokenizer = load_tokenizer(args.tokenizer)
    stats = Counter()

    def rows():
        for batch in batches(read_jsonl(args.out / "raw.jsonl"), 1000):
            threads = []
            for raw in batch:
                stats["read"] += 1
                stats["html"] += bool(HTML_TAG.search(raw["question"]) or HTML_TAG.search(raw["answer"]))
                thread = {"_id": raw["_id"], "title": clean_title(raw["title"]),
                          "question": clean_body(raw["question"]), "answer": clean_body(raw["answer"])}
                empty = next((name for name in ("title", "question", "answer") if not thread[name].strip()), None)
                if empty:
                    stats[f"empty {empty}"] += 1
                else:
                    threads.append(thread)
            for name, part in (("question_tokens", question_part), ("answer_tokens", answer_part)):
                encodings = tokenizer.encode_batch([part(thread) for thread in threads], add_special_tokens=False)
                for thread, encoding in zip(threads, encodings):
                    thread[name] = len(encoding.ids)
            stats["kept"] += len(threads)
            yield from threads
            if stats["read"] % 50_000 == 0:
                print(f"  cleaned {stats['read']:,}")

    write_jsonl(args.out / "corpus_full.jsonl", rows())
    print(f"Threads read:            {stats['read']:>12,}")
    print(f"  with HTML in the text: {stats['html']:>12,}  ({percentage(stats['html'], stats['read'])})")
    for name in ("title", "question", "answer"):
        print(f"  dropped, {'empty ' + name + ':':<16}{stats['empty ' + name]:>10,}")
    print(f"  kept:                  {stats['kept']:>12,}")


# ---------------------------------------------------------------- step 3: cut

def truncate(tokenizer, text, limit):
    """Cut the text itself after `limit` tokens, so that code is not altered by decoding."""
    offsets = tokenizer.encode(text, add_special_tokens=False).offsets
    return text if len(offsets) <= limit else text[:offsets[limit - 1][1]].rstrip()


def cut(args):
    tokenizer = load_tokenizer(args.tokenizer)
    limit = args.part_tokens - args.margin
    stats, seen, sample, rng = Counter(), set(), [], random.Random(0)

    def rows():
        for thread in read_jsonl(args.out / "corpus_full.jsonl"):
            if thread["_id"] in seen:
                sys.exit(f"Duplicate id {thread['_id']} in corpus_full.jsonl")
            seen.add(thread["_id"])
            long_question = thread["question_tokens"] > limit
            long_answer = thread["answer_tokens"] > limit
            question, answer = question_part(thread), answer_part(thread)
            if long_question:
                question = truncate(tokenizer, question, limit)
            if long_answer:
                answer = truncate(tokenizer, answer, limit)
            row = {"_id": thread["_id"], "title": "", "text": f"{question}\n{answer}"}

            stats["documents"] += 1
            stats["question"] += long_question
            stats["answer"] += long_answer
            stats["either"] += long_question or long_answer
            stats["tokens"] += min(thread["question_tokens"], limit) + min(thread["answer_tokens"], limit)
            stats["urls"] += bool(URL.search(row["text"]))
            if len(sample) < 20:  # reservoir sampling: 20 random documents to read by hand
                sample.append(row)
            elif (position := rng.randrange(stats["documents"])) < 20:
                sample[position] = row
            yield row

    write_jsonl(args.out / "corpus.jsonl", rows())
    with open(args.out / "sample.txt", "w", encoding="utf-8", newline="\n") as file:
        for row in sample:
            file.write(f"{'=' * 30} {row['_id']}\n{row['text']}\n\n")

    total = stats["documents"]
    print(f"Documents in corpus.jsonl:     {total:>12,}")
    print(f"Truncated at {args.part_tokens} + {args.part_tokens} tokens ({args.margin} per part kept free):")
    for label, name in (("title and question", "question"), ("accepted answer", "answer"),
                        ("at least one of the two", "either")):
        print(f"  {label + ':':<28}{stats[name]:>12,}  ({percentage(stats[name], total)})")
    if total and stats["either"] / total > 0.10:
        print(f"  -> above the 10% threshold of the plan: consider --step cut --part-tokens {args.part_tokens * 2}")
    print(f"Average tokens per document:   {stats['tokens'] / total if total else 0:>12,.0f}")
    print(f"Uncompressed ColBERT index:    {stats['tokens'] * 128 * 2 / 1e9:>12,.1f} GB  (128 numbers of 2 bytes per token)")
    print(f"Documents still with a URL:    {stats['urls']:>12,}")
    print(f"Read by hand: {args.out / 'sample.txt'}")


# ---------------------------------------------------------------- command line

def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main():
    parser = argparse.ArgumentParser(description="Build the retrieval corpus from the Stack Overflow KG.")
    parser.add_argument("--step", choices=["all", "fetch", "clean", "cut"], default="all") # specify a single step to resume an interrupted run
    parser.add_argument("--endpoint", default=os.getenv("QLEVER_ENDPOINT"),
                        help="SPARQL endpoint URL (default: $QLEVER_ENDPOINT)")
    parser.add_argument("--graph", default=DEFAULT_GRAPH, help=f"named graph to read (default: {DEFAULT_GRAPH})")
    parser.add_argument("--out", type=Path, default=Path("data/python"), help="output folder (default: data/python)")
    parser.add_argument("--limit", type=positive_int, help="fetch only a random sample of this many threads")
    parser.add_argument("--batch-size", type=positive_int, default=1000, help="questions per query (default: 1000)")
    parser.add_argument("--timeout", type=float, default=300, help="timeout in seconds per query (default: 300)")
    parser.add_argument("--tokenizer", default=DEFAULT_TOKENIZER, help="Hugging Face model or tokenizer.json file")
    parser.add_argument("--part-tokens", type=positive_int, default=512,
                        help="token limit for title + question, and again for the answer (default: 512)")
    parser.add_argument("--margin", type=int, default=4,
                        help="tokens left free in each part for the model's special tokens (default: 4)")
    args = parser.parse_args()
    if not 0 <= args.margin < args.part_tokens:
        parser.error("--margin must be between 0 and --part-tokens")

    args.out.mkdir(parents=True, exist_ok=True)
    for name, step in (("fetch", fetch), ("clean", clean), ("cut", cut)):
        if args.step in ("all", name):
            print(f"\n== {name} ==")
            step(args)


if __name__ == "__main__":
    main()
