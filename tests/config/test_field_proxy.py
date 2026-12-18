import pytest
from pydantic import BaseModel, Field

from app.config import GlobalConfig, UsersConfig
from app.gui.config.fields.proxy import model_proxy, retrieve_field
from app.schemas import UserConfig, WplaceCredentials


def test_nested_list_fields_resolve_without_constructing_models() -> None:
    def forbidden_factory() -> list[UserConfig]:
        raise AssertionError("Resolving field metadata must not execute a default factory")

    class Example(BaseModel):
        users: list[UserConfig] = Field(default_factory=forbidden_factory)

    root = model_proxy(Example)
    first = retrieve_field(root.users[0].credentials.token)
    other = retrieve_field(root.users[19].credentials.token)

    assert first.model is Example
    assert first.path == ("users", "credentials", "token")
    assert first.info is WplaceCredentials.model_fields["token"]
    assert other == first


def test_user_root_and_union_field_keep_the_original_metadata() -> None:
    root = model_proxy(UserConfig)
    credentials = retrieve_field(root.credentials.cf_clearance)
    purchase = retrieve_field(root.auto_purchase)

    assert credentials.model is UserConfig
    assert credentials.path == ("credentials", "cf_clearance")
    assert credentials.info is WplaceCredentials.model_fields["cf_clearance"]
    assert purchase.info is UserConfig.model_fields["auto_purchase"]


@pytest.mark.parametrize("selection", ["root", "list_item", "unknown", "union_child", "scalar_child"])
def test_incomplete_or_unsupported_selections_are_rejected(selection: str) -> None:
    root = model_proxy(GlobalConfig)
    attribute = "target_max" if selection == "union_child" else "missing_field"
    match selection:
        case "root":
            value = root
        case "list_item":
            value = model_proxy(UsersConfig).users[0]
        case "unknown":
            value = getattr(root, attribute)
        case "union_child":
            value = getattr(model_proxy(UsersConfig).users[0].auto_purchase, attribute)
        case _:
            value = getattr(root.browser, attribute)

    with pytest.raises(AttributeError):
        retrieve_field(value)


def test_real_values_cannot_be_mistaken_for_field_selectors() -> None:
    with pytest.raises(TypeError, match="model field selector"):
        retrieve_field("chromium")
