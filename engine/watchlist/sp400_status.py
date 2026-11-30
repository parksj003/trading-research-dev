"""Lightweight OFF publication for the default production path."""
import json
from pathlib import Path

HEADER = dict(schema="sp400-observation-v1", track="SP400", observation_only=True)


def atomic_json(path, document):
    data = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return len(data)


def disable(directory):
    doc = dict(HEADER, status="off")
    atomic_json(directory / "latest.json", doc)
    return doc


if __name__ == "__main__":
    disable(Path(__file__).resolve().parent / "published" / "sp400-observation")
