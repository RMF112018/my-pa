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
# WP-PDI-25: the `.mpp` reader runs MPXJ (LGPL-2.1-or-later) on a pinned headless
# Temurin JRE (GPL-2.0 with Classpath Exception), both admitted only by SHA-256
# (`sha256sum --check --strict`), as rmapi is. The JRE tarball is unpacked whole
# to /opt/my-pa/tools/jre; of the MPXJ wheel only its runtime jars and licence
# texts are kept (no test, GUI or native SQLite jars), in /opt/my-pa/tools/mpxj.
# The extraction child runs `java` with a capped heap (`mpp.JVM_OPTIONS`).
ARG TEMURIN_JRE_URL=https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz
ARG TEMURIN_JRE_SHA256=18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0
ARG MPXJ_VERSION=16.12.2
ARG MPXJ_URL=https://files.pythonhosted.org/packages/py3/m/mpxj/mpxj-16.12.2-py3-none-any.whl
ARG MPXJ_SHA256=f413e697c8c14a9ee4f568f6922acbb9fb70863e1570ee40067dc6b0f689fe2a
# The two downloads resume (HTTP Range) after a dropped connection, up to eight
# attempts; only the SHA-256 check admits what they fetched.
RUN set -eu; work="$(mktemp -d)"; cd "$work"; \
    printf '%s\n' \
      'import shutil, sys, urllib.request' \
      'url, target = sys.argv[1], sys.argv[2]' \
      'open(target, "wb").close()' \
      'for attempt in range(8):' \
      '    have = len(open(target, "rb").read())' \
      '    headers = {"Range": f"bytes={have}-"} if have else {}' \
      '    try:' \
      '        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:' \
      '            mode = "ab" if have and response.status == 206 else "wb"' \
      '            with open(target, mode) as handle:' \
      '                shutil.copyfileobj(response, handle)' \
      '        break' \
      '    except Exception as error:' \
      '        print(f"retrying after {type(error).__name__}", file=sys.stderr)' \
      > fetch.py; \
    python fetch.py "${TEMURIN_JRE_URL}" jre.tar.gz; \
    printf '%s  %s\n' "${TEMURIN_JRE_SHA256}" jre.tar.gz | sha256sum --check --strict -; \
    python fetch.py "${MPXJ_URL}" mpxj.whl; \
    printf '%s  %s\n' "${MPXJ_SHA256}" mpxj.whl | sha256sum --check --strict -; \
    MPXJ_VERSION="${MPXJ_VERSION}" python - <<'PY' && cd / && rm -rf "$work"
import os
import tarfile
import zipfile
from pathlib import Path

tools = Path("/opt/my-pa/tools")
jre = tools / "jre"
jre.mkdir(parents=True)
with tarfile.open("jre.tar.gz") as archive:
    members = archive.getmembers()
    for member in members:
        name = member.name.split("/", 1)[1] if "/" in member.name else ""
        if not name:
            continue
        member.name = name
        archive.extract(member, jre, filter="data")
lib = tools / "mpxj" / "lib"
legal = tools / "mpxj" / "legal"
lib.mkdir(parents=True)
legal.mkdir(parents=True)
skipped = ("junit-", "opentest4j-", "apiguardian-", "jgoodies-", "sqlite-jdbc-")
with zipfile.ZipFile("mpxj.whl") as wheel:
    for name in wheel.namelist():
        base = name.rsplit("/", 1)[-1]
        if name.startswith("mpxj/lib/") and base.endswith(".jar") and not base.startswith(skipped):
            (lib / base).write_bytes(wheel.read(name))
        elif name.startswith("legal/") and base:
            (legal / base).write_bytes(wheel.read(name))
(tools / "mpxj" / "lib" / "VERSION").write_text(os.environ["MPXJ_VERSION"] + "\n")
PY
RUN /opt/my-pa/tools/jre/bin/java -Xmx512m -XX:+UseSerialGC -version \
 && test -f /opt/my-pa/tools/mpxj/lib/mpxj.jar \
 && test -f /opt/my-pa/tools/mpxj/lib/poi-5.5.1.jar
# WP-PDI-25 part B: legacy binary Office (.doc/.xls/.ppt) is converted to OOXML by
# headless LibreOffice (MPL-2.0): the Writer, Calc and Impress cores without a
# GUI, pinned to the Debian bookworm versions; no recommends, so no Java and no
# desktop integration. The version is recorded for `engine_version`.
# Debian drops a version from its mirrors once a newer one replaces it, so the
# packages come from a dated snapshot.debian.org archive (signed by the same
# Debian keys apt already trusts; a snapshot's Valid-Until has passed by design).
# A security update of LibreOffice means moving both arguments together.
ARG LIBREOFFICE_VERSION=4:7.4.7-1+deb12u14
# WP-NIX-6: libheif's `heif-convert` (LGPL-3.0; HEVC by libde265, LGPL-3.0) for the
# converter's `heif-png` operation (iPhone HEIC photos), from the same snapshot.
ARG LIBHEIF_VERSION=1.15.1-1+deb12u1
ARG LIBDE265_VERSION=1.0.11-1+deb12u2
ARG DEBIAN_SNAPSHOT=20261220T000000Z
RUN set -eu; \
    signed='check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg'; \
    archive='http://snapshot.debian.org/archive'; \
    printf '%s\n' \
      "deb [${signed}] ${archive}/debian/${DEBIAN_SNAPSHOT} bookworm main" \
      "deb [${signed}] ${archive}/debian-security/${DEBIAN_SNAPSHOT} bookworm-security main" \
      > /tmp/snapshot.list; \
    printf '%s\n' 'Dir::Etc::SourceList "/tmp/snapshot.list";' 'Dir::Etc::SourceParts "/dev/null";' \
      'Acquire::Retries "8";' > /tmp/snapshot.conf; \
    export APT_CONFIG=/tmp/snapshot.conf; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      "libreoffice-writer-nogui=${LIBREOFFICE_VERSION}" \
      "libreoffice-calc-nogui=${LIBREOFFICE_VERSION}" \
      "libreoffice-impress-nogui=${LIBREOFFICE_VERSION}" \
      "libreoffice-core-nogui=${LIBREOFFICE_VERSION}" \
      "libheif-examples=${LIBHEIF_VERSION}" "libheif1=${LIBHEIF_VERSION}" \
      "libde265-0=${LIBDE265_VERSION}"; \
    apt-get clean; rm -rf /var/lib/apt/lists/* /tmp/snapshot.list /tmp/snapshot.conf; \
    if dpkg -l | grep -qE '^ii +(default-jre|openjdk-|libreoffice-java|libreoffice-gnome|libreoffice-gtk)'; then \
      echo 'libreoffice pulled in java or a desktop' >&2; exit 1; fi; \
    printf '%s\n' "${LIBREOFFICE_VERSION}" > /opt/my-pa/tools/libreoffice.version; \
    printf '%s\n' "${LIBHEIF_VERSION}" > /opt/my-pa/tools/libheif.version; \
    command -v heif-convert; \
    soffice --headless --version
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
