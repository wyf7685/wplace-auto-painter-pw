lazy from .area_editor_dialog import AreaEditorDialog
lazy from .preview import TemplatePreview

type Area = tuple[int, int, int, int]

__all__ = ["Area", "AreaEditorDialog", "TemplatePreview"]
