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
    legacy: dict[str, list[int]] = {}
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
        legacy.setdefault(name, []).append(index)
        if "alias" not in template:
            template["alias"] = name
            changed = True

    if legacy or startup:
        try:
            config = UsersConfig.model_validate(document, extra="ignore")
        except ValueError:
            # The editor can repair incomplete drafts; never rewrite them on load.
            return document
        imports: list[TemplatePlan] = []
        for old_id, indices in legacy.items():
            # All references to one source must migrate together, including after a transient read failure.
            source = directory / f"{old_id}.png"
            try:
                data = read_image(source)
            except OSError:
                logger.opt(exception=True).warning("Cannot migrate template; source={!s}", source)
                continue
            if image_dimensions(data) is None:
                continue
            plan = TemplatePlan.from_content(directory, config.users[indices[0]].identifier, data)
            imports.append(plan)
            file_id = plan.target.stem
            for index in indices:
                config.users[index].template.file_id = file_id
                users[index]["template"]["file_id"] = file_id

        if changed or imports:
            try:
                with TemplateTransaction(directory).publish(tuple(imports), path):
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
