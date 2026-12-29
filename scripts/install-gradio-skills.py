"""Fetch the two Gradio skills at a reviewed revision for the sync script.

The Gradio CLI fetches these files from main even when its wheel is pinned.
The sync script still runs SkillSpector before linking the pack.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import urllib.request
from pathlib import Path

REVISION = "d19d3b03c797a74136cf64cea41a0a04cbf28ed2"
BASE = f"https://raw.githubusercontent.com/gradio-app/gradio/{REVISION}/.agents/skills"
FILES = {
    "gradio/SKILL.md": "sha256:ba546991e5a0a6c3717681d3433c8e630649b91487586406947b476b534daa47",
    "gradio/references/api-signatures.md": "sha256:96c421f7a05154b17317a36421675cec24183ba327cfb9d4c4f990d8de5f7cf3",
    "gradio/references/event-listeners.md": "sha256:519fba53e4bdd03873f9f18da445ad68acca57c13eaad5a80ec09f1f6bc1d94f",
    "gradio/references/examples.md": "sha256:40ee45754aa46d7830338cb6e518904f4fbd8d9a8850fa43b4f9faf6d009e554",
    "hf-gradio/SKILL.md": "sha256:2be3bc11a4524e60a3feb0e23df26a1788c70e09779d9f893b8c92d7ff7920ea",
}


def install(root: Path) -> None:
    target = root / "third_party/gradio-skills"
    if os.path.lexists(target) or target.parent.is_symlink():
        raise SystemExit(f"Refusing to overwrite an existing pack or follow a link: {target}")
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".gradio-") as tmp:
        staged = Path(tmp) / "pack"
        for name, digest in FILES.items():
            with urllib.request.urlopen(f"{BASE}/{name}", timeout=30) as response:  # noqa: S310 - fixed HTTPS origin and pinned hashes.
                data = response.read(1024 * 1024)
            if f"sha256:{hashlib.sha256(data).hexdigest()}" != digest:
                raise SystemExit(f"Gradio checksum mismatch: {name}")
            path = staged / ".agents/skills" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        staged.rename(target)


if __name__ == "__main__":
    install(Path(__file__).resolve().parents[1])
