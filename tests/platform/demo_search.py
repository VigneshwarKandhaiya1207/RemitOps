"""The README's demo (S2-15b): one question, asked by two demo users, on the running stack.

Signs in through the real login flow (the edge, the API, Keycloak), as the platform tests do, and
asks the search route the same question as a viewer, who may read runbooks, and as the admin,
who may not (an administrator never operates). It prints what each got back: the viewer's top
runbooks and the evidence gate's verdict, the admin's refusal. Nothing is written but the
sessions, which expire on their own, and the refusal's audit entry.

    REMITOPS_APP_URL=https://remitops.localhost \\
    REMITOPS_TLS_CA="$(git rev-parse --show-toplevel)/infra/tls/export/remitops-local-ca.crt" \\
    REMITOPS_KEYCLOAK_DEMO_PASSWORD=... uv run python -m tests.platform.demo_search ["question"]
"""

import os
import sys
from datetime import UTC, datetime

from tests.platform._browser import Browser

NEEDED = ("REMITOPS_APP_URL", "REMITOPS_TLS_CA", "REMITOPS_KEYCLOAK_DEMO_PASSWORD")
QUESTION = "A pod keeps restarting every few minutes. What should I check?"
# A viewer may read runbooks; the admin may not.
USERS = (("vera.viewer", "viewer, team payments"), ("adam.admin", "admin"))
SHOWN = 3


def signed_in(app_url: str, username: str) -> Browser:
    browser = Browser()
    login = browser.get(f"{app_url}/auth/login")
    if login.status_code != 303:
        raise SystemExit(f"the login route answered {login.status_code}")
    callback = browser.sign_in(login.headers["location"], username)
    browser.get(callback)
    return browser


def ask(app_url: str, username: str, question: str) -> list[str]:
    browser = signed_in(app_url, username)
    token = browser.get(f"{app_url}/api/v1/me").json()["csrf_token"]
    response = browser.post_json(
        f"{app_url}/api/v1/runbooks/search", {"question": question}, x_csrf_token=token
    )
    if response.status_code != 200:
        return [f"{response.status_code}: refused, nothing searched"]
    answer = response.json()
    verdict = "passed" if answer["evidence"]["passed"] else "refused"
    lines = [f"200: {len(answer['hits'])} hits, evidence gate {verdict}"]
    for place, hit in enumerate(answer["hits"][:SHOWN], start=1):
        section = " > ".join(hit["heading_path"])
        similarity = hit["similarity"]
        found = f"similarity {similarity:.2f}" if similarity is not None else "found by text"
        lines.append(f"  {place}. {hit['path']} ({section}), {found}")
    return lines


def main() -> None:
    missing = [name for name in NEEDED if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"set {', '.join(missing)}")
    app_url = os.environ["REMITOPS_APP_URL"].rstrip("/")
    question = sys.argv[1] if len(sys.argv) > 1 else QUESTION
    out = [f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC", f'Question: "{question}"', ""]
    for username, who in USERS:
        out.append(f"{username} ({who})")
        out.extend(f"  {line}" for line in ask(app_url, username, question))
        out.append("")
    sys.stdout.write("\n".join(out))


if __name__ == "__main__":
    main()
