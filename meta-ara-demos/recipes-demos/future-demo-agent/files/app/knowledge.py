"""What the agent knows about Future Electronics: Markdown files with one "## " section per topic.

The agent answers company questions from these files only. A question picks the best-matching
one or two sections (by words, with a "Keywords:" line counting extra), which keeps the prompt
inside the connector's 2047-token limit and shows the user where the answer came from.

Files: KNOWLEDGE_DIRS, in order; a later file with the same name replaces an earlier one
(/usr/share/ara-demos/knowledge: shipped; /etc/ara-demos/knowledge: local edits and additions).
"""
import glob
import os
import re

APP_DIR = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIRS = [d for d in os.environ.get("AGENT_KNOWLEDGE_DIRS", "").split(":") if d] or [
    os.path.join(os.path.dirname(APP_DIR), "knowledge"),    # running from the layer's source tree
    "/usr/share/ara-demos/knowledge",
    "/etc/ara-demos/knowledge",
]
MAX_CHARS = 1300

STOP = set("""a an and are as at be by can could do does did for from has have how i in is it its me my
of on or our the their there this to was we were what when where which who why will with you your
tell know about please much many any some does company future electronics electronic""".split())


def _words(text):
    words = set()
    for w in re.findall(r"[a-z0-9][a-z0-9.+-]*", text.lower()):
        w = w.strip(".-")
        if len(w) > 1 and w not in STOP:
            words.add(w)
            if len(w) > 4 and w.endswith("s"):
                words.add(w[:-1])          # plural -> singular, roughly
    return words


class Knowledge:
    def __init__(self, dirs=None):
        self.dirs = dirs or KNOWLEDGE_DIRS
        self.sections = []
        self.reload()

    def reload(self):
        files = {}
        for d in self.dirs:
            for p in sorted(glob.glob(os.path.join(d, "*.md"))):
                files[os.path.basename(p)] = p
        self.sections = []
        for name in sorted(files):
            try:
                with open(files[name], encoding="utf-8") as f:
                    text = re.sub(r"<!--.*?-->", "", f.read(), flags=re.S)
            except OSError:
                continue
            for block in re.split(r"^## +", text, flags=re.M)[1:]:
                title, _, body = block.partition("\n")
                keywords = ""
                m = re.match(r"\s*Keywords:(.*)\n", body)
                if m:
                    keywords, body = m.group(1), body[m.end():]
                body = " ".join(body.split())
                if body:
                    self.sections.append({"title": title.strip(), "keywords": keywords, "text": body,
                                          "_title": _words(title), "_keys": _words(keywords),
                                          "_text": _words(body)})

    def search(self, question, limit=2):
        """The sections that best answer a question (the overview when nothing matches)."""
        q = _words(question)
        scored = []
        for i, s in enumerate(self.sections):
            score = 3 * len(q & s["_title"]) + 3 * len(q & s["_keys"]) + len(q & s["_text"])
            if score:
                scored.append((score, -i, s))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        best = [s for _, _, s in scored]
        if best and len(best) > 1 and scored[1][0] * 2 < scored[0][0]:
            best = best[:1]                 # one clearly best section: only that one
        if not best:
            best = self.sections[:1]
        out, size = [], 0
        for s in best[:limit]:
            if out and size + len(s["text"]) > MAX_CHARS:
                break
            out.append(s)
            size += len(s["text"])
        return out
