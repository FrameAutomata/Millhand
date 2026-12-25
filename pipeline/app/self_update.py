"""Template self-update: pull the maintainer's latest changes into a user's copy.

Copies are made via GitHub's "Use this template", so they have NO fork/git link
to the source. update_available() therefore checks whether the template's latest
`main` commit is in the cloud copy's history (via the gh API) and in the local
clone's (via git), rather than a cross-repo compare. apply_update() brings the
clone level with its own cloud copy, merges the template, and pushes, which
updates BOTH the clone running the UI and the cloud copy in one synchronous step,
and puts the clone back as it was when a merge fails.

The update-from-template.yml workflow covers users who update from the Actions
tab, or weekly, without a local clone. It updates the cloud copy only.
"""

import os
import subprocess
from pathlib import Path

from pipeline.app import gh

TEMPLATE_REPO = "FrameAutomata/Millhand"
TEMPLATE_URL = f"https://github.com/{TEMPLATE_REPO}.git"


def update_available(repo_root: Path, copy_repo: str | None = None,
                     template_repo: str = TEMPLATE_REPO) -> dict:
    """Whether the template has commits the user's cloud copy, or the clone at
    `repo_root`, doesn't have yet.

    Returns {"available": bool, "template_sha": str} (or {"available": False,
    "reason": ...} when there's nothing to check)."""
    copy = copy_repo or gh._target_repo()
    if not copy:
        return {"available": False, "reason": "no repo configured"}
    if copy.lower() == template_repo.lower():
        return {"available": False, "reason": "this is the template repo"}

    template_sha = gh._run(["api", f"repos/{template_repo}/commits/main", "--jq", ".sha"]).strip()
    try:
        # 200 (any output) = the cloud copy already contains that commit.
        gh._run(["api", f"repos/{copy}/commits/{template_sha}", "--silent"])
    except gh.GhError as e:
        # GitHub answers 422 "No commit found for SHA" for a commit a repository
        # lacks. A 404 is a repository this gh sign-in can't see: an error, like
        # any other. "HTTP" is part of the match because the message can also
        # hold the sha, which may contain the digits.
        if "HTTP 422" not in str(e):
            raise
        return {"available": True, "template_sha": template_sha}
    return {"available": _clone_lacks(repo_root, template_sha), "template_sha": template_sha}


def _clone_lacks(repo_root: Path, sha: str) -> bool:
    """Whether the local clone is missing commit `sha`. It can be weeks behind a
    cloud copy that has it, since the weekly update reaches only the cloud.
    False when there is no clone, or no git, to ask."""
    if not (repo_root / ".git").exists():
        return False
    history = _run_git(repo_root, "rev-list", "HEAD")
    return history.returncode == 0 and sha not in history.stdout.split()


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    # quotePath: a file name with an accent is shown as it is, not as octal codes.
    cmd = ["git", "-C", str(repo_root), "-c", "core.quotePath=false", *args]
    # Without a saved sign-in git would ask in the terminal behind the browser,
    # and wait there while the page says nothing. Failing says what to do.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(cmd, capture_output=True, text=True, env=env,
                              encoding="utf-8", errors="replace")
    except OSError as e:      # no git on this machine
        return subprocess.CompletedProcess(cmd, 127, "", f"git could not be started ({e})")


def _reason(cp: subprocess.CompletedProcess) -> str:
    """The one line of git's output that says what went wrong. Not the last one:
    a refused push ends in general advice, below the "! [rejected] ..." line."""
    lines = [line.strip() for line in (cp.stderr or cp.stdout).splitlines() if line.strip()]
    told = [line for line in lines if line.startswith(("! ", "fatal:", "error:"))]
    return (told or lines or ["git gave no reason"])[0].removeprefix("! ")


def _names(files: list[str]) -> str:
    more = f" and {len(files) - 5} more" if len(files) > 5 else ""
    return ", ".join(files[:5]) + more


def _stand_in_identity(repo_root: Path) -> list[str]:
    """`git -c` options for the name and email the person has not set. git refuses
    to make a merge commit without them, and they may never have needed any. Used
    for one command at a time: nothing is written to their git config."""
    options = []
    for key, value in (("user.name", "Millhand"), ("user.email", "millhand@localhost")):
        if not _run_git(repo_root, "config", key).stdout.strip():
            options += ["-c", f"{key}={value}"]
    return options


def apply_update(repo_root: Path, template_url: str = TEMPLATE_URL) -> dict:
    """Merge the cloud copy's main and then the template's into the local clone,
    and push the result to the cloud copy if it lacks any of it.

    Returns {"ok": True, "updated": bool}, where updated means the clone changed
    or something was pushed, or {"ok": False, "error": ...}, with "conflict": True
    on a merge conflict. Only a failed push leaves the clone changed, and the next
    press sends what it could not. The errors are shown to the person as they are."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return _run_git(repo_root, *args)

    if not (repo_root / ".git").exists():
        return {"ok": False, "error": "This Millhand folder is not a git clone, so it can't update "
                                      "itself. Clone your copy from GitHub and run setup.sh there."}
    head = git("rev-parse", "HEAD")
    if head.returncode != 0:
        return {"ok": False, "error": f"git can't read this Millhand folder: {_reason(head)}"}
    before = head.stdout.strip()

    # Only update the main branch: merging template/main into a feature branch
    # would pollute it and leave the cloud copy's main un-updated.
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != "main":
        return {"ok": False, "error": f"Switch to the 'main' branch to update (currently on '{branch}')."}

    # The person's own merge, half done (our conflict message can lead to one).
    # fail() would abort it, and lose what they have already settled.
    if git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        return {"ok": False, "error": "A merge in this folder was started and not finished. To finish it, "
                                      "fix the files git status names, run git add for each one you want "
                                      "and git rm for each one you don't, then git commit. To drop it "
                                      "instead, run git merge --abort. Then press Update again."}

    # Tracked files only: an untracked one matters only when it is in the way.
    changed = [line[3:] for line in
               git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()]
    if changed == ["package-lock.json"]:
        # `npm install` rewrites it in a setup without #236's fix.
        return {"ok": False, "error": "package-lock.json was changed, most likely by an earlier setup. "
                                      "Run this in your Millhand folder, then press Update again: "
                                      "git checkout HEAD package-lock.json"}
    if changed:
        return {"ok": False, "error": f"You have uncommitted changes to {_names(changed)}. Commit them, "
                                      "or undo them with git checkout HEAD and the file's name (that "
                                      "throws the changes away), then press Update again."}

    def fail(error: str, **more) -> dict:
        """Put the clone back as it was. Neither command discards an edit, and
        --abort with no merge under way does nothing."""
        git("merge", "--abort")
        git("reset", "--keep", before)
        return {"ok": False, "error": error, **more}

    # The cloud copy first. After a weekly update it is ahead of this clone, and
    # a template merge made without it can't be pushed.
    identity = _stand_in_identity(repo_root)
    for ours, name, source in (("this Millhand folder", "your copy on GitHub", "origin"),
                               ("your copy", "the template", template_url)):
        fetched = git("fetch", source, "main")
        if fetched.returncode != 0:
            return fail(f"Couldn't get the latest version of {name}, so nothing was changed. Check your "
                        "internet connection and press Update again. If that does not help, run gh auth "
                        "setup-git, which lets git use your GitHub sign-in, and try once more. git said: "
                        f"{_reason(fetched)}")
        # Asked before the merge, because git overwrites a file .gitignore names
        # (a resume, config/search.yml, .env) without a word.
        added = git("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", "HEAD", "FETCH_HEAD")
        in_the_way = [f for f in added.stdout.split("\0") if f and (repo_root / f).exists()]
        if in_the_way:
            return fail("Nothing was changed: the update adds files your Millhand folder already "
                        f"has. Move or rename yours, then press Update again: {_names(in_the_way)}")
        # --allow-unrelated-histories is required, not defensive. Copies are made
        # with "Use this template", which starts a fresh root commit, so a copy
        # and the template share no ancestor and `git merge` refuses outright.
        # That is EVERY copy's first update, not an edge case. After the first
        # merge a shared ancestor exists and the flag is a no-op.
        merged = git(*identity, "merge", "--no-edit", "--allow-unrelated-histories", "FETCH_HEAD")
        if merged.returncode == 0:
            continue
        conflicts = git("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
        if conflicts:
            pull = " ".join(["git", *identity, "pull --no-rebase --no-edit --allow-unrelated-histories"])
            command = f"{pull} -X theirs {source} main"
            if git("rev-parse", "HEAD").stdout.strip() != before:
                # fail() takes the cloud copy's commits out again, and without
                # them the command would settle this against the wrong files.
                command = f"{pull} origin main; {command}"
            return fail(f"Nothing was changed: {ours} and {name} have different versions of "
                        f"{_names(conflicts)}. To use the ones from {name}, run this in your Millhand "
                        "folder, then press Update again (it replaces your own edits to those files, if "
                        f"you made any): {command}", conflict=True)
        return fail(f"Nothing was changed: git couldn't merge {name}. git said: {_reason(merged)}")

    moved = git("rev-parse", "HEAD").stdout.strip() != before
    if git("merge-base", "--is-ancestor", "HEAD", "origin/main").returncode == 0:
        return {"ok": True, "updated": moved}
    pushed = git("push", "origin", "HEAD")
    if pushed.returncode != 0:
        return {"ok": False, "error": "The update is in this folder, so restart the UI to use it. Your copy "
                                      "on GitHub did not get it, because the push failed. Press Update "
                                      "again to retry. If it keeps failing, run git push in the folder to "
                                      f"see what it needs. git said: {_reason(pushed)}"}
    return {"ok": True, "updated": True}
