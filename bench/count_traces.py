"""Count traces and spans one service sent to Jaeger in the last hour: count_traces SERVICE [URL]"""

import datetime
import json
import sys
import urllib.parse
import urllib.request


def count(service: str, base: str = "http://jaeger:16686") -> dict[str, int]:
    now = datetime.datetime.now(datetime.UTC)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    query = urllib.parse.urlencode(
        {
            "query.service_name": service,
            "query.start_time_min": (now - datetime.timedelta(hours=1)).strftime(fmt),
            "query.start_time_max": (now + datetime.timedelta(minutes=1)).strftime(fmt),
            "query.num_traces": 10_000,  # the most Jaeger will return
        }
    )
    with urllib.request.urlopen(f"{base}/api/v3/traces?{query}") as r:
        text = r.read().decode()
    ids: set[str] = set()
    spans = 0
    decoder, i = json.JSONDecoder(), 0
    while i < len(text):  # one or more concatenated JSON documents
        doc, i = decoder.raw_decode(text, i)
        while i < len(text) and text[i].isspace():
            i += 1
        for rs in doc.get("result", doc).get("resourceSpans", []):
            for scope in rs["scopeSpans"]:
                for span in scope["spans"]:
                    ids.add(span["traceId"])
                    spans += 1
    return {"traces": len(ids), "spans": spans}


if __name__ == "__main__":
    print(json.dumps(count(*sys.argv[1:])))
