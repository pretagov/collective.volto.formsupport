import re
from typing import Any

from collective.volto.formsupport import _
from collective.volto.formsupport.validation import getValidations
from plone import api
from plone.schema.email import _isemail
from zExceptions import BadRequest
from typing import Any
import re
from zope.i18n import translate

validation_message_matcher = re.compile("Validation failed\(([^\)]+)\): ")

# Show when, as volto-form-block stores it on a question with no `rules` list:
# one rule in three fields (show_when_when / show_when_is / show_when_to). Read
# as it always has been, for the forms of the sites that use it.
def always():
    return True


def value_is(value, target_value):
    if isinstance(target_value, list):
        return value in target_value
    return value == target_value


def value_is_not(value, target_value):
    if isinstance(target_value, list):
        return value not in target_value
    return value != target_value


show_when_validators = {
    "": always,
    "always": always,
    "value_is": value_is,
    "value_is_not": value_is_not,
}


def _given(value):
    """An answer as the non-empty strings it gives: a list answer gives each."""
    values = value if isinstance(value, list) else [value]
    return [str(item) for item in values if item is not None and str(item).strip() != ""]


# Each condition, given the earlier question's answers and the rule's `value`.
CONDITIONS = {
    "always": lambda given, to: True,
    "value_is": lambda given, to: to in given,
    "value_is_not": lambda given, to: to not in given,
    "filled": lambda given, to: bool(given),
    "empty": lambda given, to: not given,
}

ACTIONS = ("show", "lock", "readonly")


def is_complete(rule):
    """Does the rule say what it reads: a question, or `always`? One whose
    question has not been picked yet is not a rule yet, and decides nothing."""
    return rule.get("condition") == "always" or bool(rule.get("question"))


def rule_met(rule, answers):
    """Does one rule hold, for answers {field_id: answer}?"""
    condition = rule["condition"]
    if condition not in CONDITIONS:
        raise ValueError(f"A question's rule has an unknown condition: {condition!r}")
    given = [] if condition == "always" else _given(answers.get(rule["question"]))
    return CONDITIONS[condition](given, str(rule.get("value", "")))


def rules_hold(rules, action, answers):
    """Do all of a question's rules for `action` hold? None when it has none."""
    for rule in rules:
        if rule["action"] not in ACTIONS:
            raise ValueError(f"A question's rule has an unknown action: {rule['action']!r}")
    chosen = [rule for rule in rules if rule["action"] == action and is_complete(rule)]
    if not chosen:
        return None
    return all(rule_met(rule, answers) for rule in chosen)


def _as_mapping(display_values):
    """A field's display values as {value: label}.

    Stored either as that map, or as an ordered list of {"value", "label"}
    (a choice field's options, each with the value it submits and the label a
    person reads). The list keeps the options' order where it is authored;
    here only the lookup matters.
    """
    if isinstance(display_values, list):
        return {item["value"]: item["label"] for item in display_values}
    return display_values


class Field:
    def __init__(self, field_data: dict[str, Any]):
        def _attribute(attribute_name: str):
            setattr(self, attribute_name, field_data.get(attribute_name))

        _attribute("field_type")
        _attribute("id")
        _attribute("show_when_when")
        _attribute("show_when_is")
        _attribute("show_when_to")
        # What happens to the question when earlier answers say so: show,
        # lock or read-only (rules_hold). A question carries these, or the
        # one show-when rule above, not both.
        self.rules = field_data.get("rules")
        if self.rules is not None and any(
            field_data.get(key) for key in ("show_when_when", "show_when_is", "show_when_to")
        ):
            raise ValueError(
                f"question {field_data.get('field_id')!r} has both a rules list and show_when fields"
            )
        # The question's own value as stored on the form, which a read-only
        # answer keeps.
        self.stored_value = field_data.get("stored_value", "")
        _attribute("input_values")
        _attribute("widget")
        _attribute("use_as_reply_to")
        _attribute("use_as_reply_bcc")
        self.required = field_data.get("required")
        self.validations = field_data.get("validations", {})
        self._display_value_mapping = _as_mapping(field_data.get("display_value_mapping"))
        self._value = field_data.get("value", "")
        self._custom_field_id = field_data.get("custom_field_id")
        self._label = field_data.get("label", "")
        self._field_id = field_data.get("field_id", "")

    @property
    def display_value(self):
        mapping = self._display_value_mapping or {}
        if isinstance(self._value, list):
            return ", ".join(mapping.get(value, value) for value in self._value)
        return mapping.get(self._value, self._value)

    @property
    def internal_value(self):
        return self._value

    def should_show(self, show_when_is, target_value):
        always_show_validator = show_when_validators["always"]
        if not show_when_is:
            return always_show_validator()
        show_when_validator = show_when_validators[show_when_is]
        if not show_when_validator:
            return always_show_validator
        return show_when_validator(value=self.internal_value, target_value=target_value)

    @property
    def label(self):
        return self._label if self._label else self.field_id

    @property
    def field_id(self):
        if self._custom_field_id:
            return self._custom_field_id
        return self._field_id if self._field_id else self._label

    @property
    def send_in_email(self):
        return True

    def validate(self, request):
        # Making sure we've got a validation that actually exists.
        if not self._value and not self.required:
            return
        errors = {}

        if self.required and not self.internal_value:
            errors["required"] = "This field is required"

        available_validations = [
            validation
            for validationId, validation in getValidations()
            if validationId in self.validations.keys()
        ]
        for validation in available_validations:
            error = validation(self._value, **self.validations.get(validation._name))
            if error:
                match_result = validation_message_matcher.match(error)
                # We should be able to clean up messages that follow the
                #   `Validation failed({validation_id}): {message}` pattern.
                #   No guarantees we will encounter it though.
                if match_result:
                    error = validation_message_matcher.sub("", error)

                errors[validation._name] = error

        return (
            errors
        )  # Return None to match how errors normally return in z3c.form


class YesNoField(Field):
    @property
    def display_value(self):
        if not self._display_value_mapping:
            return self.internal_value
        if self.internal_value is True:
            return self._display_value_mapping.get("yes")
        elif self.internal_value is False:
            return self._display_value_mapping.get("no")


class AttachmentField(Field):
    @property
    def send_in_email(self):
        return False


class EmailField(Field):
    def validate(self, request):
        errors = super().validate(request=request)
        if not self.internal_value:
            return
        if not _isemail(self.internal_value or ""):
            errors["validation"] = translate(
                _(
                    "wrong_email",
                    default='Email not valid in "${field}" field.',
                    mapping={
                        "field": self.label,
                    },
                ),
                context=request,
            )
        return errors


class DateField(Field):
    def display_value(self):
        return api.portal.get_localized_time(self.internal_value or "")

class TimeField(Field):
    def display_value(self):
        return api.portal.get_localized_time(self.internal_value, time_only=True)


def construct_field(field_data):
    if field_data.get("widget") == "single_choice":
        return YesNoField(field_data)
    elif field_data.get("field_type") == "attachment":
        return AttachmentField(field_data)
    elif field_data.get("field_type") in ["from", "email"]:
        return EmailField(field_data)
    elif field_data.get("field_type") == "date":
        return DateField(field_data)
    elif field_data.get("field_type") == "time":
        return TimeField(field_data)

    return Field(field_data)


def construct_fields(fields):
    return [construct_field(field) for field in fields]
