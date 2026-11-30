"""One version per release: the project's, the image the Compose file pulls, and the tag the
install guides check out. The release workflow refuses a tag whose version the Compose file
does not pull, and a checkout at the tag pulls the image built from it."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import shijhon
from shijhon.config import load_settings

REPO = Path(__file__).resolve().parents[2]
VERSION = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]


def test_the_package_has_the_projects_version() -> None:
    assert shijhon.__version__ == VERSION


def test_the_compose_file_pulls_this_releases_image() -> None:
    compose = (REPO / "packaging" / "compose.yaml").read_text()
    images = re.findall(r"^\s*image:.*?(ghcr\.io/\S+)\s*$", compose, flags=re.M)
    assert images == [f"ghcr.io/jasshl/shijhon:{VERSION}"]
    # The usage export runs the same image, by the anchor.
    assert "image: *shijhon-image" in compose


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("README.md", r"git clone --branch v(\S+) https://github\.com/Jasshl/shijhon"),
        ("docs/quick-start.md", r"git clone --branch v(\S+) https://github\.com/Jasshl/shijhon"),
        ("docs/nixos.md", r"github:Jasshl/shijhon/v([^\"\s]+)"),
        ("docs/reference/nixos.md", r"github:Jasshl/shijhon/v([^\"\s]+)"),
    ],
)
def test_the_guides_check_out_this_release(path: str, pattern: str) -> None:
    found = re.findall(pattern, (REPO / path).read_text())
    assert found and set(found) == {VERSION}, (path, found)


def test_the_build_file_builds_the_image_every_service_of_it_runs() -> None:
    build = (REPO / "packaging" / "compose.build.yaml").read_text()
    # (shijhon builds it; usage-export and the backup job run it)
    assert build.count("image: ${COMPOSE_PROJECT_NAME:-shijhon}:local") == 3
    assert "context: .." in build and "ADAPTERS: ${SHIJHON_ADAPTERS:-}" in build


def test_the_demo_compose_file_runs_this_release_with_the_demo_add_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compose = (REPO / "packaging" / "compose.demo.yaml").read_text()
    images = re.findall(r"^\s*image:.*?(ghcr\.io/[^\s}]+)", compose, flags=re.M)
    assert images == [f"ghcr.io/jasshl/shijhon:{VERSION}"]
    # No password of its own: whoever starts it chooses one, and it listens on this machine.
    assert (
        compose.count("${DEMO_PASSWORD:?") == 2 and "127.0.0.1:${DEMO_PORT:-4534}:8765" in compose
    )
    set_here = [line for line in compose.splitlines() if re.match(r"\s+\w*PASSWORD:", line)]
    assert len(set_here) == 2 and all("${DEMO_PASSWORD:?" in line for line in set_here)
    # It is its own Compose project, whatever project name the machine's installation
    # set: the documented commands name it, and its services share no name with
    # compose.yaml's.
    services = re.findall(
        r"^  ([a-z][a-z-]*):$",
        compose.split("\nservices:\n")[1].split("\nvolumes:\n")[0],
        flags=re.M,
    )
    assert [name for name in services if name.startswith("demo-")] == [
        "demo-owner",
        "demo-navidrome",
        "demo-shijhon",
        "demo-addon",
    ]
    # The demo add-on is built from its own checkout (nothing is pulled for it).
    assert "context: ${DEMO_ADDON_CONTEXT:-../../shijhon-addon-demo}" in compose
    main = (REPO / "packaging" / "compose.yaml").read_text().split("\nservices:\n")[1]
    main = main.split("\nnetworks:\n")[0]
    assert not set(services) & set(re.findall(r"^  ([a-z][a-z-]*):$", main, flags=re.M)) - {
        "default"
    }
    start = "docker compose -p shijhon-demo -f packaging/compose.demo.yaml up -d --build"
    stop = "docker compose -p shijhon-demo down --volumes"
    guide = (REPO / "docs" / "quick-start.md").read_text()
    for text in (compose, guide):
        assert start in text and stop in text
        assert "docker compose -f packaging/compose.demo.yaml" not in text
    # Its configuration loads, lists the demo add-on's service and chooses its catalog.
    monkeypatch.setenv("SHIJHON_NAVIDROME__PASSWORD", "chosen-by-whoever-starts-it")
    settings = load_settings(REPO / "packaging" / "demo" / "shijhon.toml")
    assert settings.addons is not None
    name = "Demo: free music (Internet Archive)"
    assert [(a.name, a.base_url.get_secret_value(), str(a.reach)) for a in settings.addons] == [
        (name, "http://demo-addon:8080", "private")
    ]
    assert (settings.catalog.kind, getattr(settings.catalog, "addon", "")) == ("addon", name)
    assert settings.navidrome.user == "admin"
