import re
from typing import TypedDict

import requests
from django.conf import settings
from gql import Client, gql
from gql.transport.exceptions import TransportQueryError
from gql.transport.requests import RequestsHTTPTransport

GITHUB_AUTH_URL = (
    "https://github.com/login/oauth/authorize"
    f"?client_id={settings.GITHUB_OAUTH_APP_CLIENT_ID}&redirect_uri={settings.GITHUB_OAUTH_APP_REDIRECT_URL}"
)

GITHUB_REPO_URL_REGEX = re.compile(
    r"^https?://(?:www\.)?github\.com/(?P<owner>[a-z0-9-]+)/(?P<name>[a-z0-9._-]+?)(?:\.git)?/?(?:[/?#].*)?$",
    re.IGNORECASE,
)

REQUEST_TIMEOUT_SECONDS = 5


class GitHubTokens(TypedDict):
    """https://docs.github.com/en/developers/apps/building-oauth-apps/authorizing-oauth-apps#response."""

    access_token: str
    scope: str
    token_type: int


def get_tokens(code: str) -> GitHubTokens:
    """Given an authorization code, request an access token for a GitHub user.

    Returns
    -------
        GitHubTokens
    Raises:
        HTTPError on failed request
    See https://docs.github.com/en/developers/apps/building-oauth-apps/authorizing-oauth-apps.
    """
    response = requests.post(
        "https://github.com/login/oauth/access_token",
        data={
            "client_id": settings.GITHUB_OAUTH_APP_CLIENT_ID,
            "client_secret": settings.GITHUB_OAUTH_APP_CLIENT_SECRET,
            "code": code,
            "redirect_uri": settings.GITHUB_OAUTH_APP_REDIRECT_URL,
        },
        headers={"Accept": "application/json"},
        timeout=3,
    )
    response.raise_for_status()
    # https://requests.readthedocs.io/en/latest/user/quickstart/#response-status-codes
    # throws HTTPError for 4XX or 5XX
    tokens = response.json()
    return tokens


def get_user_username(client: Client) -> str:
    query = gql(
        """
        {
            viewer {
                login
            }
        }
        """
    )

    result = client.execute(query)
    return result["viewer"]["login"]


def client_factory(token: str = settings.GITHUB_API_TOKEN):
    """Creates a new GQL client pointing to the GitHub GraphQL API.
    Instead of using one client across the app, one client should be made per request
    to avoid threading errors.

    Returns
    -------
        new GQL client.
    """
    transport = RequestsHTTPTransport(
        url="https://api.github.com/graphql",
        verify=True,
        timeout=REQUEST_TIMEOUT_SECONDS,
        retries=1,
        headers={"Authorization": f"bearer {token}"},
    )
    return Client(transport=transport)


def parse_repo_url(url: str) -> tuple[str, str] | None:
    """Extracts (owner, name) from a GitHub repository URL, or None if it isn't one.

    Tolerates trailing slashes, a `.git` suffix and deeper paths like `/tree/main`.
    """
    match = GITHUB_REPO_URL_REGEX.match(url.strip())
    if not match:
        return None
    return match.group("owner"), match.group("name")


def canonical_repo_url(owner: str, name: str) -> str:
    return f"https://github.com/{owner}/{name}".lower()


REPOSITORY_FIELDS = """
    owner {
        login
    }
    name
    url
    description
    forkCount
    stargazerCount
    primaryLanguage {
        name
        color
    }
    defaultBranchRef {
        target {
            ... on Commit {
                history(first: 5) {
                    nodes {
                        url
                        author {
                            name
                            user {
                                login
                            }
                            avatarUrl
                        }
                        authoredDate
                        additions
                        deletions
                        messageHeadline
                        messageBody
                    }
                }
            }
        }
    }
"""


def get_repositories_details(
    client: Client, repos: list[tuple[str, str]]
) -> list[dict | None]:
    """Fetches details and recent commits for several repositories in one request.

    Returns one entry per input repo, in order: the repository data, or None if
    GitHub couldn't resolve it (renamed, private, deleted).
    Raises gql/requests exceptions if the request as a whole fails.
    """
    if not repos:
        return []

    variable_defs = []
    selections = []
    variables = {}
    for i, (owner, name) in enumerate(repos):
        variable_defs.append(f"$owner{i}: String!, $name{i}: String!")
        selections.append(
            f"r{i}: repository(owner: $owner{i}, name: $name{i}) {{ {REPOSITORY_FIELDS} }}"
        )
        variables[f"owner{i}"] = owner
        variables[f"name{i}"] = name

    query = gql(
        f"query RepoDetails({', '.join(variable_defs)}) {{ {' '.join(selections)} }}"
    )
    query.variable_values = variables

    try:
        data = client.execute(query)
    except TransportQueryError as e:
        # GitHub returns partial data with errors for repos it can't resolve.
        if e.data is None:
            raise
        data = e.data

    return [data.get(f"r{i}") for i in range(len(repos))]
