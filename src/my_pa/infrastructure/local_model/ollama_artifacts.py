"""Verify the named artifact subset supported by the controlled Ollama provider."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

_TAG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}:[a-z0-9][a-z0-9_.-]{0,63}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_PROVENANCE_SEGMENT = re.compile(r"[A-Za-z0-9._~-]{1,255}")
_DESCRIPTOR_KEYS = {"mediaType", "digest", "size"}
_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
_CONFIG = "application/vnd.docker.container.image.v1+json"
_MODEL = "application/vnd.ollama.image.model"
_LAYER_TYPES = {
    _MODEL,
    "application/vnd.ollama.image.adapter",
    "application/vnd.ollama.image.projector",
    "application/vnd.ollama.image.template",
    "application/vnd.ollama.image.system",
    "application/vnd.ollama.image.params",
    "application/vnd.ollama.image.messages",
    "application/vnd.ollama.image.license",
}
_JSON_LIMIT = 256 * 1024
_LAYER_LIMIT = 64
_DIRECTORY_ENTRY_LIMIT = 4096
_ARTIFACT_LIMIT = 128 * 1024**3
_CHUNK_SIZE = 1024**2


class OllamaControlError(Exception):
    """A bounded control, artifact or transport requirement failed."""


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise OllamaControlError("ollama_json_duplicate_key")
        result[name] = value
    return result


def _nonfinite(_: str) -> object:
    raise OllamaControlError("ollama_json_nonfinite")


def _finite_float(value: str) -> float:
    result = float(value)
    if result in (float("inf"), -float("inf")):
        raise OllamaControlError("ollama_json_nonfinite")
    return result


def json_object(raw: bytes) -> dict[str, object]:
    try:
        result = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_nonfinite,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        raise OllamaControlError("ollama_json_invalid") from None
    if not isinstance(result, dict):
        raise OllamaControlError("ollama_json_not_object")
    return result


def remaining(deadline: float) -> float:
    delay = deadline - time.monotonic()
    if not 0 < delay < float("inf"):
        raise OllamaControlError("ollama_deadline")
    return delay


def valid_model(tag: str, digest: str) -> bool:
    return bool(_TAG.fullmatch(tag) and _DIGEST.fullmatch(digest))


def _read_only(fd: int) -> None:
    if not os.fstatvfs(fd).f_flag & os.ST_RDONLY:
        raise OllamaControlError("ollama_artifact_writable")


@contextmanager
def _directory(parent: int, name: str) -> Iterator[int]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        _read_only(fd)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _model_directory(parent: int, name: str, deadline: float) -> Iterator[int]:
    _canonical_model_entry(parent, name, deadline)
    with _directory(parent, name) as fd:
        yield fd


def _canonical_model_entry(parent: int, name: str, deadline: float) -> None:
    # Ollama's v0.24.0 resolver canonicalizes each name component by case.
    # Conflicting siblings could resolve a different manifest than the one hashed.
    present = False
    with os.scandir(parent) as entries:
        for count, entry in enumerate(entries, 1):
            remaining(deadline)
            if count > _DIRECTORY_ENTRY_LIMIT:
                raise OllamaControlError("ollama_artifact_directory_limit")
            if entry.name.casefold() == name:
                if entry.name != name:
                    raise OllamaControlError("ollama_artifact_name_ambiguous")
                present = True
    if not present:
        raise OllamaControlError("ollama_artifact_name_missing")


@contextmanager
def _root(root: Path) -> Iterator[int]:
    if not root.is_absolute() or root.anchor != "/" or ".." in root.parts or not root.name:
        raise OllamaControlError("ollama_artifact_root_invalid")
    fd = os.open("/", os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        for segment in root.parts[1:]:
            new_fd = os.open(segment, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        _read_only(fd)
        yield fd
    finally:
        os.close(fd)


def _consume(
    parent: int,
    name: str,
    *,
    size: int | None,
    cap: int,
    digest: str,
    return_bytes: bool,
    deadline: float,
) -> bytes:
    remaining(deadline)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= cap
            or (size is not None and size != before.st_size)
        ):
            raise OllamaControlError("ollama_artifact_size_or_type")
        _read_only(fd)
        content = bytearray()
        calculated = hashlib.sha256()
        count = 0
        while count < before.st_size:
            remaining(deadline)
            chunk = os.read(fd, min(_CHUNK_SIZE, before.st_size - count))
            if not chunk:
                raise OllamaControlError("ollama_artifact_incomplete")
            count += len(chunk)
            calculated.update(chunk)
            if return_bytes:
                content.extend(chunk)
        remaining(deadline)
        after = os.fstat(fd)
        _read_only(fd)
        if (
            os.read(fd, 1)
            or _metadata(before) != _metadata(after)
            or calculated.hexdigest() != digest
        ):
            raise OllamaControlError("ollama_artifact_hash_or_change")
        return bytes(content)
    finally:
        with suppress(OSError):
            os.close(fd)


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _model_provenance(value: object, digest: str) -> bool:
    # From is vendor provenance text only. All reads still use the declared
    # digest within the independently verified local blobs directory.
    if type(value) is not str or len(value) > 4095 or not value.startswith("/"):
        return False
    segments = value[1:].split("/")
    return segments[-1] == "sha256-" + digest and all(
        segment not in (".", "..") and _PROVENANCE_SEGMENT.fullmatch(segment)
        for segment in segments
    )


def _descriptor(value: object, allowed: set[str]) -> tuple[str, str, int]:
    if not isinstance(value, dict):
        raise OllamaControlError("ollama_descriptor_invalid")
    media, digest, size = value.get("mediaType"), value.get("digest"), value.get("size")
    if (
        not isinstance(media, str)
        or media not in allowed
        or not isinstance(digest, str)
        or not digest.startswith("sha256:")
        or not _DIGEST.fullmatch(digest[7:])
        or type(size) is not int
        or not 0 < size <= _ARTIFACT_LIMIT
    ):
        raise OllamaControlError("ollama_descriptor_invalid")
    if value.keys() != _DESCRIPTOR_KEYS and (
        media != _MODEL
        or value.keys() != _DESCRIPTOR_KEYS | {"from"}
        or not _model_provenance(value["from"], digest[7:])
    ):
        raise OllamaControlError("ollama_descriptor_invalid")
    return media, digest[7:], size


type _LayerDescriptor = tuple[str, str, int]


def _artifact_descriptors(
    artifact: dict[str, object],
) -> tuple[_LayerDescriptor, list[_LayerDescriptor]]:
    layers = artifact.get("layers")
    if (
        artifact.keys() != {"schemaVersion", "mediaType", "config", "layers"}
        or type(artifact["schemaVersion"]) is not int
        or artifact["schemaVersion"] != 2
        or artifact["mediaType"] != _MANIFEST
        or not isinstance(layers, list)
        or not 1 <= len(layers) <= _LAYER_LIMIT
    ):
        raise OllamaControlError("ollama_manifest_invalid")
    config = _descriptor(artifact["config"], {_CONFIG})
    config_size = config[2]
    descriptors = [_descriptor(layer, _LAYER_TYPES) for layer in layers]
    if (
        config_size > _JSON_LIMIT
        or sum(size for _, _, size in descriptors) + config_size > _ARTIFACT_LIMIT
        or sum(media == _MODEL for media, _, _ in descriptors) != 1
    ):
        raise OllamaControlError("ollama_artifact_limit")
    return config, descriptors


def _verify_layers(root: int, artifact: dict[str, object], deadline: float) -> None:
    (_, config_digest, config_size), descriptors = _artifact_descriptors(artifact)
    with _directory(root, "blobs") as blobs:
        config = json_object(
            _consume(
                blobs,
                "sha256-" + config_digest,
                size=config_size,
                cap=_JSON_LIMIT,
                digest=config_digest,
                return_bytes=True,
                deadline=deadline,
            )
        )
        if {key.casefold() for key in config} & {"remote_host", "remote_model"} or config.get(
            "model_format"
        ) != "gguf":
            raise OllamaControlError("ollama_artifact_unsupported_config")
        for _, digest, size in descriptors:
            _consume(
                blobs,
                "sha256-" + digest,
                size=size,
                cap=size,
                digest=digest,
                return_bytes=False,
                deadline=deadline,
            )


type ArtifactRootStamp = tuple[tuple[int, ...], ...]


def artifact_root_stamp(root: Path, tag: str, digest: str, deadline: float) -> ArtifactRootStamp:
    """Check the mount and entries for the bounded, digest-pinned local artifact plan."""
    if not valid_model(tag, digest):
        raise OllamaControlError("ollama_artifact_identity_invalid")
    name, version = tag.split(":")
    remaining(deadline)
    try:
        with (
            _root(root) as base,
            _directory(base, "blobs") as blobs,
            _directory(base, "manifests") as manifests,
            _model_directory(manifests, "registry.ollama.ai", deadline) as registry,
            _model_directory(registry, "library", deadline) as library,
            _model_directory(library, name, deadline) as model,
        ):
            _canonical_model_entry(model, version, deadline)
            manifest = _consume(
                model,
                version,
                size=None,
                cap=_JSON_LIMIT,
                digest=digest,
                return_bytes=True,
                deadline=deadline,
            )
            config, layers = _artifact_descriptors(json_object(manifest))
            roots = tuple(
                _physical_stamp(entry)
                for entry in (base, blobs, manifests, registry, library, model)
            )
            manifest_stamp = _entry_stamp(model, version, size=None, deadline=deadline)
            layer_stamps = tuple(
                _entry_stamp(blobs, "sha256-" + item_digest, size=size, deadline=deadline)
                for _, item_digest, size in (config, *layers)
            )
    except (OSError, NotImplementedError):
        raise OllamaControlError("ollama_artifact_unavailable") from None
    remaining(deadline)
    return (*roots, manifest_stamp, *layer_stamps)


def _entry_stamp(
    directory: int, name: str, *, size: int | None, deadline: float
) -> tuple[int, ...]:
    remaining(deadline)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or (size is not None and metadata.st_size != size):
            raise OllamaControlError("ollama_artifact_size_or_type")
        return _physical_stamp(fd)
    finally:
        os.close(fd)


def _physical_stamp(fd: int) -> tuple[int, ...]:
    _read_only(fd)
    filesystem = os.fstatvfs(fd)
    return (*_metadata(os.fstat(fd)), filesystem.f_fsid)


def verify_model_artifact(root: Path, tag: str, digest: str, deadline: float) -> None:
    """Check exact on-disk bytes inside an independently controlled host lease."""
    if not valid_model(tag, digest):
        raise OllamaControlError("ollama_artifact_identity_invalid")
    name, version = tag.split(":")
    remaining(deadline)
    try:
        with (
            _root(root) as base,
            _directory(base, "manifests") as manifests,
            _model_directory(manifests, "registry.ollama.ai", deadline) as registry,
            _model_directory(registry, "library", deadline) as library,
            _model_directory(library, name, deadline) as model,
        ):
            _canonical_model_entry(model, version, deadline)
            manifest = _consume(
                model,
                version,
                size=None,
                cap=_JSON_LIMIT,
                digest=digest,
                return_bytes=True,
                deadline=deadline,
            )
            _verify_layers(base, json_object(manifest), deadline)
    except (OSError, NotImplementedError):
        raise OllamaControlError("ollama_artifact_unavailable") from None
    remaining(deadline)
