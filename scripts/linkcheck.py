"""Check relative links and #anchors in README.md and docs/**/*.md.

Skips http(s) and mailto links. Anchors use GitHub-style slugs.
Critic and interview files are history: checked too, but reported apart.
"""
import re, os, glob

ROOT = '/Users/max/misc/other/job-search/assignments/blotato'


def slug(h):
    h = re.sub(r'`', '', h.strip().lower())
    h = re.sub(r'[^\w\- ]', '', h)
    return h.replace(' ', '-')


files = [os.path.join(ROOT, 'README.md')] + glob.glob(ROOT + '/docs/**/*.md', recursive=True)
anchors = {}
for f in files:
    text = re.sub(r'```.*?```', '', open(f).read(), flags=re.S)
    anchors[os.path.abspath(f)] = {slug(m) for m in re.findall(r'^#+ (.*)$', text, re.M)}

bad = 0
for f in files:
    text = re.sub(r'```.*?```', '', open(f).read(), flags=re.S)
    rel = os.path.relpath(f, ROOT)
    hist = '/reviews/critic' in f or '/interviews/' in f
    for t in re.findall(r'\]\(([^)\s]+)\)', text):
        if re.match(r'(https?:|mailto:)', t):
            continue
        path, _, anc = t.partition('#')
        tp = os.path.abspath(os.path.join(os.path.dirname(f), path)) if path else os.path.abspath(f)
        tag = ' (history)' if hist else ''
        if not os.path.exists(tp):
            print('MISSING', rel, t, tag); bad += 1
        elif anc and tp in anchors and anc not in anchors[tp]:
            print('ANCHOR', rel, t, tag); bad += 1
print('bad', bad)
