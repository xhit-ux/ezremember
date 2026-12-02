import json
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

from .backup import validate_backup
from .local_model import FILES, sha256, verify_model

IMAGE_VARS = {
    "postgres": "EZREMEMBER_POSTGRES_IMAGE",
    "hub": "EZREMEMBER_HUB_IMAGE",
    "embedding": "EZREMEMBER_OLLAMA_IMAGE",
}


def docker(*arguments):
    return subprocess.check_output(["docker", *arguments], text=True, encoding="utf-8").strip()


def image_id(image):
    return docker("image", "inspect", "--format", "{{.Id}}", image)


def bundle_export(data_dir, backup, dest):
    models = Path(data_dir) / "models" / "ollama"
    verify_model(models)
    backup = Path(backup)
    validate_backup(backup)
    services = json.loads(docker("compose", "config", "--format", "json"))["services"]
    dest = Path(dest).resolve()
    dest.mkdir()
    images = {}
    for service in IMAGE_VARS:
        source = services[service]["image"]
        identity = image_id(source)
        alias = image_alias(service, identity)
        docker("image", "tag", identity, alias)
        images[service] = identity
    tar = dest / "images.tar"
    docker("image", "save", "-o", str(tar), *(image_alias(service, identity) for service, identity in images.items()))
    shutil.copytree(backup, dest / "backup")
    copy_model(models, dest / "models")
    (dest / "manifest.json").write_text(
        json.dumps({"format": 1, "images_sha256": sha256(tar), "images": images}, indent=2), encoding="utf-8",
    )
    return {"path": str(dest)}


def image_alias(service, identity):
    return f"ezremember-offline/{service}:{identity.removeprefix('sha256:')}"


def copy_model(source, dest):
    for relative in sorted(FILES):
        expected = FILES[relative]
        target = dest / relative
        if target.exists():
            if sha256(target) != expected:
                raise ValueError(f"目标模型文件已有不同内容：{target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}-{uuid4().hex}")
        try:
            shutil.copyfile(source / relative, staging)
            if sha256(staging) != expected:
                raise ValueError(f"复制的模型文件摘要不符：{relative}")
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)


def bundle_load(source, data_dir):
    source, data_dir = Path(source).resolve(), Path(data_dir).resolve()
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    images = manifest["images"]
    if manifest["format"] != 1 or set(images) != set(IMAGE_VARS) or not all(
        re.fullmatch(r"sha256:[0-9a-f]{64}", identity) for identity in images.values()
    ):
        raise ValueError("离线包版本或镜像清单无效")
    tar = source / "images.tar"
    if sha256(tar) != manifest["images_sha256"]:
        raise ValueError("离线镜像归档摘要不符")
    backup_manifest = validate_backup(source / "backup")
    verify_model(source / "models")
    export = data_dir / "memory" / "export"
    if export.exists() and validate_backup(export) != backup_manifest:
        raise ValueError(f"备份目标已有不同内容：{export}")
    docker("image", "load", "-i", str(tar))
    settings = []
    for service, identity in images.items():
        alias = image_alias(service, identity)
        if image_id(alias) != identity:
            raise ValueError(f"导入镜像摘要不符：{service}")
        settings.append(f"{IMAGE_VARS[service]}={alias}")
    copy_model(source / "models", data_dir / "models" / "ollama")
    if not export.exists():
        staging = export.with_name(f".export-{uuid4().hex}")
        try:
            shutil.copytree(source / "backup", staging)
            validate_backup(staging)
            staging.rename(export)
        finally:
            if staging.exists() and staging.resolve().is_relative_to(data_dir):
                shutil.rmtree(staging)
    env_file = data_dir / "images.env"
    env_file.write_text("\n".join(settings) + "\n", encoding="utf-8")
    return {"env_file": str(env_file), "backup": str(export)}
