"""First-run setup (spec §5.5)."""

from __future__ import annotations

import getpass

import httpx
import typer

from mr_agent import config, credentials
from mr_agent.gitlab.base import AuthError
from mr_agent.gitlab.rest import RestGitLab


def run(prompt=typer.prompt, secret_prompt=getpass.getpass, client_factory=RestGitLab) -> config.Config:
    url = None
    token = ""
    client = None
    while client is None:
        if url is None:
            url = prompt("GitLab base URL", default="https://gitlab.com").strip().rstrip("/")
            token = None
        if token is None:
            token = secret_prompt("GitLab Personal Access Token (hidden): ").strip()
        try:
            candidate = client_factory(url, token)
            candidate.current_user()
            client = candidate
        except AuthError:
            print("That token was rejected. Please try again.")
            token = None
        except httpx.HTTPError:
            print(f"Could not reach {url}. Please check the URL.")
            url = None

    credentials.set_token(url, token)
    raw = prompt("Extra project IDs to monitor, comma-separated (blank = none)", default="")
    ids = [int(p) for p in raw.replace(" ", "").split(",") if p]
    projects = {
        pid: config.ProjectConfig(local_path=prompt(f"Local clone path for project {pid}"))
        for pid in ids
    }
    cfg = config.Config(gitlab_url=url, projects=projects, only_own_mrs=True)
    config.save(cfg)
    return cfg
