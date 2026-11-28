#!/usr/bin/env python3
"""Mirror the ProjectDiscovery Chaos bug-bounty dataset into ``chaos/`` as plain text.

The Chaos dataset (https://chaos-data.projectdiscovery.io/index.json) publishes one zip
of hostnames per bug-bounty program. This script downloads every program, and writes:

- ``chaos/index.json``: the mirror's own index. ``{"schema": 1, "source": <index URL>,
  "programs": [...]}``, one entry per program, sorted by ``file``. Each entry carries the
  upstream ``name``, ``program_url``, ``platform``, ``bounty`` and ``last_updated``, the
  upstream zip as ``source_url``, ``file`` (the program's text file, relative to
  ``chaos/``) and ``count`` (the number of lines in that file).
- ``chaos/programs/<file>.txt``: the program's hostnames, one per line, stripped, with
  blank lines dropped, de-duplicated and sorted. Lines are kept otherwise as published:
  validating them as hostnames is the reader's job (prysm-core's ``ChaosDataset``).

Sorted text is stored rather than the zips because every program's ``last_updated``
moves daily: a zip is rewritten even when its hosts are unchanged, while a sorted list
changes only where a host was added or removed, so git keeps only the real changes.

File names are ASCII: a program key (the zip's basename) that is already made of
``[A-Za-z0-9._-]`` is used as is; any other key (``engel_&_völkers``) becomes an ASCII
slug plus the first 8 hex digits of the key's SHA-1, so the name is the same every run
and cannot collide with a plain key. macOS and Linux then agree on every path.

Failure handling:

- The index cannot be fetched or does not have the measured shape: nothing is written,
  exit 2.
- A program's zip cannot be downloaded or is corrupt: its previous file and index entry
  are kept (a program that never succeeded is left out), it is listed on stderr, and the
  run exits 1 after writing everything else. The daily GitHub Action marks that step
  failed but still commits what succeeded.
- A program that left the upstream index is removed with its file.

Exit codes: 0 every program mirrored; 1 at least one program failed (the rest written);
2 the index could not be read (nothing written); 64 bad arguments.

Replay: idempotent. Each run rewrites the folder from the current upstream data; two runs
against the same upstream state produce identical files.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

INDEX_URL = "https://chaos-data.projectdiscovery.io/index.json"
# The CDN answers 403 to urllib's default User-Agent (measured 2026-09-26).
USER_AGENT = "hackpanion-chaos-mirror/1"
SCHEMA = 1
_INDEX_FIELDS = ("name", "program_url", "URL", "count", "platform", "bounty", "last_updated")
_PLAIN_KEY = re.compile(r"^[A-Za-z0-9._-]+$")


def _encoded(url: str) -> str:
	"""Percent-encode the path: zip URLs can carry non-ASCII (``engel_&_völkers.zip``)."""
	parts = urlsplit(url)
	return urlunsplit(parts._replace(path=quote(parts.path, safe="/%&")))


def _get(url: str, timeout: float) -> bytes:
	request = urllib.request.Request(_encoded(url), headers={"User-Agent": USER_AGENT})
	with urllib.request.urlopen(request, timeout=timeout) as response:
		return response.read()


def program_key(zip_url: str) -> str:
	"""The zip's basename without ``.zip``: unique across the upstream index."""
	return os.path.basename(urlsplit(zip_url).path).removesuffix(".zip")


def file_name(key: str) -> str:
	"""ASCII, stable file name for a program key (see the module docstring)."""
	if _PLAIN_KEY.match(key):
		return key + ".txt"
	ascii_key = unicodedata.normalize("NFKD", key).encode("ascii", "ignore").decode()
	slug = re.sub(r"[^A-Za-z0-9._-]+", "_", ascii_key).strip("_") or "program"
	digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
	return "%s-%s.txt" % (slug, digest)


def parse_index(raw: object) -> list[dict]:
	"""Validate the decoded upstream index.

	Raises:
		ValueError: not a list, or an entry misses one of the measured fields.
	"""
	if not isinstance(raw, list):
		raise ValueError("Chaos index is %s, expected a list" % type(raw).__name__)
	for i, entry in enumerate(raw):
		if not isinstance(entry, dict):
			raise ValueError("Chaos index entry %d is %s" % (i, type(entry).__name__))
		missing = [f for f in _INDEX_FIELDS if f not in entry]
		if missing:
			raise ValueError("Chaos index entry %d lacks %s" % (i, ", ".join(missing)))
	return raw


def hosts_from_zip(body: bytes) -> list[str]:
	"""Sorted, de-duplicated, stripped non-empty lines of every ``.txt`` member.

	Raises:
		zipfile.BadZipFile: the bytes are not a zip, or a member fails its CRC.
	"""
	with zipfile.ZipFile(io.BytesIO(body)) as zf:
		bad = zf.testzip()
		if bad is not None:
			raise zipfile.BadZipFile("corrupt member %s" % bad)
		lines: set[str] = set()
		for member in zf.namelist():
			if not member.endswith(".txt"):
				continue
			text = zf.read(member).decode("utf-8", errors="replace")
			lines.update(s for s in (line.strip() for line in text.splitlines()) if s)
	return sorted(lines)


def _write_atomic(path: Path, data: bytes) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
	try:
		with os.fdopen(fd, "wb") as fh:
			fh.write(data)
		os.replace(tmp, path)
	except BaseException:
		os.unlink(tmp)
		raise


def _previous_entries(index_path: Path) -> dict[str, dict]:
	"""The last run's entries by ``source_url``; an absent index is no entries.

	Raises:
		ValueError: the previous index exists but is not this script's schema.
	"""
	if not index_path.exists():
		return {}
	data = json.loads(index_path.read_text(encoding="utf-8"))
	if not isinstance(data, dict) or data.get("schema") != SCHEMA:
		raise ValueError("%s is not a schema-%d mirror index" % (index_path, SCHEMA))
	return {e["source_url"]: e for e in data["programs"]}


def _mirror_one(entry: dict, programs_dir: Path, timeout: float) -> dict:
	"""Download one program and write its text file; return its new index entry.

	Raises:
		urllib.error.URLError, TimeoutError, OSError, zipfile.BadZipFile: the program
			could not be mirrored; nothing of it was written.
	"""
	name = file_name(program_key(str(entry["URL"])))
	hosts = [] if int(entry["count"] or 0) == 0 else hosts_from_zip(_get(entry["URL"], timeout))
	body = ("\n".join(hosts) + "\n").encode("utf-8") if hosts else b""
	_write_atomic(programs_dir / name, body)
	return {
		"name": str(entry["name"]),
		"program_url": str(entry["program_url"] or ""),
		"platform": str(entry["platform"] or ""),
		"bounty": bool(entry["bounty"]),
		"last_updated": str(entry["last_updated"] or ""),
		"source_url": str(entry["URL"]),
		"file": "programs/" + name,
		"count": len(hosts),
	}


def mirror(out_dir: Path, index_url: str, timeout: float, workers: int) -> int:
	"""Mirror the dataset into ``out_dir``; return the exit code (see the module docstring)."""
	try:
		upstream = parse_index(json.loads(_get(index_url, timeout)))
		previous = _previous_entries(out_dir / "index.json")
	except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
		print("sync-chaos: cannot read the index: %s: %s" % (type(e).__name__, e), file=sys.stderr)
		return 2

	names = [file_name(program_key(str(e["URL"]))) for e in upstream]
	duplicates = sorted(n for n, c in collections.Counter(names).items() if c > 1)
	if duplicates:
		print("sync-chaos: index maps several programs to %s" % duplicates, file=sys.stderr)
		return 2

	programs_dir = out_dir / "programs"
	entries: list[dict] = []
	failed: list[tuple[str, str]] = []
	kept_count = 0
	with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
		futures = {pool.submit(_mirror_one, e, programs_dir, timeout): e for e in upstream}
		for future in concurrent.futures.as_completed(futures):
			entry = futures[future]
			try:
				entries.append(future.result())
			except (urllib.error.URLError, TimeoutError, OSError, zipfile.BadZipFile) as e:
				failed.append((str(entry["name"]), "%s: %s" % (type(e).__name__, e)))
				kept = previous.get(str(entry["URL"]))
				if kept is not None and (out_dir / kept["file"]).exists():
					entries.append(kept)
					kept_count += 1

	entries.sort(key=lambda e: e["file"])
	listed = {e["file"] for e in entries}
	removed = 0
	if programs_dir.is_dir():
		for path in programs_dir.glob("*.txt"):
			if "programs/" + path.name not in listed:
				path.unlink()
				removed += 1
	index = {"schema": SCHEMA, "source": index_url, "programs": entries}
	_write_atomic(
		out_dir / "index.json",
		(json.dumps(index, indent=1, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
	)

	hosts = sum(e["count"] for e in entries)
	print(
		"sync-chaos: %d of %d programs mirrored, %d failed (%d kept from the last run), "
		"%d hosts listed, %d stale files removed"
		% (len(entries) - kept_count, len(upstream), len(failed), kept_count, hosts, removed)
	)
	for name, reason in sorted(failed):
		print("sync-chaos: FAILED %s: %s" % (name, reason), file=sys.stderr)
	return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
	root = Path(__file__).resolve().parents[2]
	parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
	parser.add_argument("--out", type=Path, default=root / "chaos", help="target folder (default: <repo>/chaos)")
	parser.add_argument("--index-url", default=INDEX_URL, help="upstream index (default: %(default)s)")
	parser.add_argument("--timeout", type=float, default=120.0, help="per-request timeout in seconds")
	parser.add_argument("--workers", type=int, default=8, help="parallel downloads")
	try:
		args = parser.parse_args(argv)
	except SystemExit as e:
		return 64 if e.code else 0
	if args.workers < 1:
		print("sync-chaos: --workers must be at least 1", file=sys.stderr)
		return 64
	return mirror(args.out, args.index_url, args.timeout, args.workers)


if __name__ == "__main__":
	sys.exit(main())
