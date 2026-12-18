from app.gui.config.editor.issues import IssueTracker
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import ValidationIssue
from app.i18n import tr, tr_lazy
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import RawValue


def test_replace_sections_retains_other_field_issues_and_drops_general_messages() -> None:
    tracker = IssueTracker()
    global_field = ValidationIssue(None, ("proxy",), tr_lazy("config.validation.proxy_format"))
    invalid = tr_lazy("config.validation.integer_required", field="Min")
    user_field = ValidationIssue("user-1", ("min_paint_charges",), invalid)
    general = ValidationIssue(None, (), tr_lazy("config.save.validation_failed"))
    tracker.replace_sections(("global", "users"), (general, global_field, user_field))
    tracker.mark_focused(global_field)

    replacement = ValidationIssue(
        "user-1", ("max_paint_charges",), tr_lazy("config.validation.integer_required", field="Max")
    )
    tracker.replace_sections(("users",), (replacement,))

    assert tracker.issues == (replacement, global_field)
    assert tracker.next_field_issue() == replacement


def test_apply_field_edit_prunes_purchase_and_template_overlap_issues() -> None:
    session = ConfigEditSession({"users": []})
    user = session.add_user()
    tracker = IssueTracker()
    target_issue = ValidationIssue(
        user.key, ("auto_purchase", "target_max"), tr_lazy("config.validation.integer_required", field="Target")
    )
    retain_issue = ValidationIssue(
        user.key,
        ("auto_purchase", "retain_droplets"),
        tr_lazy("config.validation.integer_required", field="Retain"),
    )
    overlap_issue = ValidationIssue(
        user.key,
        ("selected_area",),
        tr_lazy("config.save.selected_area_no_overlap", width=10, height=10),
        code="area_no_overlap",
    )
    format_issue = ValidationIssue(user.key, ("selected_area",), tr_lazy("config.validation.selected_area_format"))
    tracker.replace_sections(("users",), (target_issue, retain_issue, overlap_issue, format_issue))

    previous: RawValue = {"type": "max_charges", "target_max": "bad", "retain_droplets": "bad"}
    updated: RawValue = {"type": "max_charges", "target_max": "10", "retain_droplets": "bad"}
    session.set_value(user.key, ("auto_purchase",), updated)
    assert tracker.apply_field_edit(session, user.key, ("auto_purchase",), previous, updated)
    assert tracker.issues == (retain_issue, overlap_issue, format_issue)

    charges_mode: RawValue = {"type": "charges", "target_max": "10", "retain_droplets": "bad"}
    session.set_value(user.key, ("auto_purchase",), charges_mode)
    assert not tracker.apply_field_edit(session, user.key, ("auto_purchase",), updated, charges_mode)
    assert tracker.issues == (retain_issue, overlap_issue, format_issue)

    none_mode: RawValue = {"type": "none", "target_max": "10", "retain_droplets": "bad"}
    session.set_value(user.key, ("auto_purchase",), none_mode)
    assert tracker.apply_field_edit(session, user.key, ("auto_purchase",), charges_mode, none_mode)
    assert tracker.issues == (overlap_issue, format_issue)

    session.set_value(user.key, ("_template_source",), "new.png")
    assert tracker.apply_field_edit(session, user.key, ("_template_source",), None, "new.png")
    assert tracker.issues == (format_issue,)


def test_identifier_edit_and_user_removal_refresh_duplicate_issues() -> None:
    session = ConfigEditSession({"users": []})
    first = session.add_user()
    second = session.add_user()
    third = session.add_user()
    for user in (first, second, third):
        session.set_value(user.key, ("identifier",), "same")

    tracker = IssueTracker()
    assert tracker.validate_field(session, first.key, ("identifier",))
    assert {issue.user_key for issue in tracker.issues} == {first.key, second.key, third.key}
    assert all(issue.code is ValidationErrorCode.IDENTIFIER_DUPLICATE for issue in tracker.issues)

    session.set_value(third.key, ("identifier",), "unique")
    assert tracker.apply_field_edit(session, third.key, ("identifier",), None, "unique")
    assert {issue.user_key for issue in tracker.issues} == {first.key, second.key}

    session.remove_user(second.key)
    tracker.remove_user(session, second.key)
    assert tracker.issues == ()


def test_queries_and_focus_cycling_skip_general_issues() -> None:
    tracker = IssueTracker()
    general_a = ValidationIssue(None, (), tr_lazy("config.save.failed", detail="disk full"))
    general_dup = ValidationIssue(None, (), tr_lazy("config.save.failed", detail="disk full"))
    general_b = ValidationIssue(None, (), tr_lazy("config.save.partial"))
    global_issue = ValidationIssue(None, ("proxy",), tr_lazy("config.validation.proxy_format"))
    user_issue = ValidationIssue("user-1", ("identifier",), tr_lazy("config.validation.identifier_empty"))
    tracker.replace_sections(("global", "users"), (general_a, global_issue, general_dup, user_issue, general_b))

    assert tracker.error_counts() == {None: 1, "user-1": 1}
    assert tracker.global_error_count() == 1
    assert tracker.field_error_count() == 2
    assert tracker.general_messages() == (tr("config.save.failed", detail="disk full"), tr("config.save.partial"))
    assert tracker.for_user(None) == (general_a, global_issue, general_dup, general_b)
    assert tracker.for_user("user-1") == (user_issue,)

    assert tracker.next_field_issue() == global_issue
    tracker.mark_focused(global_issue)
    assert tracker.next_field_issue() == user_issue
    tracker.mark_focused(user_issue)
    assert tracker.next_field_issue() == global_issue
