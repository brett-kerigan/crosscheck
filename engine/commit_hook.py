"""Crosscheck — commit-boundary trigger (async adapter). Observer identity: async, silent,
always exits 0, never instructs the session. The push gate is the guarantee; this is the
optimization that keeps the frontier reviewed. Spec: docs/superpowers/specs/2026-08-29-*.md"""
import hashlib, json, os, subprocess, sys, time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import common, install_gate, resolve, routing, review_core, seats, stream  # noqa: E402

COMMIT_REVIEWS = os.path.join(BASE_DIR, "commit_reviews.jsonl")
ARTIFACTS = os.path.join(BASE_DIR, "artifacts")
HEALTH = os.path.join(BASE_DIR, "health.json")
CLAIMS = os.path.join(BASE_DIR, "state", "claims")
CLAIM_STALE_S = 15 * 60  # a claim this old is a crash leftover, not a live reviewer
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


def check_attestation_gap(cwd):
    """Attestation-gap detection (spec §3), the GATE-TAMPER pattern's sibling: for a
    GATED repo, every remote-tracking head must be attested — equal to an attested pushed
    head, or made entirely of commits some attested push carried (rev-list ancestry
    against the UNION of attested local_shas; the union, not only the last row, so a
    multi-branch repo does not false-alarm). A head carrying commits no attestation
    covers means a push bypassed the gate (--no-verify, or a push from an ungated
    clone): emit GATE-GAP, latch health.json per-repo (session_hook warns every
    session). A later clean pass — an attested push whose head covers the remote —
    clears the latch. Detection, never prevention. Returns False when a gap is found."""
    import push_gate  # lazy: push_gate imports commit_hook at module load
    root = common.repo_root(cwd)
    try:
        with open(install_gate.GATE_INSTALLS, encoding="utf-8") as f:
            gated = root in json.load(f)
    except Exception:
        gated = False
    if not gated:
        return True  # not a gated repo: nothing was promised, nothing to detect
    attested = []
    if os.path.isfile(push_gate.ATTESTATIONS):
        with open(push_gate.ATTESTATIONS, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("repo_root") != root:
                    continue
                attested += (row.get("local_shas")
                             or ([row["local_sha"]] if row.get("local_sha") else []))
    # Keep only shas git still knows: a pruned or rewritten attested sha would make
    # rev-list die — and common.git would swallow the death into a silent PASS, the
    # wrong failure direction for a detector.
    attested = [a for a in dict.fromkeys(attested)
                if _git(cwd, "rev-parse", "--verify", "--quiet", a + "^{commit}").strip()]
    if not attested:
        return True  # nothing attested yet (fresh install, legacy rows): no baseline
    gaps = []
    for line in _git(cwd, "for-each-ref", "refs/remotes",
                     "--format=%(objectname) %(refname:short)", big=True).splitlines():
        parts = line.split(None, 1)
        if not parts:
            continue
        head, name = parts[0], (parts[1] if len(parts) > 1 else parts[0])
        # non-empty => the head reaches commits reachable from NO attested pushed head
        if _git(cwd, "rev-list", "-n", "1", head, "--not", *attested, big=True).strip():
            gaps.append(name)
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    latches = h.get("gate_gap") if isinstance(h.get("gate_gap"), dict) else {}
    if gaps:
        stream.emit("GATE-GAP", f"⚠ remote head(s) {', '.join(sorted(gaps))} in {root} carry "
                    f"commits no attested gated push recorded — a push bypassed the gate "
                    f"(--no-verify, or an ungated clone). Detected, not prevented.",
                    repo_root=root, refs=sorted(gaps))
        latches[root] = time.strftime("%Y-%m-%d %H:%M:%S")
        _stamp_health(gate_gap=latches)
        return False
    if root in latches:
        del latches[root]
        _stamp_health(gate_gap=latches)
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


def _claim_holder_pid(path):
    """The pid recorded in a claim file, or None (empty, torn, or legacy content)."""
    try:
        with open(path, encoding="utf-8") as f:
            return int(json.loads(f.read())["pid"])
    except Exception:
        return None


def _pid_alive(pid):
    """Is this pid a running process? PermissionError means it EXISTS but is someone
    else's — alive. Only a definite lookup failure counts as dead; anything unprovable
    honors the claim (the safe failure direction for an exclusivity arbiter)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True  # PermissionError et al.: exists, or cannot prove death
    return True


def _claim_is_stale(path):
    """A claim is a crash leftover only when BOTH hold: mtime past CLAIM_STALE_S AND the
    recorded holder pid is not alive (QA round 4: a review legitimately running longer
    than the window had its claim broken on mtime alone and was double-spent). A claim
    file with no readable pid — torn write, legacy format — falls back to mtime alone:
    aliveness is unknowable, and honoring it forever would wedge the patch."""
    try:
        if time.time() - os.path.getmtime(path) <= CLAIM_STALE_S:
            return False
    except OSError:
        return False  # raced with the holder releasing it — treat as held
    holder = _claim_holder_pid(path)
    return holder is None or not _pid_alive(holder)


def _claim(repo_root, pid):
    """Exclusive in-flight claim on (repo_root, patch_id) — round-2 #9 closure. Two
    concurrent triggers (two sessions' Stop hooks, a trigger racing the push sweep, or
    the queue drain) must not both spend seats on one patch: O_CREAT|O_EXCL is the
    atomic arbiter. Returns the claim fd, or None when a live concurrent reviewer holds
    it (caller skips — the journal, not the claim, is coverage, so the frontier/gate
    naturally re-checks). The file records {pid, start_ts}; _claim_is_stale breaks only
    genuinely dead holders' claims."""
    path = _claim_path(repo_root, pid)
    os.makedirs(CLAIMS, exist_ok=True)
    for _ in range(2):  # second attempt only after breaking a stale claim
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _claim_is_stale(path):
                try:
                    os.unlink(path)  # dead holder: break it and take the claim
                except OSError:
                    pass  # raced with another breaker — the retry arbitrates
                continue
            return None
        try:
            os.write(fd, json.dumps({"pid": os.getpid(),
                                     "start_ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                                    ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass  # unreadable content degrades to the mtime-only stale rule
        return fd
    return None


def _release_claim(fd, repo_root, pid):
    """Read-check-unlink: unlink only while the file still records OUR pid. After a
    takeover (another process deemed this claim stale, broke it, and re-claimed), a
    blind unlink would silently destroy the new owner's exclusivity."""
    try:
        os.close(fd)
    except OSError:
        pass
    path = _claim_path(repo_root, pid)
    if _claim_holder_pid(path) == os.getpid():
        try:
            os.unlink(path)
        except OSError:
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
    claim_fd = _claim(root, pid)
    if claim_fd is None:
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
        _release_claim(claim_fd, root, pid)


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
