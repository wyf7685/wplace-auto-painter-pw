from dataclasses import dataclass
from typing import LiteralString, TypeForm, cast, get_args, get_origin

from pydantic import BaseModel
lazy from pydantic.fields import FieldInfo

lazy from app.schemas.fields import FieldPath


@dataclass(frozen=True, slots=True)
class ModelField:
    model: type[BaseModel]
    path: FieldPath
    info: FieldInfo


class ModelProxy:
    __slots__ = ("_model", "_path")

    def __init__(self, model: type[BaseModel], path: tuple[str, ...] = ()) -> None:
        self._model = model
        self._path = path

    def __getattr__(self, name: str) -> ModelProxy:
        return ModelProxy(self._model, (*self._path, name))

    def __getitem__(self, _index: int) -> ModelProxy:
        return ModelProxy(self._model, (*self._path, ""))

    def _resolve(self) -> ModelField:
        path = self._path
        if not path or not path[-1]:
            raise AttributeError("A model field selector must end at a field, not a model or list element")

        annotation: TypeForm | None = self._model
        info: FieldInfo | None = None
        verified: list[LiteralString] = []
        for part in path:
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                info = annotation.model_fields.get(part)
                if info is None:
                    raise AttributeError(f"Field {part!r} not found in model {annotation.__name__!r}")
                annotation = info.annotation
                verified.append(cast("LiteralString", part))
            elif get_origin(annotation) is list and not part:
                annotation = get_args(annotation)[0]
            else:
                raise AttributeError(f"Cannot traverse model field path {path!r}")
        if info is None:
            raise AttributeError(f"Cannot retrieve model field path {path!r}")
        return ModelField(self._model, tuple(verified), info)


def model_proxy[Model: BaseModel](model: type[Model]) -> Model:
    """Provide model-typed navigation only for passing selections to retrieve_field()."""
    return cast("Model", ModelProxy(model))


def retrieve_field(selector: object) -> ModelField:
    """Resolve metadata without instantiating models; list indices do not enter the path."""
    if not isinstance(selector, ModelProxy):
        raise TypeError("Expected a model field selector")
    return selector._resolve()  # noqa: SLF001
