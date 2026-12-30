#!/usr/bin/env python3
"""Several agents write to one manager's list at the same moment. How many updates survive?

`checked` is edited the way the managers in the benchmark did it: a short script
reads TASKS.md, changes it and writes it back. `deps` runs hotline-pin. Every
writer adds its own tasks, so nothing here conflicts and every loss is the store's.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WRITERS, EACH = 6, 10
EDIT = ("import sys,pathlib; p=pathlib.Path('TASKS.md'); "
        "s=p.read_text() if p.exists() else ''; p.write_text(s+f'- [ ] {sys.argv[1]}\\n')")


def survivors(method: str) -> int:
    with tempfile.TemporaryDirectory(prefix="pinwriters-") as desk:
        env = {**os.environ, "HOTLINE_STATE": desk}

        def writer(n: int) -> None:
            for i in range(EACH):
                argv = ([sys.executable, "-c", EDIT, f"task {n}-{i}"] if method == "checked" else
                        [sys.executable, "-m", "hotline.pinboard", "--no-sync", "--board", "m",
                         "add", f"{n}-{i}", f"task {n}-{i}"])
                subprocess.run(argv, cwd=desk, env=env, check=True, capture_output=True)

        with ThreadPoolExecutor(WRITERS) as pool:
            list(pool.map(writer, range(WRITERS)))
        store = Path(desk) / ("TASKS.md" if method == "checked" else "boards/m.json")
        text = store.read_text()
        return sum(f"task {n}-{i}\n" in text or f'"task {n}-{i}"' in text
                   for n in range(WRITERS) for i in range(EACH))


if __name__ == "__main__":
    for method in ("checked", "deps"):
        kept = [survivors(method) for _ in range(5)]
        print(f"{method}: of {WRITERS * EACH} updates kept {kept}")
