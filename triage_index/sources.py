"""Read-only public source adapters. Network access is injected for tests."""
from datetime import datetime
import re
from .http import ApiError
from .model import Item, epoch

BUGZILLA = "https://bugs.freebsd.org/bugzilla"
DIFFERENTIAL = "https://reviews.freebsd.org"
GITHUB = "https://api.github.com"
GITHUB_REPOS = ("freebsd/freebsd-src", "freebsd/freebsd-ports", "freebsd/freebsd-doc")
BUGZILLA_FIELDS = "id,summary,status,product,component,groups,assigned_to,creation_time,last_change_time,see_also,url,dupe_of,resolution"
LOOKUP_BATCH_SIZE = 20

def github_item(data, repo):
    if ((data.get("base") or {}).get("repo") or {}).get("private") is not False:
        return None
    state = "merged" if data.get("merged_at") else data["state"]
    return Item("github", repo, str(data["number"]), data["title"], data["html_url"], state,
                repository=repo, description=data.get("body") or "",
                upstream_assignee=", ".join(a["login"] for a in data.get("assignees", []) if a.get("login")),
                created_at=data.get("created_at"), updated_at=data.get("updated_at"))

def bugzilla_item(data, description=None):
    if data.get("groups") != []:
        return None  # fail closed when visibility cannot be established
    links = list(data.get("see_also") or [])
    if data.get("url"):
        links.append(data["url"])
    number = str(data["id"])
    return Item("bugzilla", "freebsd", number, data["summary"], f"{BUGZILLA}/show_bug.cgi?id={number}", data["status"],
                repository=" / ".join(x for x in (data.get("product"), data.get("component")) if x),
                description=description, upstream_assignee=data.get("assigned_to") or "",
                created_at=data.get("creation_time"), updated_at=data.get("last_change_time"),
                upstream_links=links, declared_duplicate=str(data["dupe_of"]) if data.get("dupe_of") else None,
                upstream_resolution=data.get("resolution") or "")

def differential_item(data):
    fields = data["fields"]
    if (fields.get("policy") or {}).get("view") != "public":
        return None  # authenticated access is not permission to index non-public revisions
    number = str(data["id"])
    raw = fields["status"]
    status = raw.get("name") or raw["value"] if isinstance(raw, dict) else str(raw)
    return Item("differential", "freebsd", number, fields["title"], f"{DIFFERENTIAL}/D{number}", status,
                repository=fields.get("repositoryPHID") or "",
                description=fields.get("summary") or "",
                created_at=epoch(fields.get("dateCreated")), updated_at=epoch(fields.get("dateModified")))

def github_items(client, repo, token, limit, since):
    if repo not in GITHUB_REPOS:
        raise ApiError("Only the three configured public FreeBSD repositories are supported")
    url = f"{GITHUB}/repos/{repo}/pulls"
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    page, seen = 1, 0
    size = min(100, limit)
    while seen < limit:
        data, response_headers = client.get(url, {"state": "all", "sort": "updated", "direction": "desc",
                                                  "per_page": size, "page": page}, headers)
        if not isinstance(data, list):
            raise ApiError("GitHub: unexpected response structure")
        for record in data[:min(size, limit-seen)]:
            seen += 1
            if since and record.get("updated_at") and record["updated_at"] < since:
                return
            item = github_item(record, repo)
            if item is not None:
                yield item
        if not data or seen >= limit:
            break
        link = next((v for k, v in response_headers.items() if k.lower() == "link"), "")
        if 'rel="next"' not in link:
            break
        # The page size must remain constant for offset-based paging. When the
        # remaining budget is smaller, fetch another full page and slice it.
        page += 1

def bugzilla_items(client, token, limit, since, comments):
    headers = {"X-BUGZILLA-API-KEY": token} if token else {}
    fields = BUGZILLA_FIELDS
    seen = 0
    while seen < limit:
        size = min(100, limit - seen)
        params = {"limit": size, "offset": seen, "include_fields": fields}
        if since:
            params["last_change_time"] = since
        data, _ = client.get(f"{BUGZILLA}/rest/bug", params, headers)
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("bugs"), list):
            raise ApiError("Bugzilla: unexpected or error response")
        bugs = data["bugs"]
        for record in bugs[:size]:
            seen += 1
            if record.get("groups") != []:
                continue
            description = None
            if comments:
                description = bugzilla_description(client, str(record["id"]), headers)
            yield bugzilla_item(record, description)
        if len(bugs) < size:
            break

def differential_items(client, token, limit, since):
    if not token:
        raise ApiError("Differential requires TRIAGE_DIFFERENTIAL_TOKEN (Conduit API token)")
    after, seen, cursors = None, 0, set()
    size = min(100, limit)
    while seen < limit:
        params = {"api.token": token, "queryKey": "all", "order": "updated", "limit": size}
        if since:
            params["constraints[modifiedStart]"] = int(datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp())
        if after is not None:
            params["after"] = after
        response, _ = client.post(f"{DIFFERENTIAL}/api/differential.revision.search",
                                  params)
        if not isinstance(response, dict) or response.get("error_code") or not isinstance(response.get("result"), dict):
            raise ApiError("Differential: Conduit request failed; check token and endpoint")
        result = response["result"]
        data = result.get("data")
        if not isinstance(data, list) or not isinstance(result.get("cursor"), dict):
            raise ApiError("Differential: unexpected result structure")
        for record in data[:limit-seen]:
            seen += 1
            item = differential_item(record)
            if item is not None:
                yield item
        after = result["cursor"].get("after")
        if not data or after is None:
            break
        if after in cursors:
            raise ApiError("Differential: repeated pagination cursor")
        cursors.add(after)


def bugzilla_description(client, number, headers):
    result, _ = client.get(f"{BUGZILLA}/rest/bug/{number}/comment",
                           {"include_fields": "count,text,is_private"}, headers)
    if not isinstance(result, dict) or result.get("error"):
        raise ApiError("Bugzilla: comment request failed")
    try:
        entries = result["bugs"][number]["comments"]
    except (KeyError, TypeError):
        raise ApiError("Bugzilla: unexpected comment response") from None
    # Public comments only, even when the API key can view private comments.
    return "\n\n".join(c.get("text", "") for c in entries if c.get("is_private") is False)


def supported_target(platform, scope, number):
    """Only configured public source scopes and positive canonical numeric IDs."""
    return isinstance(number, str) and re.fullmatch(r"[1-9][0-9]{0,17}", number) is not None and (
        (platform == "github" and scope in GITHUB_REPOS) or
        (platform in ("bugzilla", "differential") and scope == "freebsd")
    )


def lookup_items(client, platform, scope, numbers, token, comments=False):
    """Fetch exact IDs (no date window), returning only matching public Items.

    Bugzilla and Differential support batches; GitHub supports one PR per GET.
    Empty/missing/private results mean unavailable, never closed or deleted.
    """
    if not numbers or len(numbers) > LOOKUP_BATCH_SIZE or len(set(numbers)) != len(numbers):
        raise ValueError("Invalid exact lookup batch")
    if not all(supported_target(platform, scope, number) for number in numbers):
        raise ValueError("Unsupported reference scope or malformed upstream ID")
    requested = set(numbers)
    records = []
    headers = {}
    if platform == "bugzilla":
        headers = {"X-BUGZILLA-API-KEY": token} if token else {}
        data, _ = client.get(f"{BUGZILLA}/rest/bug",
                             {"id": ",".join(numbers), "include_fields": BUGZILLA_FIELDS,
                              "limit": len(numbers)}, headers)
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("bugs"), list):
            raise ApiError("Bugzilla: exact-ID request failed or unexpected response")
        records = data["bugs"]
        id_field = "id"
    elif platform == "differential":
        if not token:
            raise ApiError("Differential requires TRIAGE_DIFFERENTIAL_TOKEN (Conduit API token)")
        params = {"api.token": token, "queryKey": "all", "limit": len(numbers)}
        for index, number in enumerate(numbers):
            params[f"constraints[ids][{index}]"] = number
        data, _ = client.post(f"{DIFFERENTIAL}/api/differential.revision.search", params)
        if not isinstance(data, dict) or data.get("error_code") or not isinstance(data.get("result"), dict):
            raise ApiError("Differential: exact-ID request failed; check token and endpoint")
        result = data["result"]
        if not isinstance(result.get("data"), list) or not isinstance(result.get("cursor"), dict):
            raise ApiError("Differential: unexpected exact-ID result structure")
        if result["cursor"].get("after") is not None:
            raise ApiError("Differential: unexpected pagination in exact-ID query")
        records = result["data"]
        id_field = "id"
    else:
        if len(numbers) != 1:
            raise ValueError("GitHub direct lookup accepts one PR number")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            data, _ = client.get(f"{GITHUB}/repos/{scope}/pulls/{numbers[0]}", headers=headers)
        except ApiError as exc:
            if exc.status == 404:
                return {}  # not found or inaccessible, not proof of deletion
            raise
        if not isinstance(data, dict):
            raise ApiError("GitHub: unexpected exact-PR response")
        records = [data]
        id_field = "number"

    # Validate the entire response before using any payload or requesting
    # comments: a server ignoring the constraint must not broaden our scope.
    returned = set()
    for record in records:
        if not isinstance(record, dict):
            raise ApiError("Exact lookup: malformed record")
        number = str(record.get(id_field))
        if number not in requested or number in returned:
            raise ApiError("Exact lookup returned an unexpected or repeated upstream ID")
        returned.add(number)

    found = {}
    for record in records:
        number = str(record[id_field])
        if platform == "bugzilla":
            value = bugzilla_item(record)
            if value is not None and comments:
                value.description = bugzilla_description(client, number, headers)
        elif platform == "differential":
            value = differential_item(record)
        else:
            base_repo = (record.get("base") or {}).get("repo") or {}
            if base_repo.get("full_name") and base_repo["full_name"].lower() != scope:
                raise ApiError("GitHub: exact lookup returned an unexpected repository")
            value = github_item(record, scope)
        if value is not None:
            found[number] = value
    return found
