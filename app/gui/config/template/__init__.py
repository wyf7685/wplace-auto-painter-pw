lazy from .area_editor_dialog import AreaEditorDialog
lazy from .preview import TemplatePreview
lazy from .share_dialog import ShareDialog

type Area = tuple[int, int, int, int]

__all__ = ["Area", "AreaEditorDialog", "ShareDialog", "TemplatePreview"]
