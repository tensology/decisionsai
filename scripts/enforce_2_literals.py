#!/usr/bin/env python3
"""Compare exact literals and the source quote without echoing their contents."""

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def check(args):
    literals = Path(args.literals_file).read_bytes().splitlines()
    quote = Path(args.quote_file).read_bytes()
    if not literals or any(not literal for literal in literals) or not quote.strip():
        raise ValueError
    missing = [line for line, literal in enumerate(literals, 1) if literal not in quote]
    result = {"literals_total": len(literals), "missing": missing, "quote_sha256": hashlib.sha256(quote).hexdigest()}
    in_transcript = True
    if args.transcript is not None:
        transcript = Path(args.transcript).read_bytes()
        in_transcript = quote in transcript
        result["quote_in_transcript"] = in_transcript
        result["transcript_sha256"] = hashlib.sha256(transcript).hexdigest()
    return int(bool(missing) or not in_transcript), result


def main():
    parser = Parser(description=__doc__, epilog="Missing literals are identified by 1-based input line number.")
    parser.add_argument("literals_file")
    parser.add_argument("quote_file")
    parser.add_argument("--transcript")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError):
        code, fields = 2, {"literals_total": None, "missing": []}
    print(("All exact matches found.", "A literal or the quote did not match.", "A required input is missing, empty or unreadable.")[code], file=sys.stderr)
    print(json.dumps({"check": "literals", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields}))
    return code


if __name__ == "__main__":
    sys.exit(main())
