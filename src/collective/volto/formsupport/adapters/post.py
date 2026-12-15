from collective.volto.formsupport import _
from collective.volto.formsupport.interfaces import ICaptchaSupport
from collective.volto.formsupport.interfaces import IPostAdapter
from collective.volto.formsupport.restapi import GLOBAL_FORM_REGISTRY_RECORD_ID
from collective.volto.formsupport.restapi.services.submit_form.field import (
    construct_field,
    construct_fields,
    rules_hold,
)
from collective.volto.formsupport.utils import get_blocks
from collective.volto.otp.utils import validate_email_token
from copy import deepcopy
from plone import api
from plone.restapi.deserializer import json_body
from zExceptions import BadRequest
from zope.component import adapter
from zope.component import getMultiAdapter
from zope.i18n import translate
from zope.interface import implementer
from zope.interface import Interface

import base64
import math
import os
from datetime import datetime
from urllib.parse import urlparse

from plone.restapi.serializer.converters import json_compatible


@implementer(IPostAdapter)
@adapter(Interface, Interface)
class PostAdapter:
    block_id = None
    block = {}

    def __init__(self, context, request):
        self.context = context
        self.request = request
        self.form_data = self.extract_data_from_request()
        self.block_id = self.form_data.get("block_id", "")
        self.global_form_id = self.extract_data_from_request().get("global_form_id", "")
        if self.block_id:
            self.block = self.get_block_data(
                block_id=self.block_id,
                global_form_id=self.form_data.get("global_form_id"),
            )

    def __call__(self):
        """
        Avoid XSS injections and other attacks.

        - cleanup HTML with plone transform
        - remove from data, fields not defined in form schema
        """

        self.validate_form()

        filtered_fields = self.filter_parameters()

        # Each answer by its question's field_id, as the rules name them.
        answers = {
            submitted["field_id"]: submitted.get("value")
            for submitted in self.form_data.get("data", [])
            if submitted.get("field_id") is not None
        }
        errors = {}
        for field in filtered_fields:
            if field.rules is None:
                # No rules list: the one show-when rule volto-form-block
                # stores, read as it always has been.
                if not self.shown_the_old_way(field, filtered_fields):
                    continue
                field_errors = field.validate(self.request)
                if field_errors:
                    errors[field.field_id] = field_errors
                continue
            # Hidden by its show rules: the question does not apply, and an
            # answer it could not be given is not refused.
            if rules_hold(field.rules, "show", answers) is False:
                continue
            if rules_hold(field.rules, "lock", answers):
                # A browser sends nothing for a locked (disabled) control.
                errors[field.field_id] = {"locked": "This question can't be answered now"}
                continue
            if rules_hold(field.rules, "readonly", answers) and field.internal_value != field.stored_value:
                # A browser sends a read-only control's value as it was.
                errors[field.field_id] = {"readonly": "This answer can't be changed"}
                continue

            field_errors = field.validate(self.request)

            if field_errors:
                errors[field.field_id] = field_errors

        if errors:
            self.request.response.setStatus(400)
            return json_compatible(
                {
                    "error": {
                        "type": "Invalid",
                        "errors": errors,
                    }
                }
            )

        # for field in self.filter_parameters():
        #     field.validate(request=self.request)

        return self.form_data

    @staticmethod
    def shown_the_old_way(field, filtered_fields):
        """A question's show-when rule as volto-form-block stores it: shown
        unless the trigger question was submitted and its answer says not."""
        show_when = field.show_when_when
        if not show_when or show_when == "always":
            return True
        target_field = [val for val in filtered_fields if val.id == show_when]
        if not target_field:
            return True
        return target_field[0].should_show(
            show_when_is=field.show_when_is, target_value=field.show_when_to
        )

    def extract_data_from_request(self):
        form_data = json_body(self.request)

        fixed_fields = []
        transforms = api.portal.get_tool(name="portal_transforms")

        block = self.get_block_data(
            block_id=form_data.get("block_id", ""),
            global_form_id=form_data.get("global_form_id"),
        )
        block_fields = [x.get("field_id", "") for x in block.get("subblocks", [])]
        custom_block_fields = [
            block.get(field_id) for field_id in block_fields if block.get(field_id)
        ]

        for form_field in form_data.get("data", []):
            field_id = form_field.get("custom_field_id", form_field.get("field_id", ""))
            if field_id not in block_fields and field_id not in custom_block_fields:
                # unknown field, skip it
                continue
            new_field = deepcopy(form_field)
            value = new_field.get("value", "")
            if isinstance(value, str):
                stream = transforms.convertTo("text/plain", value, mimetype="text/html")
                new_field["value"] = stream.getData().strip()
            fixed_fields.append(new_field)

        form_data["data"] = fixed_fields

        return form_data

    def get_block_data(self, block_id, global_form_id):
        blocks = get_blocks(self.context)
        if global_form_id:
            global_forms = api.portal.get_registry_record(
                GLOBAL_FORM_REGISTRY_RECORD_ID
            )
            if global_forms:
                blocks = {**blocks, **global_forms}
        if not blocks:
            return {}
        # Prefer a local form, fall back to a global one -- in two passes,
        # because a single pass returns whichever comes first in the merged
        # dict. The fallback runs ONLY when a global_form_id was asked for: the
        # one-pass version compared `block.get("global_form_id")` against a
        # missing global_form_id, so None == None matched every block and any
        # form in the context answered for any block_id. That is what let
        # `block_id: "unknown"` be accepted and submitted
        # (test_email_not_send_if_block_id_is_incorrect_or_not_present).
        for id, block in blocks.items():
            if block.get("@type", "") == "form" and id == block_id:
                return block
        if global_form_id:
            for id, block in blocks.items():
                if block.get("@type", "") != "form":
                    continue
                if (
                    id == global_form_id
                    or block.get("global_form_id") == global_form_id
                ):
                    return block
        return {}

    def validate_form(self):
        """
        check all required fields and parameters
        """
        if not self.block_id:
            raise BadRequest(
                translate(
                    _("missing_blockid_label", default="Missing block_id"),
                    context=self.request,
                )
            )
        if not self.block:
            raise BadRequest(
                translate(
                    _(
                        "block_form_not_found_label",
                        default='Block with @type "form" and id "$block" not found in this context: $context',
                        mapping={
                            "block": self.block_id,
                            "context": self.context.absolute_url(),
                        },
                    ),
                    context=self.request,
                ),
            )

        if not self.block.get("store", False) and not self.block.get("send", []):
            raise BadRequest(
                translate(
                    _(
                        "missing_action",
                        default='You need to set at least one form action between "send" and "store".',  # noqa
                    ),
                    context=self.request,
                )
            )

        if not self.form_data.get("data", []) and not self.form_data.get("attachments"):
            raise BadRequest(
                translate(
                    _(
                        "empty_form_data",
                        default="Empty form data.",
                    ),
                    context=self.request,
                )
            )

        self.validate_attachments()
        if self.block.get("captcha", False):
            getMultiAdapter(
                (self.context, self.request),
                ICaptchaSupport,
                name=self.block["captcha"],
            ).verify(self.form_data.get("captcha"))

        self.validate_bcc()

    def validate_bcc(self):
        """
        If otp validation is enabled, check if is valid
        """
        bcc_fields = []
        email_otp_verification = self.block.get("email_otp_verification", False)
        block_id = self.form_data.get("block_id", "")
        for field in self.block.get("subblocks", []):
            if field.get("use_as_bcc", False):
                field_id = field.get("field_id", "")
                if field_id not in bcc_fields:
                    bcc_fields.append(field_id)
        if not bcc_fields:
            return
        if not email_otp_verification:
            return
        for data in self.form_data.get("data", []):
            value = data.get("value", "")
            if not value:
                continue
            if data.get("field_id", "") not in bcc_fields:
                continue
            otp = data.get("otp", "")
            if not otp:
                raise BadRequest(
                    api.portal.translate(
                        _(
                            "otp_validation_missing_value",
                            default="Missing OTP value. Unable to submit the form.",
                        )
                    )
                )
            if not validate_email_token(block_id, value, otp):
                raise BadRequest(
                    api.portal.translate(
                        _(
                            "otp_validation_wrong_value",
                            default="${email}'s OTP is wrong",
                            mapping={"email": data["value"]},
                        )
                    )
                )

    def validate_attachments(self):
        """
        * validate attachments size (total size of all attachments must be less
          than FORM_ATTACHMENTS_LIMIT)
        """
        attachments_limit = os.environ.get("FORM_ATTACHMENTS_LIMIT", "")
        if not attachments_limit:
            return
        attachments = self.form_data.get("attachments", {})
        attachments_len = 0
        for value in attachments.values():
            data = value.get("data", "")
            if value.get("encoding") == "base64":
                attachments_len += len(base64.b64decode(data))
            else:
                attachments_len += len(data)
        if attachments_len > float(attachments_limit) * pow(1024, 2):
            size_name = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
            i = int(math.floor(math.log(attachments_len, 1024)))
            p = math.pow(1024, i)
            s = round(attachments_len / p, 2)
            uploaded_str = f"{s} {size_name[i]}"
            raise BadRequest(
                translate(
                    _(
                        "attachments_too_big",
                        default="Attachments too big. You uploaded ${uploaded_str},"
                        " but limit is ${max} MB. Try to compress files.",
                        mapping={
                            "max": attachments_limit,
                            "uploaded_str": uploaded_str,
                        },
                    ),
                    context=self.request,
                )
            )

    def filter_parameters(self):
        """
        do not send attachments fields.
        Used for email message body, and xml attachment (?)
        """
        fields = [field for field in self.format_fields() if field.send_in_email]

        additionalInfo = self.block.get('sendAdditionalInfo', [])

        # Using the referer rather than self.context as the context doesn't always match up to the current page depending on the form setup.
        pageUrl = self.request.get("HTTP_REFERER")
        parsedUrl = urlparse(pageUrl)
        content_object_for_path = api.content.get(parsedUrl.path)

        if "date" in additionalInfo:
            fields.append(construct_field({'field_id': 'date', 'label': 'Date', 'field_type': 'date', 'value': datetime.now()}))
        if "time" in additionalInfo:
            fields.append(construct_field({'field_id': 'time', 'label': 'Time','field_type': 'time', 'value': datetime.now()}))
        if "currentUrl" in additionalInfo:
            fields.append(construct_field({'field_id': 'url', 'label': 'URL', 'value': parsedUrl.path}))
        if "title" in additionalInfo:
            if content_object_for_path:
                fields.append(construct_field({'field_id': 'current_page_title', 'label': 'Page title', 'value': content_object_for_path.title}))
            else:
                print("FAILED TO GET CONTENT OBJECT")

        return fields

    def format_fields(self):
        fields_data = []
        for submitted_field in self.form_data.get("data", []):
            # TODO: Review if fields submitted without a field_id should be included. Is breaking change if we remove it
            if submitted_field.get("field_id") is None:
                fields_data.append(submitted_field)
                continue
            # for field in self.block.get("subblocks", []):
            #     if field.get("id", field.get("field_id")) == submitted_field.get(
            #         "field_id"
            #     ):
            #         fields_data.append(
            #             {
            #                 **field,
            #                 **submitted_field,
            #                 "display_value_mapping": field.get("display_values"),
            #                 "custom_field_id": self.block.get(field["field_id"]),
            #             }
            #         )

            matching_field = None
            for field in self.block.get("subblocks", []):
                if field.get("id", field.get("field_id")) == submitted_field.get("field_id"):
                    matching_field = field
                    break

            if matching_field is None:
                continue

            validations_for_field = {}
            validation_ids_to_apply = matching_field.get("validations", [])
            for validation_and_setting_id, setting_value in matching_field.get(
                "validationSettings", {}
            ).items():
                split_validation_and_setting_ids = validation_and_setting_id.split("-")
                if len(split_validation_and_setting_ids) < 2:
                    continue
                validation_id, setting_id = split_validation_and_setting_ids
                if validation_id not in validation_ids_to_apply:
                    continue
                if validation_id not in validations_for_field:
                    validations_for_field[validation_id] = {}
                validations_for_field[validation_id][setting_id] = setting_value
            fields_data.append(
                {
                    **matching_field,
                    **submitted_field,
                    "id": submitted_field["field_id"],  # Ensure we always use the submitted field id
                    "display_value_mapping": matching_field.get("display_values"),
                    # The question's own custom id, else the block's id
                    # mapping (a key named by the question's id).
                    "custom_field_id": matching_field.get("custom_field_id")
                    or self.block.get(submitted_field["field_id"]),
                    # We're straying from how validations are serialized and deserialized here to make our lives easier.
                    #   Let's use a dictionary of {'validation_id': {'setting_id': 'setting_value'}} when working inside fields for simplicity.
                    "validations": validations_for_field,
                    # The question's own value, which the submitted one replaces
                    # above; a read-only answer must still be it.
                    "stored_value": matching_field.get("value", ""),
                }
            )
        return construct_fields(fields_data)
