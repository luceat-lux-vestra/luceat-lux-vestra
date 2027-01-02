"""Generate profile-only changes and open one ordinary PR from trusted main."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlencode
from xml.parsers import expat

if __package__:
    from .github_metrics_snapshot import SNAPSHOT_PATH, load_snapshot
    from .render_github_overview import overview_svg
    from .update_profile import TOKEN as NATIVE_API_TOKEN
    from .update_profile import github_json, metric_asset_contents
else:
    from github_metrics_snapshot import SNAPSHOT_PATH, load_snapshot
    from render_github_overview import overview_svg
    from update_profile import TOKEN as NATIVE_API_TOKEN
    from update_profile import github_json, metric_asset_contents

REPOSITORY = "luceat-lux-vestra/luceat-lux-vestra"
OWNER = REPOSITORY.split("/", 1)[0]
PAT_ENVIRONMENT_KEY = "PROFILE_REFRESH_PR_TOKEN"
PREPARED_DIGEST = "PROFILE_REFRESH_PREPARED_DIGEST"
BASE_REF = "refs/heads/main"
BRANCH_PREFIX = "automation/profile-refresh-"
BRANCH_PATTERN = re.compile(r"automation/profile-refresh-[1-9][0-9]*-[1-9][0-9]*")
MARKER = "<!-- managed-profile-refresh:v1 -->"
TITLE = "chore: refresh profile activity"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
GENERATED = frozenset({
    "README.md",
    SNAPSHOT_PATH,
    "assets/github-contributions-dark.svg",
    "assets/github-contributions-light.svg",
    "assets/github-overview-dark.svg",
    "assets/github-overview-light.svg",
    "assets/github-stats-dark.svg",
    "assets/github-stats-light.svg",
})
SECTIONS = ("SELECTED-WORK", "LATEST-WRITING", "OSS-NOTABLE", "OSS-CONTRIBUTIONS")
MAX_SVG_BYTES = 1024 * 1024
PERIODIC_SNAPSHOT_DAYS = 7
PAGE_SIZE = 100
MAX_PAGES = 30  # GitHub's pull-request files endpoint returns at most 3000.


def require(condition, message):
    """Abort the refresh when an expected safety invariant is false."""
    if not condition:
        raise RuntimeError(message)


def executable_path(name):
    """Accept only the workflow's host Git, GitHub CLI or running Python interpreter."""
    require(name in ("git", "gh", sys.executable), "Unexpected workflow executable")
    path = shutil.which(name)
    require(path is not None and Path(path).is_absolute(), f"Missing absolute executable path: {name}")
    if name != sys.executable:
        require(not Path(path).resolve().is_relative_to(Path.cwd().resolve()), "Executable resolved inside checkout")
    return path


def git(*args):
    """Run only read-only Git operations and return stdout for exact comparison."""
    require(args and args[0] in ("status", "diff", "show", "rev-parse", "log"), "Unexpected Git read operation")
    return subprocess.check_output([executable_path("git"), *args], shell=False)


def run(*args):
    """Run only fixed generators and approved Git publication subcommands without a shell."""
    require(args, "Missing workflow command")
    if args[0] == sys.executable:
        require(args[1:] in (
            ("scripts/update_selected_work.py",), ("scripts/update_profile.py",),
            ("scripts/render_github_overview.py",),
        ), "Unexpected profile generator")
    else:
        require(args[0] == "git" and len(args) > 1 and args[1] in ("switch", "add", "diff", "-c", "push"),
                "Unexpected Git publication operation")
    subprocess.run((executable_path(args[0]), *args[1:]), check=True, shell=False)


def api(path):
    """Use the native token and bounded GitHub HTTPS transport for the fixed repository inventory."""
    require(re.fullmatch(
        rf"repos/{re.escape(REPOSITORY)}/(?:git/ref/heads/main|pulls(?:/[1-9][0-9]*(?:/files)?)?)(?:\?[A-Za-z0-9_&=%+.-]+)?",
        path,
    ), "Unexpected GitHub inventory path")
    require(NATIVE_API_TOKEN, "Native GitHub inventory token required")
    return github_json("/" + path)


def paginated(path):
    """Bounded complete pagination, rejecting an unproven last page."""
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        rows = api(f"{path}{separator}per_page={PAGE_SIZE}&page={page}")
        require(isinstance(rows, list) and len(rows) <= PAGE_SIZE, "Invalid API page")
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
    raise RuntimeError("API pagination limit reached; do not assume complete inventory")


def current_main():
    """Read and validate the current main branch commit identity."""
    result = api(f"repos/{REPOSITORY}/git/ref/heads/main")
    require(result.get("ref") == BASE_REF, "Invalid main ref response")
    sha = result.get("object", {}).get("sha")
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha), "Invalid main SHA")
    return sha


def pr_shape(pr):
    """Reject ambiguous reserved-namespace ownership, not just its branch name."""
    head = pr.get("head") or {}
    ref = head.get("ref")
    if not isinstance(ref, str) or not ref.startswith(BRANCH_PREFIX):
        return False
    repository = (head.get("repo") or {}).get("full_name")
    require(
        isinstance(repository, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository),
        "Reserved refresh branch has unknown repository ownership",
    )
    # A confirmed fork branch cannot occupy the destination's local ref.
    # It remains a human PR, so ordinary generated-path overlap still applies.
    if repository.lower() != REPOSITORY.lower():
        return False
    user = pr.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    message = "Reserved refresh branch has unverified ownership; do not alter it"
    require(BRANCH_PATTERN.fullmatch(ref), message)
    require(isinstance(login, str) and login.lower() == OWNER.lower(), message)
    require((pr.get("body") or "").splitlines()[:1] == [MARKER] and pr.get("title") == TITLE, message)
    return True


def _initial_pr_inventory(pr, detail):
    """Bind the initial open-main PR detail to the inventory head and known file count."""
    count = detail.get("changed_files")
    require(type(count) is int and 0 <= count < PAGE_SIZE * MAX_PAGES, "Unknown PR file count")
    sha = (detail.get("head") or {}).get("sha")
    message = "PR changed during inventory inspection"
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha), message)
    require(sha == (pr.get("head") or {}).get("sha"), message)
    require(detail.get("state") == "open" and (detail.get("base") or {}).get("ref") == "main", message)
    return sha, count


def _inventory_file_paths(number):
    """Collect distinct changed file paths, including both names for every rename."""
    seen = set()
    affected = set()
    for row in paginated(f"repos/{REPOSITORY}/pulls/{number}/files"):
        name = row.get("filename")
        require(isinstance(name, str) and name and name not in seen, "Invalid PR file inventory")
        seen.add(name)
        affected.add(name)
        previous = row.get("previous_filename")
        if row.get("status") == "renamed":
            require(isinstance(previous, str) and previous, "Missing rename source")
        if previous is not None:
            require(isinstance(previous, str) and previous, "Invalid rename source")
            affected.add(previous)
    return affected, len(seen)


def changed_pr_paths(pr):
    """Inventory changed and renamed paths under a stable open-head fence."""
    number = pr["number"]
    detail = api(f"repos/{REPOSITORY}/pulls/{number}")
    sha, count = _initial_pr_inventory(pr, detail)
    affected, seen_count = _inventory_file_paths(number)
    after = api(f"repos/{REPOSITORY}/pulls/{number}")
    message = "PR changed during inspection; defer refresh"
    require(seen_count == count and after.get("changed_files") == count, message)
    require(after.get("state") == "open" and (after.get("base") or {}).get("ref") == "main", message)
    require((after.get("head") or {}).get("sha") == sha, message)
    return affected


def preflight(base):
    """Preserve main and pending review heads; stop on human overlap."""
    if current_main() != base:
        print("Profile refresh deferred: main advanced.")
        return False
    managed = []
    human = []
    seen = set()
    for pr in paginated(f"repos/{REPOSITORY}/pulls?state=open&base=main"):
        number = pr.get("number")
        message = "Invalid open PR inventory"
        require(type(number) is int and number > 0, message)
        require(number not in seen, message)
        require(pr.get("state") == "open" and (pr.get("base") or {}).get("ref") == "main", message)
        seen.add(number)
        paths = changed_pr_paths(pr)
        if pr_shape(pr):
            require(paths and paths <= GENERATED, "Managed PR changed unexpected paths; inspect before continuing")
            managed.append(number)
        elif paths & GENERATED:
            human.append(number)
    require(len(managed) <= 1, "Multiple managed refresh PRs; inspect before continuing")
    if managed:
        print(f"Profile refresh deferred: managed PR #{managed[0]} already open.")
        return False
    if human:
        print("Profile refresh deferred: overlapping PR(s) " + ", ".join(f"#{n}" for n in human))
        return False
    if current_main() != base:
        print("Profile refresh deferred: main advanced during PR inspection.")
        return False
    return True


def readme_skeleton(data):
    """Remove only the four exact managed regions; preserve every other byte."""
    ranges = []
    previous_end = 0
    # Validate every marker against the original bytes before removing any
    # region, so a duplicate nested in an earlier managed region cannot hide.
    for name in SECTIONS:
        start = f"<!-- {name}:START -->".encode()
        end = f"<!-- {name}:END -->".encode()
        require(data.count(start) == data.count(end) == 1, "Ambiguous README section")
        begin = data.index(start)
        finish = data.index(end)
        require(previous_end <= begin and begin + len(start) <= finish, "Reordered README section")
        ranges.append((begin + len(start), finish))
        previous_end = finish + len(end)
    for begin, finish in reversed(ranges):
        data = data[:begin] + data[finish:]
    return data


def _reject_svg_declaration(*_args):
    """Reject DTD and entity declarations before expansion or external retrieval."""
    raise RuntimeError("Unexpected XML declaration")


def validate_generated_svg(path):
    """Bound and validate locally generated UTF-8 SVG data before publication."""
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_SVG_BYTES + 1)
    require(len(data) <= MAX_SVG_BYTES, "Generated SVG exceeds size limit")
    text = data.decode("utf-8")
    roots = []
    parser = expat.ParserCreate(namespace_separator="}")

    def start(name, _attributes):
        """Capture the root tag without retaining a full XML tree."""
        if not roots:
            roots.append(name)

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = _reject_svg_declaration
    parser.EntityDeclHandler = _reject_svg_declaration
    parser.ExternalEntityRefHandler = _reject_svg_declaration
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(text, True)
    except expat.ExpatError as exc:
        raise RuntimeError("Invalid SVG") from exc
    require(roots == ["http://www.w3.org/2000/svg}svg"], "Invalid SVG")


def changed_generated_files():
    """Require generated-only regular file changes and preserve unmanaged README content."""
    raw = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    require(not git("diff", "--summary"), "Unexpected file mode or type change")
    paths = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        require(record[:3] == b" M ", "Unexpected generated change type")
        path = record[3:].decode("utf-8")
        require(path in GENERATED and path not in paths, "Unexpected generated path")
        file = Path(path)
        require(file.is_file() and not file.is_symlink(), "Generated file is not regular")
        paths.add(path)
    skeleton = readme_skeleton(Path("README.md").read_bytes())
    if "README.md" in paths:
        require(
            readme_skeleton(git("show", "HEAD:README.md")) == skeleton,
            "Unmanaged README content changed",
        )
    for path in paths - {"README.md", SNAPSHOT_PATH}:
        validate_generated_svg(path)
    if SNAPSHOT_PATH in paths:
        load_snapshot(Path(SNAPSHOT_PATH).read_bytes())
    return sorted(paths)


def _snapshot_files(snapshot):
    """All six visible SVG variants must be byte-identical to this one snapshot."""
    contents = metric_asset_contents(snapshot)
    for theme, dark in (("light", False), ("dark", True)):
        contents[f"github-overview-{theme}.svg"] = overview_svg(snapshot, dark=dark)
    return {"assets/" + name: data.encode("utf-8") for name, data in contents.items()}


def _validated_snapshot(ref=None):
    def read(path):
        return Path(path).read_bytes() if ref is None else git("show", f"{ref}:{path}")
    snapshot = load_snapshot(read(SNAPSHOT_PATH))
    for path, expected in _snapshot_files(snapshot).items():
        require(read(path) == expected, "Generated SVG does not match its canonical metrics snapshot")
    return snapshot


def _published_snapshot_day(base):
    """Actual protected-main publication history, not a stale PR's generation date."""
    require(git("rev-parse", "--is-shallow-repository").strip() == b"false", "Snapshot publication history is shallow")
    raw = git("log", "-1", "--first-parent", "--format=%cI", base, "--", SNAPSHOT_PATH).decode("ascii").strip()
    try:
        published = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise RuntimeError("Missing verified snapshot publication date") from exc
    require(published.tzinfo is not None, "Snapshot publication date lacks timezone")
    return published.astimezone(UTC).date()


def _independent_periodic_change(prior, current):
    """Weekly eligibility ignores self-generated PRs and ambiguous calendar-only dates.

    The displayed raw PR total is never used as independent evidence: delayed
    indexing of historical managed PRs can change it in either direction.
    Separately qualified outside-profile and manual profile counts are safe.
    """
    if prior.public_issues != current.public_issues:
        return True
    if prior.outside_profile_prs is not None and (
        prior.outside_profile_prs, prior.manual_profile_prs
    ) != (current.outside_profile_prs, current.manual_profile_prs):
        return True
    # Date/window movement with unchanged zero activity cannot qualify. Expiry
    # of a genuine nonzero day changes the rolling metric itself, not just the
    # date. GitHub can date commit contributions by the commit timestamp's
    # offset, while managed lifecycle evidence stores UTC dates. Calendar-only
    # changes on the recorded day or either adjacent day remain ambiguous.
    # Ordinals keep the bounded comparison valid even at date.min/date.max.
    old, new = dict(prior.days), dict(current.days)
    managed = set(prior.managed_days) | set(current.managed_days)
    ambiguous = {date.fromisoformat(day).toordinal() + offset for day in managed for offset in (-1, 0, 1)}
    return any(old.get(day, 0) != new.get(day, 0) and date.fromisoformat(day).toordinal() not in ambiguous
               for day in old.keys() | new.keys())


def publication_reason(base, paths, *, today=None):
    """Requalify actual content in both steps; only genuine stats-only changes may publish."""
    require(paths and set(paths) <= GENERATED, "Invalid generated publication paths")
    prior, current = _validated_snapshot(base), _validated_snapshot()
    today = today or datetime.now(UTC).date()
    require(current.end == today.isoformat() and current.end >= prior.end,
            "Prepared metrics snapshot date is stale or future")
    require(current.managed_refreshes is not None, "Prepared metrics lack managed refresh evidence")
    if prior.managed_refreshes is not None:
        require(current.managed_refreshes >= prior.managed_refreshes and set(prior.managed_days) <= set(current.managed_days),
                "Managed refresh history regressed")
    published = _published_snapshot_day(base)
    require(published <= today and published.isoformat() >= prior.end, "Unverified snapshot publication date")
    if "README.md" in paths:
        return "managed README content"
    if prior == current or SNAPSHOT_PATH not in paths:
        return None
    if (prior.repos, prior.stars) != (current.repos, current.stars):
        return "owned public repository/star change"
    if (today - published).days < PERIODIC_SNAPSHOT_DAYS:
        return None
    return "independent periodic metrics change" if _independent_periodic_change(prior, current) else None


class PrCreationRejected(RuntimeError):
    """The fixed GitHub POST returned an explicit rejection status."""


def http_response(output):
    # gh api --include prints the status line with LF but headers with CRLF.
    # Parse the status separately, then require a consistent header block.
    """Extract a qualified status and JSON body from the CLI HTTP receipt; fail on ambiguity."""
    status_line, status_end, rest = output.partition(b"\n")
    if status_line.endswith(b"\r"):
        status_line = status_line[:-1]
    match = re.fullmatch(rb"HTTP/[123](?:\.[0-9]+)? ([0-9]{3})(?: [\x09\x20-\x7e\x80-\xff]*)?", status_line)
    require(status_end and match, "PR creation response is uncertain")
    newline = b"\r\n"
    headers, separator, body = rest.partition(newline * 2)
    if not separator:
        newline = b"\n"
        headers, separator, body = rest.partition(newline * 2)
    require(separator and headers, "PR creation response is uncertain")
    media_types = []
    for line in headers.split(newline):
        name, colon, value = line.partition(b":")
        require(
            colon and re.fullmatch(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name)
            and all(b == 9 or 32 <= b < 127 or b >= 128 for b in value),
            "PR creation response has invalid headers",
        )
        if name.lower() == b"content-type":
            media_types.append(value.strip())
    require(
        len(media_types) == 1 and re.fullmatch(
            rb'application/json(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8"))?', media_types[0], re.I,
        ),
        "PR creation response has unqualified media type",
    )
    return int(match.group(1)), body


def strict_json(body):
    """Decode UTF-8 JSON while rejecting duplicate keys and nonstandard constants."""
    def reject_constant(_value):
        """Reject nonstandard numeric constants rather than accepting ambiguous provider data."""
        raise ValueError("Nonstandard JSON constant")

    def unique_object(pairs):
        """Build one JSON object while rejecting duplicate field names."""
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result

    return json.loads(body.decode("utf-8"), parse_constant=reject_constant, object_pairs_hook=unique_object)


def require_pat(token):
    # Format is only a sanity check, not a claim about actual token permissions.
    """Check the configured publication token format without claiming that its permissions are valid."""
    require(
        any(token.startswith(prefix) and len(token) > len(prefix) for prefix in ("github_pat_", "ghp_"))
        and not any(c.isspace() for c in token),
        "Configure the approved classic public_repo or fine-grained profile PR token",
    )


def pat_environment(token):
    """Provide the PAT only to the fixed identity and PR subprocesses."""
    require_pat(token)
    env = os.environ.copy()
    # Only the fixed GitHub identity/PR commands receive the PAT. Git, the
    # generators, inventory and cleanup keep the ordinary workflow token.
    for key in ("GITHUB_TOKEN", PAT_ENVIRONMENT_KEY, "GH_DEBUG", "GH_HOST"):
        env.pop(key, None)
    env["GH_TOKEN"] = token
    return env


def verify_pat_owner(token):
    """Verify that the publication token belongs to the configured profile owner."""
    try:
        login = subprocess.check_output(
            [executable_path("gh"), "api", "--hostname", "github.com", "user", "--jq", ".login"],
            env=pat_environment(token), stderr=subprocess.PIPE, shell=False,
        ).decode("utf-8").strip()
    except (subprocess.CalledProcessError, UnicodeDecodeError, OSError):
        raise RuntimeError("Profile PR token identity could not be verified") from None
    require(login.lower() == OWNER.lower(), "Profile PR token is not owned by the expected account")


def create_profile_pr(branch, token):
    """Open the one managed PR and distinguish explicit rejection from an uncertain creation outcome."""
    require(BRANCH_PATTERN.fullmatch(branch), "Invalid managed branch")
    try:
        output = subprocess.check_output(
            [executable_path("gh"), "api", "--hostname", "github.com", "--include", f"repos/{REPOSITORY}/pulls", "--method", "POST",
             "-f", f"title={TITLE}", "-f", f"head={branch}", "-f", "base=main",
             "-f", f"body={MARKER}\nGenerated managed README sections and/or canonical profile metric snapshot and SVGs only. Ordinary review and merge required."],
            env=pat_environment(token), stderr=subprocess.PIPE, shell=False,
        )
    except subprocess.CalledProcessError as exc:
        # Only documented, explicit creation-rejection responses qualify for
        # reconciliation. Transport errors, 5xx, or malformed responses do not.
        status, body = http_response(exc.output or b"")
        if status in (403, 422):
            try:
                receipt = strict_json(body)
            except ValueError:
                receipt = None
            if isinstance(receipt, dict) and isinstance(receipt.get("message"), str) and receipt["message"].strip():
                raise PrCreationRejected(f"PR creation rejected (HTTP {status})") from None
        raise RuntimeError("PR creation outcome is uncertain; preserve branch") from None
    status, body = http_response(output)
    require(status == 201, "PR creation outcome is uncertain; preserve branch")
    return strict_json(body)


def cleanup_rejected_branch(branch, head):
    """Remove only this run’s exact orphaned ref after a complete PR-absence check."""
    require(BRANCH_PATTERN.fullmatch(branch), "Invalid managed branch")
    require(re.fullmatch(r"[0-9a-f]{40}", head), "Invalid generated head")
    query = urlencode({"state": "all", "head": f"{OWNER}:{branch}"})
    # The original POST might have collided with an already-created PR.
    # A PR in ANY state, or an incomplete/error result, prevents deletion.
    for _ in paginated(f"repos/{REPOSITORY}/pulls?{query}"):
        print("PR record exists for this branch; preserve it.")
        return
    ref = f"refs/heads/{branch}"
    # This exact run created the unique ref successfully. The lease rejects
    # a moved ref, and only this ref can be deleted. GitHub provides no atomic
    # PR-absence/ref-delete operation: an independently created PR at the same
    # unchanged head after the lookup is not covered by the Git lease.
    run("git", "push", f"--force-with-lease={ref}:{head}", "origin", f":{ref}")
    print("Removed this run's confirmed orphan branch after PR rejection.")


def generated_digest(base, paths, ref=None):
    # Bind the exact base and every generated path/byte, across step boundary,
    # then rebind the index and actual commit before any remote push.
    """Bind the base commit and sorted generated path byte digests to a preparation receipt."""
    records = []
    for path in sorted(paths):
        data = Path(path).read_bytes() if ref is None else git("show", f"{ref}:{path}")
        records.append((path, hashlib.sha256(data).hexdigest()))
    payload = json.dumps({"base": base, "files": records}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _commit_generated_refresh(base, paths, branch, expected_digest):
    """Create a fresh local branch and confirm the staged and committed generation receipt."""
    require(BRANCH_PATTERN.fullmatch(branch), "Invalid managed branch")
    require(publication_reason(base, paths), "No qualified generated publication change")
    # Create a fresh branch only; never modify main or an existing review HEAD.
    run("git", "switch", "-c", branch)
    run("git", "add", "--", *paths)
    require(
        git("diff", "--cached", "--name-only", "-z").split(b"\0")[:-1]
        == [path.encode() for path in paths],
        "Staged path inventory mismatch",
    )
    require(not git("diff", "--cached", "--summary"), "Unexpected staged file mode or type change")
    require(generated_digest(base, paths, ref="") == expected_digest, "Staged generated content changed")
    run("git", "diff", "--cached", "--check")
    run("git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}",
        "commit", "-m", TITLE)
    head = git("rev-parse", "HEAD").decode().strip()
    require(git("rev-parse", "HEAD^").decode().strip() == base, "Generated commit base changed")
    require(
        git("diff", "--name-only", "-z", base, head).split(b"\0")[:-1]
        == [path.encode() for path in paths]
        and not git("diff", "--summary", base, head)
        and generated_digest(base, paths, ref=head) == expected_digest,
        "Committed generated content changed",
    )
    return head


def publish(base, paths, branch, token, expected_digest):
    """Verify the generation receipt and open an ordinary reviewable PR."""
    head = _commit_generated_refresh(base, paths, branch, expected_digest)
    if not preflight(base):
        return
    # An empty expected value means the remote ref MUST NOT exist. It does
    # not permit rewriting any existing branch, including one from this job.
    ref = f"refs/heads/{branch}"
    run("git", "push", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    if not preflight(base):
        print("Generated branch retained without a PR after a concurrent change.")
        return
    try:
        result = create_profile_pr(branch, token)
    except PrCreationRejected:
        try:
            cleanup_rejected_branch(branch, head)
        except (RuntimeError, subprocess.CalledProcessError, ValueError, OSError):
            print("Orphan cleanup not confirmed; no retry.")
        raise
    require(
        result.get("state") == "open" and pr_shape(result)
        and (result.get("head") or {}).get("sha") == head
        and (result.get("base") or {}).get("ref") == "main",
        "Created PR did not match expected generated branch",
    )
    print(f"Generated profile refresh PR #{result['number']} opened; ordinary review required.")


def hosted_context():
    """Bind the trusted workflow event, checkout commit and unique managed branch."""
    require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Unexpected repository")
    require(os.environ.get("GITHUB_REF") == BASE_REF, "Refresh only from main")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    branch = f"{BRANCH_PREFIX}{run_id}-{attempt}"
    require(BRANCH_PATTERN.fullmatch(branch), "Invalid hosted run identity")
    base = git("rev-parse", "HEAD").decode().strip()
    require(base == os.environ.get("GITHUB_SHA"), "Checkout does not match triggering commit")
    return base, branch


def write_prepare_output(digest=None):
    """Emit the publication decision and optional verified digest for the next workflow step."""
    destination = os.environ.get("GITHUB_OUTPUT")
    require(destination, "Missing workflow output path")
    with Path(destination).open("a", encoding="utf-8") as output:
        output.write(f"publish={'true' if digest else 'false'}\n")
        if digest is not None:
            require(re.fullmatch(r"[0-9a-f]{64}", digest), "Invalid prepared digest")
            output.write(f"digest={digest}\n")


def prepare():
    # This step is never supplied the PAT. Do not run generators if it is
    # accidentally present; the separate publication step injects it later.
    """Generate and inspect profile changes without the publication token; defer on overlap or no substantive change."""
    require(PAT_ENVIRONMENT_KEY not in os.environ, "PR token must not be present during generation")
    base, _branch = hosted_context()
    require(not git("status", "--porcelain=v1", "-z", "--untracked-files=all"), "Dirty checkout")
    if not preflight(base):
        write_prepare_output()
        return
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    for script in ("update_selected_work.py", "update_profile.py", "render_github_overview.py"):
        run(sys.executable, f"scripts/{script}")
    paths = changed_generated_files()
    if not paths:
        print("Profile content is already current.")
        write_prepare_output()
        return
    reason = publication_reason(base, paths)
    if reason is None:
        print("No independently qualified profile change; retain the last published snapshot.")
        write_prepare_output()
        return
    print(f"Profile refresh qualified: {reason}.")
    write_prepare_output(generated_digest(base, paths))


def publish_prepared():
    # This step does not run generators. The explicit identity/PR commands
    # receive the PAT via separate child environments; ordinary commands do not.
    """Revalidate the preparation receipt and owner token before publishing the managed branch."""
    token = os.environ.pop(PAT_ENVIRONMENT_KEY, "")
    require_pat(token)
    base, branch = hosted_context()
    digest = os.environ.get(PREPARED_DIGEST, "")
    require(re.fullmatch(r"[0-9a-f]{64}", digest), "Missing valid prepared digest")
    paths = changed_generated_files()
    require(generated_digest(base, paths) == digest, "Prepared generated content changed")
    require(publication_reason(base, paths), "No qualified prepared publication change")
    if not preflight(base):
        return
    verify_pat_owner(token)
    publish(base, paths, branch, token, digest)


if __name__ == "__main__":
    require(len(sys.argv) == 2 and sys.argv[1] in ("prepare", "publish"), "Use prepare or publish")
    (prepare if sys.argv[1] == "prepare" else publish_prepared)()
