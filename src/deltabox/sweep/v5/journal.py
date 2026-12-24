"""Append-only session journal (journal.jsonl): one JSON object per line, flushed and fsync'd per entry, so every
entry that returned is durable.  A torn last line (a crash mid-write) is skipped by read_journal and reported."""
import json
import os
import time


class Journal:
    def __init__(self, path, who):
        self.path, self.who = path, who
        self.f = open(path, "a", encoding="utf-8", newline="\n")

    def write(self, event, **fields):
        rec = {"event": event, "who": self.who, "t_perf": time.perf_counter(), "utc_ns": time.time_ns(), **fields}
        self.f.write(json.dumps(rec, default=_default) + "\n")
        self.f.flush()
        os.fsync(self.f.fileno())
        return rec

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


def _default(o):
    try:
        return o.item()
    except AttributeError:
        return str(o)


def read_journal(path):
    """(entries, torn_lines)."""
    out, torn = [], 0
    if not os.path.exists(path):
        return out, torn
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                torn += 1
    return out, torn
