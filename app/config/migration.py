from pathlib import Path
from typing import Any

lazy from app.log import logger

lazy from .model import UsersConfig
lazy from .storage import read_document
lazy from .templates import (
    TemplatePlan,
    TemplateSaveError,
    TemplateTransaction,
    image_dimensions,
    is_template_id,
    prune_orphan_templates,
    read_image,
)


def migrate_templates(document: dict[str, Any], path: Path, directory: Path, *, startup: bool) -> dict[str, Any]:
    """Copy legacy templates to UUID filenames before switching their references."""
    users = document.get("users")
    if not isinstance(users, list):
        return document

    # TODO(v0.4.0): Remove legacy template migration after the v0.3.x compatibility window.
    legacy: list[int] = []
    changed = False
    for index, user in enumerate(users):
        template = user.get("template") if isinstance(user, dict) else None
        if not isinstance(template, dict):
            continue
        file_id = template.get("file_id")
        if not isinstance(file_id, str) or not (name := file_id.strip()):
            continue
        if is_template_id(name):
            continue
        legacy.append(index)
        if "alias" not in template:
            template["alias"] = name
            changed = True

    if legacy or startup:
        try:
            config = UsersConfig.model_validate(document, extra="ignore")
        except ValueError:
            # The editor can repair incomplete drafts; never rewrite them on load.
            return document
        imports: dict[str, TemplatePlan] = {}
        for index in legacy:
            user_config = config.users[index]
            old_id = user_config.template.file_id
            if old_id not in imports:
                source = directory / f"{old_id}.png"
                try:
                    data = read_image(source)
                    if image_dimensions(data) is None:
                        continue
                    imports[old_id] = TemplatePlan.from_content(directory, user_config.identifier, data)
                except OSError as exc:
                    logger.opt(exception=exc).warning("Cannot migrate template; source={!s}", source)
                    continue
            file_id = imports[old_id].target.stem
            user_config.template.file_id = file_id
            users[index]["template"]["file_id"] = file_id

        if changed or imports:
            try:
                with TemplateTransaction(directory).publish(tuple(imports.values()), path):
                    config.commit_document(path, document)
            except OSError, TemplateSaveError:
                logger.opt(exception=True).warning("Template migration failed; config_file={!s}", path)
                # The replacement may have succeeded before reporting an error.
                return read_document(path)
        if startup and config.users:
            referenced = {user.template.file_id for user in config.users}
            if all(is_template_id(name) for name in referenced):
                # TODO(v0.4.0): Stop retaining templates referenced by config.json for rollback.
                legacy_path = path.with_name("config.json")
                if legacy_path != path and legacy_path.exists():
                    try:
                        previous = UsersConfig.model_validate(read_document(legacy_path), extra="ignore")
                    except OSError, ValueError, TypeError:
                        logger.opt(exception=True).warning("Skipping template cleanup; config_file={!s}", legacy_path)
                        return document
                    referenced.update(user.template.file_id for user in previous.users)
                prune_orphan_templates(directory, referenced)
    return document
