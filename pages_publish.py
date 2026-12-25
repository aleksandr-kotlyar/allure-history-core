import shutil
from collections.abc import Callable
from pathlib import Path

from report_paths import check_disjoint


def copy_public_tree(source: Path, destination: Path) -> None:
    if not source.is_dir():
        raise RuntimeError(f"Generated public directory does not exist: {source}")
    if source.resolve() == destination.resolve():
        return
    check_disjoint(source, destination)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)


def checkout_pages(worktree: Path, branch: str, remote_url: str, git: Callable) -> None:
    print(f"Preparing Pages worktree for branch '{branch}'.")
    result = git("ls-remote", "--exit-code", "--heads", remote_url, f"refs/heads/{branch}", check=False)
    if result.returncode == 0:
        git("clone", "--single-branch", "--branch", branch, remote_url, str(worktree))
    elif result.returncode == 2:
        print(f"Storage branch '{branch}' does not exist; creating it.")
        git("init", str(worktree))
        git("-C", str(worktree), "remote", "add", "origin", remote_url)
        git("-C", str(worktree), "checkout", "--orphan", branch)
    else:
        raise RuntimeError(f"Failed to check storage branch '{branch}'. Verify repository access.")


def commit_staged_pages(worktree: Path, git: Callable, message: Callable[[], str]) -> bool:
    diff = git("-C", str(worktree), "diff", "--cached", "--quiet", check=False)
    if diff.returncode == 0:
        print("No Pages changes to publish.")
        return False
    if diff.returncode != 1:
        raise RuntimeError("Failed to check staged Pages changes.")
    git("-C", str(worktree), "commit", "-m", message())
    return True


def push_pages(
    worktree: Path,
    branch: str,
    git: Callable,
    commit: Callable[[], bool],
    rebuild: Callable[[], None],
    pause: Callable[[], None],
    push_options: tuple[str, ...] = (),
) -> None:
    def run(*args, check=True):
        return git("-C", str(worktree), *args, check=check)

    if not commit():
        return

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        remote = run("ls-remote", "--exit-code", "--heads", "origin",
                     f"refs/heads/{branch}", check=False)
        if remote.returncode == 0:
            run("fetch", "origin", branch)
            ancestor = run("merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD", check=False)
            if ancestor.returncode == 1:
                # The indexes and history depend on every snapshot in the new tree.
                run("switch", "--detach", "FETCH_HEAD")
                rebuild()
                if not commit():
                    return
            elif ancestor.returncode != 0:
                raise RuntimeError(f"Failed to compare storage branch '{branch}'.")
        elif remote.returncode != 2:
            raise RuntimeError(f"Failed to check remote storage branch '{branch}'.")

        push = run("push", *push_options, "origin", f"HEAD:{branch}", check=False)
        if push.returncode == 0:
            return
        if attempt < max_attempts:
            print(f"Pages push attempt {attempt}/{max_attempts} failed, retrying.")
            pause()

    raise RuntimeError(f"Failed to push Pages content after {max_attempts} attempts.")
