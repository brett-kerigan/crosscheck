"""Crosscheck — commit-boundary trigger (async adapter). Observer identity: async, silent,
always exits 0, never instructs the session. The push gate is the guarantee; this is the
optimization that keeps the frontier reviewed. Spec: docs/superpowers/specs/2026-08-29-*.md"""
import hashlib, json, os, subprocess, sys, time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import _locks, common, install_gate, resolve, routing, review_core, seats, stream  # noqa: E402

COMMIT_REVIEWS = os.path.join(BASE_DIR, "commit_reviews.jsonl")
ARTIFACTS = os.path.join(BASE_DIR, "artifacts")
HEALTH = os.path.join(BASE_DIR, "health.json")
CLAIMS = os.path.join(BASE_DIR, "state", "claims")
_git = common.git


def _stamp_health(**kv):
    """Read-modify-write on health.json (stop_hook._read_health pattern): the reviewer is
    fail-VISIBLE, so a degraded state must land where session_hook prints every session."""
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    h.update(kv)
    try:
        with open(HEALTH, "w", encoding="utf-8") as f:
            json.dump(h, f)
    except Exception:
        pass


def verify_gate(cwd):
    """Tamper DETECTION, never prevention (spec §3): gate_installs.json — engine-side,
    human-owned — is the authority on which repos are gated. Absent from the registry →
    True (not a gated repo). Present → the shim on disk must hash to the registered
    sha256; deletion or mismatch emits GATE-TAMPER, stamps health.json (session_hook
    warns at every SessionStart), and returns False."""
    root = common.repo_root(cwd)
    try:
        with open(install_gate.GATE_INSTALLS, encoding="utf-8") as f:
            entry = json.load(f).get(root)
    except Exception:
        entry = None
    if not entry:
        return True
    try:
        with open(install_gate.hook_path(root), "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        actual = None  # deleted shim is tamper, same as a rewritten one
    if actual == entry.get("shim_sha256"):
        return True
    stream.emit("GATE-TAMPER", f"⚠ pre-push shim modified or missing in {root} — the push "
                f"gate is NOT enforcing there. Reinstall: python engine/install_gate.py {root}",
                repo_root=root)
    # Per-repo latch dict (QA round 3): each tampered repo latches independently, so
    # reinstalling one repo can only clear its own warning (install_gate._clear_tamper).
    # gate_tamper_repo stays stamped with the most recent hit for legacy readers.
    try:
        with open(HEALTH, encoding="utf-8") as f:
            latches = install_gate.tamper_latches(json.load(f))
    except Exception:
        latches = {}
    latches[root] = time.strftime("%Y-%m-%d %H:%M:%S")
    _stamp_health(gate_tamper=latches, gate_tamper_repo=root)
    return False


def latch_gate_gap(root, refs, message):
    """Emit GATE-GAP and latch health.json for this repo (session_hook warns every
    session) — shared by check_attestation_gap and push_gate.decide's gate-time
    interloper detector, so both paths latch identically."""
    stream.emit("GATE-GAP", message, repo_root=root, refs=sorted(refs))
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    latches = h.get("gate_gap") if isinstance(h.get("gate_gap"), dict) else {}
    latches[root] = time.strftime("%Y-%m-%d %H:%M:%S")
    _stamp_health(gate_gap=latches)


def _warn_gate_migrate(root):
    """One-time GATE-MIGRATE warning (QA round 5; fired per-evaluation since round 6):
    called whenever ANY ref is about to be judged on the weak legacy union — a ref
    with zero ref-stamped rows while pre-ref_heads legacy rows exist. That ref has no
    per-ref baseline, so detection runs on the weak union until its next gated push
    writes a ref-stamped row — true whether the whole repo is legacy-only or only
    some refs still are (the round-6 mixed state). The fact is recorded per-repo in
    health.json (gate_migrate) so the stream warning fires once; session_hook prints
    the coverage-gap line every session while the marker stands, and
    check_attestation_gap clears the marker on the first fully ref-stamped clean
    pass."""
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    marks = h.get("gate_migrate") if isinstance(h.get("gate_migrate"), dict) else {}
    if root in marks:
        return
    stream.emit("GATE-MIGRATE", f"⚠ {root} has ref(s) with only pre-upgrade "
                f"attestation rows (no per-ref heads): bypass detection runs on a "
                f"weak legacy baseline that can under-detect, per ref, until each "
                f"such ref's next gated push",
                repo_root=root)
    marks[root] = time.strftime("%Y-%m-%d %H:%M:%S")
    _stamp_health(gate_migrate=marks)


def _verify_known_shas(cwd, baseline, cache):
    """The shas in `baseline` git still knows, in order — rc-aware, with a cache shared
    across refs whose baselines overlap. rev-parse's rc 1 with no output is git's own
    semantic "unknown object" (pruned or rewritten away): that sha is dropped. Any
    OTHER failure is infrastructure: returns None and the caller must go inconclusive
    (never turn the checker's own failure into a verdict)."""
    known = []
    for a in baseline:
        if a not in cache:
            rc, out = common.git_rc(cwd, "rev-parse", "--verify", "--quiet",
                                    a + "^{commit}")
            if rc == 0 and out.strip():
                cache[a] = True
            elif rc == 1 and not out.strip():
                cache[a] = False
            else:
                return None
        if cache[a]:
            known.append(a)
    return known


def _escapes_baseline(cwd, head, known):
    """Does `head` reach commits reachable from NO sha in `known`? The ancestry
    primitive behind every baseline verdict — check_attestation_gap's per-ref and
    weak-union checks, and push_gate.decide's gate-time interloper check on the weak
    legacy baseline (QA round 6). True = escapes (a gap), False = covered, None = git
    failure (the caller treats it as inconclusive, never a verdict either way)."""
    rc, out = common.git_rc(cwd, "rev-list", "-n", "1", head, "--not", *known, big=True)
    if rc != 0:
        return None
    return bool(out.strip())


def check_attestation_gap(cwd):
    """Attestation-gap detection (spec §3), the GATE-TAMPER pattern's sibling — per
    (remote, ref): for a GATED repo, each remote-tracking ref's head must be made
    entirely of commits reachable from a head some attested gated push recorded FOR
    THAT REMOTE AND REF. Never a cross-ref union (QA round 4): a bypassed push to ref B
    whose commits happen to sit under ref A's attested history is still a bypass of B.
    A ref with zero attestation history in ANY format stays silent — nothing was
    promised for it (fresh installs, never-gated refs). Pre-ref_heads legacy rows are
    a real promise too (QA round 5): for a ref with zero ref-stamped rows, the union
    of legacy pushed heads is a WEAK baseline — it can only under-detect (no ref
    identity), so it may LATCH a gap but must never clear one; the migration window
    is announced via GATE-MIGRATE whenever ANY ref evaluates on the weak union (QA
    round 6: mixed ref-stamped/legacy repos are still in the window), health-guarded
    by _warn_gate_migrate to once per repo. A ref in DEFERRED state (QA round 8:
    its only recorded pushed heads sit in deferred_ref_heads — recorded while no
    baseline could be evaluated) has UNVERIFIED history that certifies nothing: a
    remote head within its deferred+legacy heads is INCONCLUSIVE — warned naming
    the remedy (python engine/install_gate.py --enroll-ref <repo_root>
    <remote>/<branch>), latches untouched, never a clean verdict — while a head
    escaping them is a genuine bypass and latches GATE-GAP as usual; an
    enrolled/conclusive ref_heads row ends the window and evaluation is conclusive
    again. A ref whose
    attested heads are ALL pruned/unknown to git is INCONCLUSIVE (QA round 5): a
    vanished baseline is not a clean slate — warn naming the ref, preserve latches,
    never clear (dropping individual pruned heads stays allowed while at least one
    verified head remains). Every git call is rc-aware: ANY git failure makes the
    whole check INCONCLUSIVE — warn, return None, and neither clear an existing latch
    nor set a new one (a detector must not turn its own failure into a verdict either
    way). A gap latches via latch_gate_gap; a later clean pass on the full ref-stamped
    baseline clears the latch. Detection, never prevention — and a bypassed commit
    absorbed under a later gated push of its descendant to the same ref is caught at
    that later push by push_gate.decide's interloper check, not here.
    Returns True (clean), False (gap found), None (inconclusive)."""
    import push_gate  # lazy: push_gate imports commit_hook at module load
    root = common.repo_root(cwd)
    try:
        with open(install_gate.GATE_INSTALLS, encoding="utf-8") as f:
            gated = root in json.load(f)
    except Exception:
        gated = False
    if not gated:
        return True  # not a gated repo: nothing was promised, nothing to detect
    attested = push_gate.attested_ref_heads(root)
    legacy = push_gate.legacy_attested_shas(root)
    deferred = push_gate.deferred_ref_heads(root)
    if not attested and not legacy and not deferred:
        return True  # nothing attested yet in any format: no baseline, no promise

    def _inconclusive(what):
        stream.emit("GAP-CHECK", f"⚠ gap check inconclusive — {what} failed in {root}; "
                    f"attestation-gap latches left unchanged", repo_root=root)
        return None

    rc, out = common.git_rc(cwd, "for-each-ref", "refs/remotes",
                            "--format=%(objectname) %(refname)", big=True)
    if rc != 0:
        return _inconclusive("git for-each-ref")
    verified = {}  # sha -> known-to-git, cached across refs sharing attested heads
    gaps = []
    pruned_refs = []  # refs whose ENTIRE baseline is pruned/unknown: inconclusive
    unverified_refs = []  # refs in deferred state (QA round 8): inconclusive, enroll
    weak_used = False  # any verdict built on the legacy union must never clear
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[1].startswith("refs/remotes/"):
            continue
        head, short = parts[0], parts[1][len("refs/remotes/"):]
        remote_name, _, branch = short.partition("/")
        if not branch:
            continue
        baseline = list(dict.fromkeys(
            attested.get((remote_name, "refs/heads/" + branch), [])))
        weak = False
        if not baseline:
            dheads = list(dict.fromkeys(
                deferred.get((remote_name, "refs/heads/" + branch), [])))
            if dheads:
                # DEFERRED/unverified state (QA round 8): the ref's only recorded
                # pushed heads were deferred — recorded while no baseline could be
                # evaluated — and certify nothing. A head within deferred+legacy
                # heads is the unverified window itself: INCONCLUSIVE, warned with
                # the remedy (explicit enrollment), latches untouched, never a
                # clean verdict. A head escaping them is a genuine bypass:
                # GATE-GAP as usual. Only an enrolled/conclusive ref_heads row
                # ends the state.
                known = _verify_known_shas(
                    cwd, list(dict.fromkeys(dheads + sorted(legacy))), verified)
                if known is None:
                    return _inconclusive("git rev-parse")
                escapes = _escapes_baseline(cwd, head, known) if known else None
                if escapes is None and known:
                    return _inconclusive("git rev-list")
                if escapes:
                    gaps.append(short)
                else:
                    unverified_refs.append(short)
                    stream.emit(
                        "GAP-CHECK",
                        f"⚠ gap check inconclusive for {short} in {root} — ref "
                        f"has unverified history (its recorded pushed heads were "
                        f"deferred, never verified) — enroll a baseline: python "
                        f"engine/install_gate.py --enroll-ref {root} {short}; "
                        f"attestation-gap latches left unchanged",
                        repo_root=root, ref=short)
                continue
            if legacy:
                # Migration window: THIS ref evaluates on the weak legacy union —
                # announce it per-evaluation (health-guarded to once per repo),
                # whatever other refs' histories look like (QA round 6: a mixed
                # repo — one ref already ref-stamped, another still legacy-only —
                # is still in the window).
                baseline, weak = sorted(legacy), True
                _warn_gate_migrate(root)
        # Keep only attested shas git still knows: a pruned or rewritten attested sha
        # would make rev-list die (helpers shared with push_gate.decide's gate-time
        # interloper check; None from either = infrastructure = inconclusive).
        known = _verify_known_shas(cwd, baseline, verified)
        if known is None:
            return _inconclusive("git rev-parse")
        if not known:
            if baseline:
                # EVERY attested head for this ref is pruned/unknown (QA round 5): a
                # vanished baseline is not a clean slate — inconclusive for this ref.
                pruned_refs.append(short)
                stream.emit("GAP-CHECK", f"⚠ gap check inconclusive for {short} in "
                            f"{root} — every attested head for that ref is pruned or "
                            f"unknown to git; attestation-gap latches left unchanged",
                            repo_root=root, ref=short)
            continue  # zero-attestation ref: silent (nothing was promised for it)
        if weak:
            weak_used = True
        # escapes => the head reaches commits reachable from NO attested head OF
        # THIS remote/ref — commits some push smuggled past the gate
        escapes = _escapes_baseline(cwd, head, known)
        if escapes is None:
            return _inconclusive("git rev-list")
        if escapes:
            gaps.append(short)
    if gaps:
        latch_gate_gap(root, sorted(gaps),
                       f"⚠ remote head(s) {', '.join(sorted(gaps))} in {root} carry "
                       f"commits no attested gated push to that ref recorded — a push "
                       f"bypassed the gate (--no-verify, or an ungated clone). "
                       f"Detected, not prevented.")
        return False
    if pruned_refs or unverified_refs:
        # A vanished baseline is not a clean slate, and a deferred ref's unverified
        # history is not a verdict: latches stay put either way.
        return None
    if weak_used:
        # Clean — but on the weak legacy union, which can only under-detect: it must
        # NEVER clear an existing latch (nor end the migration window).
        return True
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    stamp = {}
    latches = h.get("gate_gap") if isinstance(h.get("gate_gap"), dict) else {}
    if root in latches:
        del latches[root]
        stamp["gate_gap"] = latches
    marks = h.get("gate_migrate") if isinstance(h.get("gate_migrate"), dict) else {}
    if root in marks and attested:
        del marks[root]  # every checked ref is ref-stamped now: migration window over
        stamp["gate_migrate"] = marks
    if stamp:
        _stamp_health(**stamp)
    return True


def _parents(cwd, sha):
    line = _git(cwd, "rev-list", "--parents", "-n", "1", sha).strip()
    return line.split()[1:] if line else []


def _remerge_diff(cwd, sha):
    """rc-aware --remerge-diff (evil-merge content only, git >= 2.36). Direct subprocess so
    the return code is VISIBLE: rc == 0 with empty output is a legitimately clean merge;
    rc != 0 (git too old, driver death, timeout) means the caller must fall back to the
    first-parent diff — common.git would swallow both cases into the same ""."""
    try:
        r = subprocess.run(["git", *common._GIT_SAFE, "show", "--no-ext-diff",
                            "--no-textconv", "--remerge-diff", "--format=", sha],
                           cwd=cwd, capture_output=True, encoding="utf-8",
                           errors="replace", timeout=30, env=common._GIT_ENV)
        return r.returncode, (r.stdout or "")
    except Exception:
        return 1, ""


def _first_parent_diff(cwd, sha):
    parents = _parents(cwd, sha)
    base = parents[0] if parents else common.EMPTY_TREE
    # --no-ext-diff: common._GIT_SAFE sets `-c diff.external=` and this git treats the
    # empty value as an external diff COMMAND ("fatal: external diff died"), which
    # common.git swallows into "". --no-textconv: a subject repo's .gitattributes+textconv
    # driver executes attacker-chosen code and rewrites both diff sides to the same text —
    # silently EMPTYING the hunks — so every content-producing call forces the internal
    # machinery (the same precedent common.committed_rename_origins uses).
    if len(parents) >= 2:
        rc, remerge = _remerge_diff(cwd, sha)
        if rc == 0:
            return remerge, base  # empty here = legitimately clean merge, not a failure
        # rc != 0: --remerge-diff unavailable or died — first-parent diff is the fallback
    return _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "-M", "-C",
                "--find-copies-harder", base, sha, big=True), base


def patch_id(cwd, sha):
    """Patch identity from PLAIN PLUMBING presentation: diff-tree with no -M/-C/
    --find-copies-harder. Git's own patch-id machinery disables rename/copy detection
    because the classification is base-dependent (the same change presents as a copy
    record on one base and a plain add on another) and would break identity across
    rebase/cherry-pick. -M -C stay on the REVIEW artifact only. Root commits diff
    against the empty tree."""
    parents = _parents(cwd, sha)
    base = parents[0] if parents else common.EMPTY_TREE
    diff = _git(cwd, "diff-tree", "--no-ext-diff", "--no-textconv", "--root", "-p",
                base, sha, big=True)
    out = subprocess.run(["git", "patch-id", "--stable"], input=diff, text=True,
                         capture_output=True, cwd=cwd)
    return out.stdout.split()[0] if out.stdout.strip() else "empty_" + sha[:12]


def _commit_rename_origins(cwd, base, sha):
    """{dest_rel: orig_rel} for renames/copies IN THIS COMMIT — two-ended (base..sha).
    The one-ended common.committed_rename_origins(cwd, base) diffs base against the
    WORKING TREE, so once HEAD advances past the commit under review, later history can
    erase the R/C record (the dest deleted or rewritten) and `git show <sha>:<dest>`
    would leak the sensitive origin's content into the artifact."""
    raw = _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "-M", "-C",
               "--find-copies-harder", "--name-status", "-z", base, sha, big=True)
    fields = raw.split("\0")
    out = {}
    i = 0
    while i < len(fields):
        st = fields[i]
        i += 1
        if not st:
            continue
        if st[0] in "RC" and i + 1 < len(fields):
            out[fields[i + 1]] = fields[i]
            i += 2
        else:
            i += 1
    return out


def collect_commit_artifact(cwd, sha, config):
    """Commit analog of stop_hook.collect_artifact: reproducible from git objects only."""
    ignore_exts = {e.lower() for e in ((config or {}).get("ignore_exts") or [".md"])}
    _ignored = lambda p: os.path.splitext(p)[1].lower() in ignore_exts
    diff, base = _first_parent_diff(cwd, sha)
    changed = [p for p in _git(cwd, "diff", "--name-only", "-z", base, sha,
                               big=True).split("\0") if p.strip()]
    if changed and not any(not _ignored(p) for p in changed):
        return None, changed
    sensitive_dest = {dest for dest, orig in
                      _commit_rename_origins(cwd, base, sha).items()
                      if common.is_sensitive_path(orig)}
    diff = common.strip_ignored_sections(
        common.filter_diff(diff, extra_sensitive=sensitive_dest), ignore_exts)
    files_blob = ""
    for tf in [p for p in changed if not _ignored(p)][:5]:
        if common.is_sensitive_path(tf) or tf in sensitive_dest:
            files_blob += f"\n--- SENSITIVE FILE EXCLUDED: {tf} ---\n"
            continue
        try:  # committed state, never the working tree; --no-textconv so a subject
            # repo's textconv driver can't rewrite the blob (probed: some git builds
            # apply textconv to `show <sha>:<path>`), --no-ext-diff for uniformity
            blob = _git(cwd, "show", "--no-ext-diff", "--no-textconv", f"{sha}:{tf}",
                        big=True)
            if len(blob) < 30000:
                files_blob += f"\n--- CURRENT CONTENT: {tf} ---\n" + blob
        except Exception:
            pass
    artifact = common.scrub((diff or "") + files_blob)
    return (artifact if artifact.strip() else None), changed


COVERED_OUTCOMES = {"audited", "skipped-no-artifact"}  # success-only: these rows COVER


def reviewed_patch_ids(repo_root):
    """Covered patch-ids for ONE repo. Coverage is keyed (repo_root, patch_id) — the same
    patch landed in another gated repo is a different shipping unit — and counts only
    SUCCESS outcomes: a parked-over-cap or error row is a review that never happened, so
    its patch-id stays uncovered and the frontier/sweep naturally retries it."""
    pids = set()
    if os.path.isfile(COMMIT_REVIEWS):
        with open(COMMIT_REVIEWS, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if (row.get("repo_root") == repo_root
                            and row.get("outcome") in COVERED_OUTCOMES):
                        pids.add(row["patch_id"])
                except Exception:
                    continue
    return pids


def _new_task_id(sha):
    """ms-epoch + os.getpid() + collision counter (resolve.add_override's id pattern,
    widened for round-2 #9). A parked commit is retried later; its retry must never reuse
    the first attempt's task_id — task_id names the persisted artifact, audit json, and
    queue record. The pid guards ACROSS processes (two triggers sharing one engine tree
    in the same millisecond); the counter still disambiguates same-process retries."""
    taken = set()
    if os.path.isfile(COMMIT_REVIEWS):
        with open(COMMIT_REVIEWS, encoding="utf-8") as f:
            for line in f:
                try:
                    taken.add(json.loads(line).get("task_id"))
                except Exception:
                    continue
    base = f"c_{sha[:10]}_{int(time.time() * 1000)}_{os.getpid()}"
    tid, n = base, 1
    while tid in taken:  # same sha re-reviewed in one millisecond still gets a fresh id
        tid, n = f"{base}_{n}", n + 1
    return tid


def _claim_path(repo_root, pid):
    key = hashlib.sha256(f"{repo_root}\0{pid}".encode("utf-8")).hexdigest()[:32]
    return os.path.join(CLAIMS, key + ".claim")


def _claim(repo_root, pid):
    """Exclusive in-flight claim on (repo_root, patch_id) — round-2 #9 closure. Two
    concurrent triggers (two sessions' Stop hooks, a trigger racing the push sweep, or
    the queue drain) must not both spend seats on one patch. The arbiter is a KERNEL
    advisory lock (QA round 7 verdict after three rounds of existence-file claims:
    any protocol that identifies a claim by reading its file and takes it over by
    unlinking has an unfixable read-then-unlink ABA — the primitive itself had to
    change): the lock file is a stable per-(repo_root, patch_id) path under
    state/claims/, created once and NEVER unlinked; holding the claim is holding a
    non-blocking exclusive lock on its open fd (_locks.try_lock — fcntl.flock on
    POSIX, msvcrt.locking on Windows) for the review's whole duration. Returns the
    open locked fd, or None — CONTESTED: another process holds the lock and the
    caller skips (the journal, not the claim, is coverage, so the frontier/gate
    naturally re-checks; a queued job stays queued for a later drain). Crash-safety
    is the kernel's: a dead holder's lock vanishes with its process, however it died,
    so the next contender simply acquires — no pid tokens, no staleness windows, no
    adjudication, nothing to break."""
    path = _claim_path(repo_root, pid)
    os.makedirs(CLAIMS, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    if _locks.try_lock(fd):
        return fd
    try:
        os.close(fd)
    except OSError:
        pass
    return None  # a concurrent reviewer holds the kernel lock: contested


def _release_claim(fd):
    """Close the fd; the kernel drops the lock with it. The lock FILE stays on disk —
    it is a stable address, not an ownership token, so there is nothing to verify and
    nothing to unlink (unlinking would reintroduce the very ABA the kernel lock
    closed: a contender locking a doomed inode while a new file takes the path)."""
    try:
        os.close(fd)
    except (TypeError, OSError):
        pass


def _mark_commit_duplicates(task_id, repo_root):
    """Commit-path dedup (spec §2, R6): reclassify THIS review's just-written open rows
    against older open findings for the same repo — same place (seats._same_locus) AND same
    problem (seats._same_defect), the exact matchers convergent_findings uses. A match becomes
    status:"duplicate" via resolve.mark_duplicate (the findings file's only mutator) and is
    announced on the stream — recorded, never silent, reports never discarded. The per-turn
    path never calls this; the core gains no dedup parameter (R1 discipline)."""
    rows = resolve._load()
    new_rows = [r for r in rows if r.get("task_id") == task_id and r.get("status") == "open"]
    for row in new_rows:
        locus = seats.parse_location(row.get("location"))
        for old in rows:
            if (old.get("status") == "open" and old.get("repo_root") == repo_root
                    and old.get("task_id") != task_id
                    and seats._same_locus(locus, seats.parse_location(old.get("location")),
                                          seats.LINE_TOLERANCE)
                    and seats._same_defect(row.get("mechanism"), old.get("mechanism"))):
                if resolve.mark_duplicate(row["finding_id"], old["finding_id"]):
                    stream.emit("DUP", f"[{row['finding_id']}] duplicates open "
                                f"[{old['finding_id']}] — marked duplicate, not re-raised",
                                finding_id=row["finding_id"], dup_of=old["finding_id"],
                                task_id=task_id)
                break


def finalize_commit_review(task, outcome, source):
    """The ONE place a completed commit review becomes coverage — used by review_commit
    (the synchronous path) and by stop_hook.drain_queue (a parked commit job that drains
    later must finalize identically, or its patch-id stays uncovered and the gate
    re-reviews and re-spends the same commit at push time). Steps, in order:

    1. reclassify a degraded review: a planned seat that errored or returned no
       parseable verdict is NOT a completed cross-family review, so the journal says
       review_error (uncovered — the frontier/sweep retries, the gate blocks naming the
       cause). Per-turn callers keep the plain "audited" outcome; the reclassification
       is the commit adapter's alone (review_core stays free of behavior flags).
    2. duplicate classification against older open findings (never silent);
    3. the (repo_root, patch_id) journal row;
    4. regenerate findings.html (guarded — the view never degrades the caller)."""
    root = common.repo_root(task["cwd"])
    if (outcome.get("status") == "audited"
            and (outcome.get("n_errors", 0)
                 or outcome.get("n_parsed", outcome.get("n_runs", 0))
                 < outcome.get("n_runs", 0))):
        outcome = dict(outcome, status="review_error")
    if outcome.get("n_flagged"):
        _mark_commit_duplicates(task["task_id"], root)
    with open(COMMIT_REVIEWS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"patch_id": source.get("patch_id"), "sha": source.get("commit"),
                            "task_id": task["task_id"], "repo_root": root,
                            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "outcome": outcome.get("status")}, ensure_ascii=False) + "\n")
    try:  # same contract as resolve._rerender: absence or failure of the view is not ours
        import findings_view
        findings_view.render()
    except Exception:
        pass
    return outcome


def review_commit(cwd, sha, config, reviewed=None):
    root = common.repo_root(cwd)
    pid = patch_id(cwd, sha)
    if pid in (reviewed if reviewed is not None else reviewed_patch_ids(root)):
        return None
    claim = _claim(root, pid)
    if claim is None:
        return None  # a concurrent reviewer holds this (repo_root, patch_id): skip, don't double-spend
    try:
        msg = _git(cwd, "log", "-1", "--format=%B", sha).strip()
        task_id = _new_task_id(sha)
        artifact, changed = collect_commit_artifact(cwd, sha, config)
        task = {"task_id": task_id, "cwd": cwd, "prompt": msg, "session_id": "commit",
                "task_type": routing.derive_task_type(msg, changed, cwd, config)}
        source = {"trigger": "commit", "commit": sha, "patch_id": pid}
        outcome = {"status": "skipped-no-artifact"}
        if artifact:
            os.makedirs(ARTIFACTS, exist_ok=True)
            art_path = os.path.join(ARTIFACTS, task_id + ".diff")
            caps = (config or {}).get("packet_caps", {})
            with open(art_path, "w", encoding="utf-8") as f:
                # Artifact fidelity: persist the PACKET-CAPPED change — the same
                # seats._fit_to_budget the packet applies, with the same caps — so
                # the file findings.html renders is byte-identical to what the seats
                # received, truncation marker included. Never the raw oversized diff.
                f.write(seats._fit_to_budget(artifact, caps.get("change_chars", 40000)))
            source["artifact_path"] = art_path
            outcome = review_core.review(task, artifact, config, source=source)
        return finalize_commit_review(task, outcome, source)
    finally:
        _release_claim(claim)


def run_frontier(cwd, config, cap=50):
    reviewed = reviewed_patch_ids(common.repo_root(cwd))
    # Filter ALREADY-COVERED shas FIRST, then cap what remains: capping the raw frontier
    # starves commit cap+1 forever once the cap oldest are covered (the window never
    # advances past them, so fresh commits at the tip are never reviewed).
    pending = [s for s in _git(cwd, "rev-list", "HEAD", "--not", "--remotes",
                               "--reverse").splitlines()
               if s.strip() and patch_id(cwd, s) not in reviewed][:cap]
    for sha in pending:
        # finalize_commit_review (inside review_commit) journals and re-renders the
        # findings page per completed review — no separate batch render needed here.
        out = review_commit(cwd, sha, config, reviewed=reviewed)
        if out is not None and out.get("status") in COVERED_OUTCOMES:
            reviewed.add(patch_id(cwd, sha))
    return len(pending)


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    config = routing.load_config()
    if not config.get("enabled", True):
        return
    cwd = payload.get("cwd") or os.getcwd()
    verify_gate(cwd)  # tamper check on every pass — fail-visible, never blocking here
    check_attestation_gap(cwd)  # attestation-gap check rides with it, same identity
    if not common.is_git_repo(cwd):
        return
    if routing.is_shadow(cwd, config):
        return  # commit mode requires a live repo (spec §2 amendment); install refuses too
    run_frontier(cwd, config)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)  # observer identity: never block, never instruct
