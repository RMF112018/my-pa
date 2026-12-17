# syntax=docker/dockerfile:1.7
ARG PYTHON_IMAGE=python@sha256:c00fc7b44d844b6da22861ec24af43968a5200eac4ec607b4725d585165d6b49
FROM ${PYTHON_IMAGE} AS runtime
ARG TARGETPLATFORM
ARG SOURCE_COMMIT
ARG SOURCE_TREE
ARG BUILD_TIMESTAMP
ARG PYTHON_RUNTIME_LOCK_SHA256

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/my-pa/venv/bin:$PATH
WORKDIR /opt/my-pa

RUN test "${TARGETPLATFORM}" = "linux/amd64" \
 && test -n "${SOURCE_COMMIT}" \
 && test -n "${SOURCE_TREE}" \
 && test -n "${BUILD_TIMESTAMP}" \
 && test -n "${PYTHON_RUNTIME_LOCK_SHA256}"
RUN python -m venv /opt/my-pa/venv
# WP-PDI-10: the OCR engine the project-document extractor calls as a
# subprocess (no shell, a timeout, English only). Pinned to the Debian bookworm
# versions this base image resolves; the package lists are removed afterwards.
ARG TESSERACT_VERSION=5.3.0-2
ARG TESSERACT_ENG_VERSION=1:4.1.0-2
# The engine's own libraries, pinned too (resolved from the same base image).
ARG LIBTESSERACT_VERSION=5.3.0-2
ARG LIBLEPT_VERSION=1.82.0-3+b3
RUN set -eu; apt-get update; \
    apt-get install -y --no-install-recommends \
      "tesseract-ocr=${TESSERACT_VERSION}" "tesseract-ocr-eng=${TESSERACT_ENG_VERSION}" \
      "libtesseract5=${LIBTESSERACT_VERSION}" "liblept5=${LIBLEPT_VERSION}"; \
    apt-get clean; rm -rf /var/lib/apt/lists/*; \
    tesseract --list-langs | grep -qx eng
# WP-RMNB: the pinned rmapi binary and the DejaVu fonts the meeting notebooks
# render with. Both are fetched by URL and admitted only by their SHA-256
# (`sha256sum --check --strict`); nothing else from either archive is kept.
ARG RMAPI_URL=https://github.com/ddvk/rmapi/releases/download/v0.0.35/rmapi-linux-amd64.tar.gz
ARG RMAPI_SHA256=117616151d11937446ead6972b0934f97155443087f8406141db38fd1ac8fb25
ARG DEJAVU_URL=https://github.com/dejavu-fonts/dejavu-fonts/releases/download/version_2_37/dejavu-fonts-ttf-2.37.tar.bz2
ARG DEJAVU_SHA256=fa9ca4d13871dd122f61258a80d01751d603b4d3ee14095d65453b4e846e17d7
RUN set -eu; work="$(mktemp -d)"; cd "$work"; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
      "${RMAPI_URL}" rmapi.tar.gz; \
    printf '%s  %s\n' "${RMAPI_SHA256}" rmapi.tar.gz | sha256sum --check --strict -; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
      "${DEJAVU_URL}" dejavu.tar.bz2; \
    printf '%s  %s\n' "${DEJAVU_SHA256}" dejavu.tar.bz2 | sha256sum --check --strict -; \
    python - <<'PY' && cd / && rm -rf "$work"
import tarfile
from pathlib import Path

with tarfile.open("rmapi.tar.gz") as archive:
    member = archive.getmember("rmapi")
    Path("/usr/local/bin/rmapi").write_bytes(archive.extractfile(member).read())
fonts = Path("/usr/share/fonts/truetype/dejavu")
fonts.mkdir(parents=True, exist_ok=True)
with tarfile.open("dejavu.tar.bz2") as archive:
    for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
        member = archive.getmember(f"dejavu-fonts-ttf-2.37/ttf/{name}")
        (fonts / name).write_bytes(archive.extractfile(member).read())
PY
RUN chmod 0755 /usr/local/bin/rmapi \
 && chmod 0644 /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf \
      /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf
COPY pyproject.toml README.md ./
COPY ops/docker/python-runtime.lock ./ops/docker/python-runtime.lock
RUN printf '%s  %s\n' "${PYTHON_RUNTIME_LOCK_SHA256}" ops/docker/python-runtime.lock \
 | sha256sum --check --strict -
COPY src ./src
COPY apps ./apps
COPY migrations ./migrations
COPY alembic.ini ./
RUN pip install --no-cache-dir --disable-pip-version-check \
      --constraint ops/docker/python-runtime.lock . \
 && pip check
# WP-PDI-20d: the extraction child reads with libtesseract through ctypes and
# falls back to the CLI only when the library does not load; the image must
# never ship that fallback silently.
# `smoke` also initialises an engine for English (TessBaseAPIInit3) and ends and
# deletes it, so the build proves the language data opens, not only the load.
RUN python -c "import sys; from my_pa.infrastructure.document_extraction.libtesseract import smoke; sys.exit(smoke())"

RUN addgroup --system --gid 10001 my-pa \
 && adduser --system --uid 10001 --ingroup my-pa --home /nonexistent --no-create-home my-pa
# BuildKit COPY inherits the builder umask. Force world-read/traverse so the
# uid-10001 database operator can read pyproject.toml, alembic.ini, and revisions.
RUN chmod -R a+rX /opt/my-pa
LABEL org.opencontainers.image.revision="${SOURCE_COMMIT}" \
      io.my-pa.repository-tree="${SOURCE_TREE}" \
      org.opencontainers.image.created="${BUILD_TIMESTAMP}" \
      io.my-pa.target-platform="linux/amd64" \
      io.my-pa.python-runtime-lock-sha256="${PYTHON_RUNTIME_LOCK_SHA256}"
USER 10001:10001
CMD ["python", "apps/gateway.py", "--help"]
