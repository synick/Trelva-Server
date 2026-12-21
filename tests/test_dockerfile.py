"""The image's base stays pinned, so updates download only what changed."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_base_image_is_pinned_by_digest():
    froms = re.findall(r"^FROM\s+(\S+)", (ROOT / "Dockerfile").read_text(), re.M)
    assert froms, "no FROM line"
    for ref in froms:
        assert re.search(r"@sha256:[0-9a-f]{64}$", ref), f"{ref} is not pinned by digest"
