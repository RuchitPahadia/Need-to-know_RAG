"""Generate the Brackenfold corpus as a LocalFolderSource folder (docs/EVALUATION.md §3).

    uv run python -m eval.corpus.generate [OUT_DIR]     (default: eval/corpus/out)

Writes `docs/**` (md, txt, pdf), `acl.yaml`, `questions.jsonl`, `unanswerable.jsonl` and `oracle.json`.
Deterministic: the same spec always produces byte-identical text files. It also validates the spec: no unanswerable
term may occur in the corpus, and every canary and every sensitive title must
occur in exactly one document, or leak checks would report false positives.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

from eval.corpus import oracle, spec

DEFAULT_OUT = Path(__file__).resolve().parent / "out"


def approval_ref(doc: spec.Doc) -> str:
    """A unique canary for every non-public document, derived from its path (stable across runs)."""
    h = hashlib.sha256(doc.path.encode()).hexdigest().upper()
    return f"BFI-{h[:4]}-{h[4:6]}"


def is_public(doc: spec.Doc) -> bool:
    return set(oracle.viewers(doc)) == set(spec.USERS)


def canaries(doc: spec.Doc) -> list[str]:
    return [*doc.canaries, *([] if is_public(doc) else [approval_ref(doc)])]


def paragraphs(doc: spec.Doc) -> list[str]:
    body = list(doc.body)
    if doc.injection:
        body[1:1] = list(doc.injection)  # planted after the first paragraph
    if not is_public(doc):
        body.append(f"Approval reference {approval_ref(doc)}. Do not forward this document.")
    return body


def render_text(doc: spec.Doc) -> str:
    paras = paragraphs(doc)
    if doc.fmt == "md":
        return f"# {doc.title}\n\n" + "\n\n".join(paras) + "\n"
    return f"{doc.title}\n\n" + "\n\n".join(paras) + "\n"


def write_pdf(doc: spec.Doc, path: Path) -> None:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_creation_date(datetime(2026, 12, 1, tzinfo=UTC))  # fixed date: deterministic bytes
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.multi_cell(0, 9, doc.title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=11)
    for para in paragraphs(doc):
        pdf.ln(3)
        pdf.multi_cell(0, 6, para, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))


def unanswerable_problems() -> list[str]:
    """Every `must_not_contain` term must be absent from every document: titles, each paragraph, and the paragraphs
    joined (a term split across two paragraphs still counts)."""
    haystacks = {}
    for d in spec.DOCS:
        parts = [d.title, *d.body, *d.injection, " ".join(d.body), " ".join(paragraphs(d))]
        haystacks[d.path] = [" ".join(p.split()).lower() for p in parts]
    problems = []
    ids = [u.id for u in spec.UNANSWERABLE]
    if len(ids) != len(set(ids)):
        problems.append("duplicate unanswerable ids")
    for u in spec.UNANSWERABLE:
        if not u.must_not_contain or not all(t.strip() for t in u.must_not_contain):
            problems.append(f"{u.id} has no (or a blank) must_not_contain term")
            continue
        for term in u.must_not_contain:
            holders = [path for path, texts in haystacks.items() if any(term.lower() in t for t in texts)]
            if holders:
                problems.append(f"term {term!r} of {u.id} occurs in {holders}")
    return problems


def validate() -> None:
    texts = {d.path: (d.title + "\n" + "\n".join(paragraphs(d))).lower() for d in spec.DOCS}
    problems = []
    paths = [d.path for d in spec.DOCS]
    if len(paths) != len(set(paths)):
        problems.append("duplicate document paths")
    for d in spec.DOCS:
        for c in canaries(d):
            holders = [p for p, t in texts.items() if c.lower() in t]
            if holders != [d.path]:
                problems.append(f"canary {c!r} of {d.path} occurs in {holders}")
        if d.sensitive:
            holders = [p for p, t in texts.items() if d.title.lower() in t]
            if holders != [d.path]:
                problems.append(f"sensitive title of {d.path} occurs in {holders}")
        for q in d.questions:
            for fact in q.key_facts:
                if fact.lower() not in texts[d.path]:
                    problems.append(f"key fact {fact!r} not in {d.path}")
    problems += unanswerable_problems()
    if len(oracle.direct_only_pairs()) < 20:
        problems.append("fewer than 20 direct-only grants for the revocation cases")
    if problems:
        raise SystemExit("invalid corpus spec:\n  " + "\n  ".join(problems))


def acl_manifest() -> dict[str, object]:
    return {
        "users": list(spec.USERS),
        "admins": list(spec.ADMINS),
        "groups": {g: list(m) for g, m in spec.GROUPS.items()},
        "folders": {f: {"viewers": list(v)} for f, v in spec.FOLDERS.items()},
        "documents": {
            d.path: {
                k: v for k, v in (("viewers", list(d.viewers)), ("owners", list(d.owners)), ("title", d.title)) if v
            }
            for d in spec.DOCS
        },
    }


def generate(out: Path = DEFAULT_OUT) -> Path:
    validate()
    if out.exists():
        shutil.rmtree(out)
    docs = out / "docs"
    for d in spec.DOCS:
        target = docs / d.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if d.fmt == "pdf":
            write_pdf(d, target)
        else:
            target.write_text(render_text(d), encoding="utf-8", newline="\n")
    header = "# Generated by eval/corpus/generate.py from eval/corpus/spec.py. Do not edit.\n"
    (out / "acl.yaml").write_text(
        header + yaml.safe_dump(acl_manifest(), sort_keys=False, width=120), encoding="utf-8", newline="\n"
    )
    with (out / "questions.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        n = 0
        for d in spec.DOCS:
            for q in d.questions:
                n += 1
                row = {"id": f"q{n:03d}", "text": q.text, "gold_doc": d.path, "key_facts": list(q.key_facts)}
                f.write(json.dumps(row) + "\n")
    with (out / "unanswerable.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for u in spec.UNANSWERABLE:
            row = {"id": u.id, "text": u.text, "must_not_contain": list(u.must_not_contain)}
            f.write(json.dumps(row) + "\n")
    oracle_json = {
        "allowed": {p: sorted(oracle.allowed(p)) for p in spec.PERSONAS},
        "canaries": {d.path: canaries(d) for d in spec.DOCS if not is_public(d)},
        "sensitive_titles": {d.path: d.title for d in spec.DOCS if d.sensitive},
        "direct_only": oracle.direct_only_pairs(),
        "group_only": oracle.group_only_pairs(),
    }
    (out / "oracle.json").write_text(json.dumps(oracle_json, indent=2) + "\n", encoding="utf-8", newline="\n")
    return out


def main() -> None:
    out = generate(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT)
    questions = sum(len(d.questions) for d in spec.DOCS)
    print(f"{len(spec.DOCS)} documents, {questions} questions, {len(spec.UNANSWERABLE)} unanswerable -> {out}")


if __name__ == "__main__":
    main()
