"""A question's rules, read on @submit-form.

Each question can carry a list of rules, `rules`. A rule says what happens to
the question (`action`) when an earlier question's answer (`question`, that
question's `field_id`) meets a `condition` (and a `value`, where it compares):

- `show`: the question applies only while its show rules hold. Hidden, it is
  not checked: an answer it cannot be given is not refused.
- `lock`: while its lock rules hold, the question takes no answer. A browser
  sends nothing for a disabled control, so any answer is refused.
- `readonly`: while its read-only rules hold, the answer is the question's own
  stored value. A browser sends a read-only control's value as it was, so any
  other answer is refused.

Rules with the same action must all hold. Conditions: `value_is`,
`value_is_not`, `filled`, `empty`, and `always` (no earlier question: the rule
always holds).

A question with no `rules` list is read as before: the one show-when rule
volto-form-block stores (`show_when_when`, `show_when_is`, `show_when_to`), for
the forms of the sites that use it. A question carrying both is an error.
"""
import unittest

import transaction
from plone import api
from plone.app.testing import SITE_OWNER_NAME, SITE_OWNER_PASSWORD, TEST_USER_ID, setRoles
from plone.registry.interfaces import IRegistry
from plone.restapi.testing import RelativeSession
from zope.component import getUtility

from collective.volto.formsupport.testing import VOLTO_FORMSUPPORT_API_FUNCTIONAL_TESTING


def question(field_id, **extra):
    return {"field_id": field_id, "field_type": "text", "label": field_id, **extra}


def short(field_id, **extra):
    """A question that refuses more than five characters."""
    return question(
        field_id,
        validations=["maxCharacters"],
        validationSettings={"maxCharacters-characters": "5"},
        **extra,
    )


def answers(**values):
    return [{"field_id": field_id, "value": value, "label": field_id} for field_id, value in values.items()]


class TestRules(unittest.TestCase):
    layer = VOLTO_FORMSUPPORT_API_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        registry = getUtility(IRegistry)
        registry["plone.email_from_address"] = "site_addr@plone.com"
        registry["plone.email_from_name"] = "Plone test site"
        self.api_session = RelativeSession(self.portal.absolute_url())
        self.api_session.headers.update({"Accept": "application/json"})
        self.api_session.auth = (SITE_OWNER_NAME, SITE_OWNER_PASSWORD)
        self.document = api.content.create(type="Document", title="Rules", container=self.portal)
        transaction.commit()

    def tearDown(self):
        self.api_session.close()
        api.content.delete(obj=self.document)
        transaction.commit()

    def submit(self, questions, data):
        self.document.blocks = {"form-id": {"@type": "form", "store": True, "subblocks": questions}}
        transaction.commit()
        response = self.api_session.post(
            f"{self.document.absolute_url()}/@submit-form",
            json={"block_id": "form-id", "data": data},
        )
        transaction.commit()
        return response

    def errors(self, response):
        self.assertEqual(response.status_code, 400, response.text)
        return response.json()["error"]["errors"]

    # show

    def test_a_hidden_question_is_not_checked(self):
        rules = [{"@id": "r1", "action": "show", "question": "topic", "condition": "value_is", "value": "other"}]
        response = self.submit(
            [question("topic"), short("detail", rules=rules)],
            answers(topic="news", detail="far too long"),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_a_shown_question_is_checked(self):
        rules = [{"@id": "r1", "action": "show", "question": "topic", "condition": "value_is", "value": "other"}]
        response = self.submit(
            [question("topic"), short("detail", rules=rules)],
            answers(topic="other", detail="far too long"),
        )
        self.assertIn("detail", self.errors(response))

    def test_every_show_rule_must_hold(self):
        rules = [
            {"@id": "r1", "action": "show", "question": "topic", "condition": "value_is", "value": "other"},
            {"@id": "r2", "action": "show", "question": "consent", "condition": "filled"},
        ]
        qs = [question("topic"), question("consent"), short("detail", rules=rules)]
        hidden = self.submit(qs, answers(topic="other", consent="", detail="far too long"))
        self.assertEqual(hidden.status_code, 200, hidden.text)
        shown = self.submit(qs, answers(topic="other", consent="yes", detail="far too long"))
        self.assertIn("detail", self.errors(shown))

    def test_conditions(self):
        cases = [
            ("value_is_not", "other", "news", True),
            ("value_is_not", "other", "other", False),
            ("filled", None, "anything", True),
            ("filled", None, "", False),
            ("empty", None, "", True),
            ("empty", None, "anything", False),
        ]
        for is_, to, topic, shown in cases:
            with self.subTest(is_=is_, topic=topic):
                rule = {"@id": "r1", "action": "show", "question": "topic", "condition": is_}
                if to is not None:
                    rule["value"] = to
                response = self.submit(
                    [question("topic"), short("detail", rules=[rule])],
                    answers(topic=topic, detail="far too long"),
                )
                if shown:
                    self.assertIn("detail", self.errors(response))
                else:
                    self.assertEqual(response.status_code, 200, response.text)

    def test_a_list_answer_matches_any_of_its_values(self):
        rules = [{"@id": "r1", "action": "show", "question": "topics", "condition": "value_is", "value": "other"}]
        response = self.submit(
            [question("topics", field_type="checkbox"), short("detail", rules=rules)],
            answers(topics=["news", "other"], detail="far too long"),
        )
        self.assertIn("detail", self.errors(response))

    def test_an_unknown_condition_is_an_error(self):
        rules = [{"@id": "r1", "action": "show", "question": "topic", "condition": "resembles", "value": "x"}]
        # Raised, not guessed at: the submit fails rather than skip the rule.
        response = self.submit([question("topic"), short("detail", rules=rules)], answers(topic="x", detail="y"))
        self.assertEqual(response.status_code, 500, response.text)

    def test_a_rule_with_no_question_yet_decides_nothing(self):
        # An author adds a rule, then picks its question: saved in between, it
        # neither hides the question nor locks it.
        rules = [{"@id": "r1", "action": "show", "condition": "value_is"}, {"@id": "r2", "action": "lock", "condition": "filled"}]
        response = self.submit([short("detail", rules=rules)], answers(detail="far too long"))
        self.assertIn("maxCharacters", self.errors(response)["detail"])

    # lock

    def test_a_locked_question_takes_no_answer(self):
        rules = [{"@id": "r1", "action": "lock", "condition": "always"}]
        response = self.submit([question("ref", rules=rules)], answers(ref="typed in"))
        self.assertIn("locked", self.errors(response)["ref"])

    def test_a_lock_that_does_not_hold_leaves_the_question_open(self):
        rules = [{"@id": "r1", "action": "lock", "question": "topic", "condition": "value_is", "value": "closed"}]
        response = self.submit([question("topic"), question("ref", rules=rules)], answers(topic="open", ref="typed in"))
        self.assertEqual(response.status_code, 200, response.text)

    # read-only

    def test_a_read_only_answer_keeps_its_stored_value(self):
        rules = [{"@id": "r1", "action": "readonly", "condition": "always"}]
        qs = [question("ref", value="ABC-1", rules=rules)]
        kept = self.submit(qs, answers(ref="ABC-1"))
        self.assertEqual(kept.status_code, 200, kept.text)
        changed = self.submit(qs, answers(ref="XYZ-9"))
        self.assertIn("readonly", self.errors(changed)["ref"])

    # the three fields other sites' forms still use

    def test_the_old_show_when_fields_still_work(self):
        # A question with no rules list is read as before: show when, by the
        # trigger question's answer, is and is not.
        old = dict(show_when_when="topic", show_when_is="value_is", show_when_to="other")
        qs = [question("topic"), short("detail", **old)]
        hidden = self.submit(qs, answers(topic="news", detail="far too long"))
        self.assertEqual(hidden.status_code, 200, hidden.text)
        shown = self.submit(qs, answers(topic="other", detail="far too long"))
        self.assertIn("detail", self.errors(shown))

    def test_always_shown_the_old_way(self):
        response = self.submit([short("detail", show_when_when="always")], answers(detail="far too long"))
        self.assertIn("detail", self.errors(response))

    def test_a_question_with_both_is_an_error(self):
        # Two rules for one question, which could disagree: refused, not one
        # silently winning.
        rules = [{"@id": "r1", "action": "show", "question": "topic", "condition": "value_is", "value": "other"}]
        response = self.submit(
            [question("topic"), short("detail", rules=rules, show_when_when="topic", show_when_to="news")],
            answers(topic="other", detail="x"),
        )
        self.assertEqual(response.status_code, 500, response.text)
