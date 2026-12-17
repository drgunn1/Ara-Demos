#!/usr/bin/env python3
"""Publish the meta-ara-demos packages (and those of the layers in FEED_LAYERS) to the boards' update feed.

Run it on the build machine after changing a demo:

  scripts/publish-feed.py -m "What changed, in a sentence or two"

It
  1. builds every recipe in this layer and in the other layers of FEED_LAYERS (bitbake),
  2. compares each package's contents with the version already in the feed; a package whose
     contents changed but whose version didn't gets its recipe's PR raised (r0 -> r1 ...) and is
     built again, so boards see it as newer (commit those PR changes with your other changes),
  3. writes a signed apt repository (Packages, Release, InRelease) with every version of each
     package published so far, a NEWS file (your -m text, newest first) and manifest.json (the
     newest version of each package and its contents); packages from other layers that these
     packages need and that the boards' image doesn't have (scripts/feed-base-packages.txt) go
     into the feed with them,
  4. uploads the new packages and the index to the GitHub release "apt-feed" of
     drgunn1/ara-demos, which boards read through /etc/apt/sources.list.d/ara-demos.sources
     (package ara-demos-update). Older versions stay in the release: boards install the newest,
     and one can go back with  apt-get install <package>=<version>.

Options:
  --local DIR     write the feed to DIR only, don't upload (e.g. to test with --serve)
  --serve PORT    after writing it, serve the feed over HTTP on this port until Ctrl-C (LAN tests)
  --no-build      use the packages already built
  --yes           don't ask before uploading

Other layers: ARA_FEED_LAYERS (':'-separated paths) adds layers whose recipes are published too;
by default the BSP's sources/meta-future-fun, if it is there (its future-fun package adds games
to the Demo Agent, which recommends it).

The feed is signed with a key in ~/.ara-demos-feed-gnupg (made on first use, no passphrase). Its
public half is recipes-core/ara-demos-update/files/ara-demos-feed.gpg; boards trust only that key.
"""
import argparse
import datetime
import glob
import gzip
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

LAYER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BSP = os.path.expanduser(os.environ.get("ARA_BSP", "~/imx-yocto-bsp-6.18.37_2.1.0"))
BUILD_DIR = os.environ.get("ARA_BUILD_DIR", "bld-xwayland-imx95")
REPO = os.environ.get("ARA_FEED_REPO", "drgunn1/ara-demos")
TAG = "apt-feed"
GNUPGHOME = os.path.expanduser("~/.ara-demos-feed-gnupg")
KEY_UID = "Ara Demos package feed"
PUBKEY = os.path.join(LAYER, "recipes-core", "ara-demos-update", "files", "ara-demos-feed.gpg")
SKIP = re.compile(r"-(dbg|dev|staticdev|src|doc|locale(-.*)?|ptest)$")
_extra = os.environ.get("ARA_FEED_LAYERS")
if _extra is None:
    _extra = os.path.join(BSP, "sources", "meta-future-fun")
FEED_LAYERS = [LAYER] + [os.path.abspath(d) for d in _extra.split(":") if d and os.path.isdir(d)]
# The packages a board has as flashed: a dependency of a feed package that isn't in this list is
# published with it, so boards can install it. Refresh it from a freshly flashed board with
#   ssh root@<board> "dpkg-query -W -f '\${Package}\\n'" > scripts/feed-base-packages.txt
BASE_LIST = os.path.join(LAYER, "scripts", "feed-base-packages.txt")
# Packages of other layers' recipes that this layer patches (dynamic-layers/*/...bbappend), for
# boards flashed before the fix: {recipe: [its packages to publish]}. Their bbappend sets a PR newer
# than the images' (raise it there with each change: this script can't raise it for you).
#   qtbase: the Wayland cursor fixes (the Demo Agent froze, or its mouse pointer was invisible)
FIXED = {"qtbase": ["qtbase"]}


def run(cmd, **kw):
    kw.setdefault("check", True)
    return subprocess.run(cmd, **kw)


def out(cmd, **kw):
    return run(cmd, capture_output=True, text=True, **kw).stdout


def recipes():
    names = []
    for layer in FEED_LAYERS:
        for bb in sorted(glob.glob(os.path.join(layer, "recipes-*", "*", "*.bb"))):
            names.append((os.path.basename(bb).split("_")[0], bb))
    return names


def deb_relations(deb):
    """Package names in a .deb's Depends and Recommends (first choice of each alternative group;
    a group already satisfied by any of its choices in `have` is left out by the caller)."""
    groups = []
    for field in ("Depends", "Recommends"):
        for grp in re.split(r",\s*", deb_field(deb, field)):
            alts = [a.strip().split()[0] for a in grp.split("|") if a.strip()]
            if alts:
                groups.append(alts)
    return groups


def dependencies(current, base):
    """{package: .deb} of packages from other recipes that the packages in `current` need
    (Depends and Recommends, recursively) and that neither `base` nor `current` has."""
    debs, provides = {}, {}
    for d in glob.glob(os.path.join(tmpdir(), "deploy", "deb", "*", "*.deb")):
        name = os.path.basename(d).split("_")[0]
        if SKIP.search(name):
            continue
        if name not in debs or os.path.getmtime(d) > os.path.getmtime(debs[name]):
            debs[name] = d

    def provider(virtual):   # read every package's Provides only if a name isn't a package
        if not provides:
            for name, d in debs.items():
                r = subprocess.run(["dpkg-deb", "-f", d, "Provides"], capture_output=True, text=True)
                for p in re.split(r",\s*", r.stdout.strip() if r.returncode == 0 else ""):
                    if p.strip():
                        provides.setdefault(p.split()[0], name)
            provides.setdefault("", "")
        return provides.get(virtual)

    have = set(base) | set(current)
    found, missing = {}, set()
    todo = [c["path"] for c in current.values()]
    while todo:
        for alts in deb_relations(todo.pop()):
            if any(a in have or a in found for a in alts):
                continue
            names = [a if a in debs else provider(a) for a in alts]
            if any(n in have or n in found for n in names if n):
                continue
            name = next((n for n in names if n), None)
            if name is None:
                missing.add(" | ".join(alts))
            elif name not in found and name not in have:
                found[name] = debs[name]
                todo.append(debs[name])
    for m in sorted(missing):
        print(f"!! {m}: needed by a feed package, but not in the boards' image or built here")
    return found


def bitbake(targets):
    print(f"== bitbake {' '.join(targets)}", flush=True)
    script = (f"cd {BSP} && export BITBAKEDIR=$PWD/sources/bitbake && "
              f"source sources/openembedded-core/oe-init-build-env {BUILD_DIR} >/dev/null && "
              f"bitbake {' '.join(targets)}")
    r = subprocess.run(["bash", "-c", script])
    if r.returncode:
        sys.exit("bitbake failed")


def tmpdir():
    return os.path.join(BSP, BUILD_DIR, "tmp")


def built_packages(recipe):
    """{package: path of its newest .deb} for a recipe, from bitbake's pkgdata."""
    found = {}
    for pd in glob.glob(os.path.join(tmpdir(), "pkgdata", "*", recipe)):
        txt = open(pd).read()
        m = re.search(r"^PACKAGES:\s*(.*)$", txt, re.M)
        for pkg in (m.group(1).split() if m else []):
            if SKIP.search(pkg):
                continue
            rt = os.path.join(os.path.dirname(pd), "runtime", pkg)
            if not os.path.exists(rt):
                continue
            f = dict(re.findall(r"^([\w:+.-]+):\s*(.*)$", open(rt).read(), re.M))
            name = f.get(f"PKG:{pkg}", pkg)
            ver = f"{f.get(f'PKGV:{pkg}', f.get('PKGV', ''))}-{f.get(f'PKGR:{pkg}', f.get('PKGR', ''))}"
            debs = glob.glob(os.path.join(tmpdir(), "deploy", "deb", "*", f"{name}_{ver}_*.deb"))
            if debs:  # empty packages aren't written
                found[name] = max(debs, key=os.path.getmtime)
    return found


def deb_field(deb, field):
    return out(["dpkg-deb", "-f", deb, field]).strip()


def content_hash(deb):
    """Hash of what a package installs and needs (not its build date or version)."""
    h = hashlib.sha256()
    for field in ("Depends", "Recommends", "Conflicts", "Replaces", "Provides"):
        h.update(f"{field}:{deb_field(deb, field)}\n".encode())
    with subprocess.Popen(["dpkg-deb", "--fsys-tarfile", deb], stdout=subprocess.PIPE) as p:
        with tarfile.open(fileobj=p.stdout, mode="r|") as t:
            items = []
            for ti in t:
                data = t.extractfile(ti).read() if ti.isfile() else b""
                items.append((ti.name, ti.mode, ti.type, ti.linkname, hashlib.sha256(data).hexdigest()))
    for it in sorted(items):
        h.update(repr(it).encode())
    return h.hexdigest()


def newer(a, b):
    return subprocess.run(["dpkg", "--compare-versions", a, "gt", b]).returncode == 0


def bump_pr(bb):
    s = open(bb).read()
    m = re.search(r'^PR\s*=\s*"r(\d+)"', s, re.M)
    if m:
        new = f'PR = "r{int(m.group(1)) + 1}"'
        s = s[:m.start()] + new + s[m.end():]
    else:  # default r0
        new = 'PR = "r1"'
        # BitBake allows no comment after an assignment, so it goes on the line above
        s = re.sub(r'^(SECTION\s*=.*\n)',
                   lambda m: m.group(1) + "# PR is raised by scripts/publish-feed.py when the contents change\n"
                   + new + "\n", s, count=1, flags=re.M)
        if new not in s:
            s = new + "\n" + s
    open(bb, "w").write(s)
    return new


# ---------------------------------------------------------------- signing
def gpg(*args, **kw):
    os.makedirs(GNUPGHOME, mode=0o700, exist_ok=True)
    return run(["gpg", "--homedir", GNUPGHOME, "--batch", "--yes", *args], **kw)


def ensure_key():
    os.makedirs(GNUPGHOME, mode=0o700, exist_ok=True)
    if KEY_UID not in out(["gpg", "--homedir", GNUPGHOME, "--list-secret-keys"], check=False):
        print(f"== making the feed's signing key in {GNUPGHOME}", flush=True)
        gpg("--passphrase", "", "--quick-gen-key", KEY_UID, "ed25519", "sign", "never")
    pub = gpg("--export", KEY_UID, capture_output=True).stdout
    if not os.path.exists(PUBKEY) or open(PUBKEY, "rb").read() != pub:
        with open(PUBKEY, "wb") as f:
            f.write(pub)
        print(f"!! wrote the public key to {PUBKEY}: rebuild ara-demos-update (and the image) so boards trust it")


# ---------------------------------------------------------------- the feed on GitHub
def gh(*args, **kw):
    return run(["gh", *args, "-R", REPO], **kw)


def remote_file(name):
    r = subprocess.run(["gh", "release", "download", TAG, "-R", REPO, "-p", name, "-O", "-"],
                       capture_output=True)
    return r.stdout if r.returncode == 0 else None


def remote_assets():
    r = subprocess.run(["gh", "release", "view", TAG, "-R", REPO, "--json", "assets", "-q", ".assets[].name"],
                       capture_output=True, text=True)
    return set(r.stdout.split()) if r.returncode == 0 else None


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-m", "--message", help="release notes for NEWS (what changed)")
    ap.add_argument("--local", help="write the feed here only; no upload")
    ap.add_argument("--serve", type=int, help="serve the feed over HTTP on this port afterwards")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()

    recs = recipes()
    if len(FEED_LAYERS) > 1:
        print("== layers: " + ", ".join(os.path.basename(x) for x in FEED_LAYERS), flush=True)
    ensure_key()  # first: ara-demos-update ships its public half
    if not a.no_build:
        bitbake([r for r, _ in recs] + sorted(FIXED))

    # what the feed has now
    local_old = a.local and os.path.exists(os.path.join(a.local, "manifest.json"))
    if a.local:
        manifest = json.load(open(os.path.join(a.local, "manifest.json"))) if local_old else {}
        news = open(os.path.join(a.local, "NEWS")).read() if os.path.exists(os.path.join(a.local, "NEWS")) else ""
    else:
        raw = remote_file("manifest.json")
        manifest = json.loads(raw) if raw else {}
        news = (remote_file("NEWS") or b"").decode()

    # what we have, raising PR where contents changed under the same version
    raised = []
    for attempt in range(2):
        current, bumps = {}, []
        for recipe, bb in recs:
            for pkg, deb in built_packages(recipe).items():
                ver, h = deb_field(deb, "Version"), content_hash(deb)
                old = manifest.get(pkg)
                current[pkg] = {"version": ver, "hash": h, "file": os.path.basename(deb), "path": deb,
                                "size": os.path.getsize(deb), "recipe": recipe}
                if old and old["version"] == ver and old["hash"] != h:
                    bumps.append((recipe, bb))
                elif old and newer(old["version"], ver):
                    sys.exit(f"{pkg}: the feed has {old['version']}, newer than the built {ver}; raise PV/PR in {bb}")
        for recipe, pkgs in sorted(FIXED.items()):
            for pkg, deb in built_packages(recipe).items():
                if pkg not in pkgs:
                    continue
                ver, h = deb_field(deb, "Version"), content_hash(deb)
                old = manifest.get(pkg)
                current[pkg] = {"version": ver, "hash": h, "file": os.path.basename(deb), "path": deb,
                                "size": os.path.getsize(deb), "recipe": recipe, "fixed": True}
                if old and old["version"] == ver and old["hash"] != h:
                    sys.exit(f"{pkg}: its contents changed but not its version {ver}: raise PR in "
                             f"this layer's {recipe} bbappend")
                elif old and newer(old["version"], ver):
                    sys.exit(f"{pkg}: the feed has {old['version']}, newer than the built {ver}")
            missing = [p for p in pkgs if p not in current]
            if missing:
                sys.exit(f"{', '.join(missing)}: not built (bitbake {recipe})")
        bumps = sorted(set(bumps))
        if not bumps:
            break
        if attempt:
            sys.exit("contents still differ after raising PR: " + ", ".join(r for r, _ in bumps))
        for recipe, bb in bumps:
            print(f"== {recipe}: contents changed, {bump_pr(bb)} in {os.path.relpath(bb, LAYER)}")
            raised.append(os.path.relpath(bb, LAYER))
        bitbake([r for r, _ in bumps])

    # packages of other recipes that boards need for these (e.g. libraries the games use). They
    # are never rebuilt for the feed: one whose version is already there keeps the feed's copy.
    base = open(BASE_LIST).read().split() if os.path.exists(BASE_LIST) else []
    if not base:
        print(f"!! {BASE_LIST} is missing: no dependencies are published")
    keep_old = set()
    for pkg, deb in sorted(dependencies(current, base).items()):
        ver = deb_field(deb, "Version")
        current[pkg] = {"version": ver, "hash": content_hash(deb), "file": os.path.basename(deb),
                        "path": deb, "size": os.path.getsize(deb), "recipe": None, "dependency": True}
        old = manifest.get(pkg)
        if old and old["version"] == ver:
            current[pkg].update({k: old[k] for k in ("hash", "file", "size") if k in old})
            keep_old.add(pkg)
        elif old and newer(old["version"], ver):
            sys.exit(f"{pkg}: the feed has {old['version']}, newer than the built {ver}")

    changed = sorted(p for p, c in current.items() if manifest.get(p, {}).get("version") != c["version"])
    if not changed:
        print("The feed is up to date: nothing to publish.")
        if not (a.serve and a.local):
            return
    else:
        for p in changed:
            print(f"   {p}: {manifest.get(p, {}).get('version', '(new)')} -> {current[p]['version']}")

    # the repository
    out_dir = a.local or tempfile.mkdtemp(prefix="ara-demos-feed-")
    os.makedirs(out_dir, exist_ok=True)
    # a package whose version is already in the feed keeps the feed's copy and index entry: a
    # rebuild at the same version has other bytes (dates), and only changed versions are uploaded
    unchanged = {p for p in current if p not in changed and p in manifest}
    for p in unchanged:
        current[p].update({k: manifest[p][k] for k in ("hash", "file", "size") if k in manifest[p]})
    for p, c in current.items():
        dst = os.path.join(out_dir, c["file"])
        if p in keep_old or (p in unchanged and not a.local):
            continue
        if not os.path.exists(dst):
            shutil.copy2(c["path"], dst)
    pk = out(["dpkg-scanpackages", "-m", ".", "/dev/null"], cwd=out_dir)
    pk = re.sub(r"^Filename: \./", "Filename: ", pk, flags=re.M)  # flat: release assets have no folders
    if not a.local:
        # older versions stay in the GitHub release: keep their entries from the feed's index (the
        # temporary folder holds only the current packages). With --local they are in the folder.
        have_now = remote_assets() or set()
        mine = set(re.findall(r"^Filename: (.+)$", pk, flags=re.M))
        for st in (remote_file("Packages") or b"").decode().split("\n\n"):
            fn = re.search(r"^Filename: (.+)$", st, flags=re.M)
            if fn and fn.group(1) not in mine and fn.group(1) in have_now:
                pk = pk.rstrip("\n") + "\n\n" + st.strip("\n") + "\n"
        listed = set(re.findall(r"^Filename: (.+)$", pk, flags=re.M))
        lost = sorted(c["file"] for c in current.values() if c["file"] not in listed)
        if lost:
            print("!! not in the release or its index, so left out: " + ", ".join(lost))
    open(os.path.join(out_dir, "Packages"), "w").write(pk)
    with gzip.open(os.path.join(out_dir, "Packages.gz"), "wt") as f:
        f.write(pk)
    for f in ("Release", "InRelease", "Release.gpg"):
        if os.path.exists(os.path.join(out_dir, f)):
            os.remove(os.path.join(out_dir, f))
    rel = out(["apt-ftparchive", "-o", "APT::FTPArchive::Release::Origin=ara-demos",
               "-o", "APT::FTPArchive::Release::Label=Ara240 demos",
               "-o", f"APT::FTPArchive::Release::Suite={TAG}", "-o", f"APT::FTPArchive::Release::Codename={TAG}",
               "release", "."], cwd=out_dir)
    open(os.path.join(out_dir, "Release"), "w").write(rel)
    gpg("--local-user", KEY_UID, "--clearsign", "-o", os.path.join(out_dir, "InRelease"), os.path.join(out_dir, "Release"))
    gpg("--local-user", KEY_UID, "-abs", "-o", os.path.join(out_dir, "Release.gpg"), os.path.join(out_dir, "Release"))
    if changed:
        head = f"{datetime.date.today()}  " + ", ".join(f"{p} {current[p]['version']}" for p in changed)
        body = "\n".join("  " + ln for ln in (a.message or "(no notes)").strip().splitlines())
        news = f"{head}\n{body}\n\n{news}"
    open(os.path.join(out_dir, "NEWS"), "w").write(news)
    json.dump({p: {k: v for k, v in c.items() if k != "path"} for p, c in current.items()},
              open(os.path.join(out_dir, "manifest.json"), "w"), indent=1, sort_keys=True)
    print(f"== feed written to {out_dir}")

    if not a.local and changed:
        total = sum(current[p]["size"] for p in changed)
        print(f"Upload {len(changed)} package(s), {total / 1e6:.1f} MB, to the release '{TAG}' of github.com/{REPO}?")
        if not a.yes and input("[y/N] ").strip().lower() not in ("y", "yes"):
            print(f"Not uploaded; the feed is in {out_dir}")
            return
        have = remote_assets()
        if have is None:
            gh("release", "create", TAG, "--title", "Package feed for Ara240 demo boards", "--latest=false",
               "--notes", "apt repository read by the demo boards (ara-demos-update). "
                          "Written by meta-ara-demos/scripts/publish-feed.py: don't edit or delete.")
            have = set()
        debs = [os.path.join(out_dir, current[p]["file"]) for p in changed]
        index = [os.path.join(out_dir, f) for f in ("Packages", "Packages.gz", "Release", "Release.gpg",
                                                     "NEWS", "manifest.json")]
        # packages first, the signed index last: a board never sees an index naming missing files
        gh("release", "upload", TAG, "--clobber", *debs)
        gh("release", "upload", TAG, "--clobber", *index)
        gh("release", "upload", TAG, "--clobber", os.path.join(out_dir, "InRelease"))
        print("Published. Boards see the update at their next check (or Info > Check for updates).")
    if raised:
        print("Remember to commit the raised PR in: " + ", ".join(raised))

    if a.serve:
        os.chdir(out_dir)
        print(f"== serving {out_dir} on http://0.0.0.0:{a.serve}/ (Ctrl-C to stop)")
        http.server.ThreadingHTTPServer(("", a.serve), http.server.SimpleHTTPRequestHandler).serve_forever()


if __name__ == "__main__":
    main()
