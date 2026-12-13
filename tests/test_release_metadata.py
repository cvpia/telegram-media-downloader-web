from __future__ import annotations

from pathlib import Path

from app.version import APP_VERSION


PROJECT_ROOT = Path(__file__).resolve().parents[1]
IMAGE_NAME = "xxoo520zls/telegram-media-downloader-web"


def test_docker_build_uses_domestic_mirrors() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")

    assert "ARG PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim" in dockerfile
    assert "ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/" in dockerfile
    assert "PIP_TRUSTED_HOST=mirrors.aliyun.com" in dockerfile
    assert "apt-get" not in dockerfile
    assert "build-essential" not in dockerfile
    assert ".run" in dockerignore.splitlines()


def test_docker_test_stage_includes_release_fixtures() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    test_stage = dockerfile.split("FROM base AS test", 1)[1].split(
        "FROM base AS runtime", 1
    )[0]

    assert "COPY scripts ./scripts" in test_stage
    assert "COPY docs ./docs" in test_stage
    assert (
        "COPY README.md CHANGELOG.md docker-compose.yml Dockerfile .dockerignore ./"
        in test_stage
    )


def test_runtime_bundles_ffmpeg_for_local_thumbnails() -> None:
    requirements = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")

    assert "imageio-ffmpeg==0.6.0" in requirements


def test_release_version_is_consistent_across_distribution_metadata() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert f"当前版本：**{APP_VERSION}**" in readme
    assert f"{IMAGE_NAME}:{APP_VERSION}" in readme
    assert f"image: {IMAGE_NAME}:{APP_VERSION}" in compose
    assert "subnet: 10.254.250.0/24" in compose
    assert f"## {APP_VERSION}" in changelog


def test_web_release_assets_use_current_version() -> None:
    landing_js = (PROJECT_ROOT / "app" / "static" / "landing.js").read_text(
        encoding="utf-8"
    )
    wiki_template = (PROJECT_ROOT / "app" / "templates" / "wiki.html").read_text(
        encoding="utf-8"
    )
    wiki_home = (PROJECT_ROOT / "docs" / "wiki" / "Home.md").read_text(
        encoding="utf-8"
    )
    wiki_deployment = (PROJECT_ROOT / "docs" / "wiki" / "Deployment.md").read_text(
        encoding="utf-8"
    )

    image_reference = f"{IMAGE_NAME}:{APP_VERSION}"
    accelerated_reference = f"docker.1ms.run/{IMAGE_NAME}:latest"
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert f'|| "{APP_VERSION}"' in landing_js
    assert image_reference in landing_js
    assert accelerated_reference in landing_js
    assert image_reference in wiki_template
    assert accelerated_reference in wiki_template
    assert f"当前版本：{APP_VERSION}" in wiki_home
    assert image_reference in wiki_deployment
    assert accelerated_reference in wiki_deployment
    assert accelerated_reference in readme
