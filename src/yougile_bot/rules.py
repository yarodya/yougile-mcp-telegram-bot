import hashlib
import re
from pathlib import Path

LINK = re.compile(r"\]\(([^)]+)\)")


def load_rules(root: Path, entry: str, context_files: str = "") -> tuple[str, str]:
    """Resolve the skill's relative Markdown dependencies, never escaping the mounted tree."""
    root = root.resolve(strict=True)
    seen: dict[str, str] = {}

    def visit(path: Path, follow_links=False):
        path = path.resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError("Rule link escapes RULES_ROOT")
        name = path.relative_to(root).as_posix()
        if name in seen:
            return
        if len(seen) >= 40:
            raise ValueError("Too many rule documents (limit 40)")
        body = path.read_text(encoding="utf-8")
        seen[name] = body
        if sum(len(x) for x in seen.values()) > 250_000:
            raise ValueError("Rule bundle exceeds 250k characters; use a curated entry file")
        if not follow_links:
            return
        for link in LINK.findall(body):
            target = link.split("#", 1)[0]
            if not target or ":" in target or not target.endswith(".md"):
                continue
            visit(path.parent / target)

    visit(root / entry, follow_links=True)
    for name in context_files.split(","):
        if name.strip():
            visit(root / name.strip())
    bundle = "\n\n".join(f"--- {name} ---\n{body}" for name, body in seen.items())
    return bundle, hashlib.sha256(bundle.encode()).hexdigest()
