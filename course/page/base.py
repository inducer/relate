from __future__ import annotations


__copyright__ = "Copyright (C) 2014 Andreas Kloeckner"

__license__ = """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""
import builtins  # ruff:ignore[typing-only-standard-library-import]
from abc import ABC, abstractmethod
from dataclasses import dataclass
from inspect import isabstract
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Self,
    TypeAlias,
    Union,  # pyright: ignore[reportDeprecated]
    final,
)

import django.http
from annotated_types import Ge, Len
from django import forms
from django.conf import settings
from django.forms import ValidationError as FormValidationError
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, gettext_lazy as _, gettext_noop
from pydantic import (
    AllowInfNan,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    model_validator,
)
from pytools import memoize_method, not_none
from typing_extensions import override

from course.constants import MAX_EXTRA_CREDIT_FACTOR, FlowPermission
from course.validation import (
    DottedIdentifierStr,
    IdentifierStr,
    Markup,
    content_dataclass,
    get_validation_context,
)
from relate.utils import (
    StyledFormBase,
    StyledVerticalForm,
    is_authed,
    string_concat,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence, Set as AbstractSet

    from course.ai_grading import AIGradeResult
    from course.models import Course, FlowSession
    from course.repo import Repo, RevisionID_ish


PageData: TypeAlias = dict[str, Any]
AnswerData: TypeAlias = dict[str, Any] | None
GradeData: TypeAlias = dict[str, Any] | None


@dataclass(frozen=True)
class AIGradingSection:
    """A labeled piece of grading evidence, independent of any AI provider.

    *format* describes the raw *content*; it does not request rendering or
    fetching resources referenced by that content.
    """

    title: str
    content: str
    format: Literal["text", "markdown", "html", "python"]


@dataclass(frozen=True)
class AIGradingInput:
    """Evidence and instructions for suggesting a human-component grade.

    *rubric* and *instructions* are raw Markdown. *human_point_value* is the
    maximum for the human component, if known, not the combined page grade.
    Sections are an immutable, ordered tuple and may explicitly label missing
    evidence. Constructing this value does not contact an AI provider.
    """

    rubric: str
    human_point_value: float | None
    instructions: str
    sections: tuple[AIGradingSection, ...]


__doc__ = """
Stub Docs of Internals
======================

.. class:: Repo

    See ``course.repo.Repo``.

.. class:: Course

    See ``course.models.Course``.

.. class:: FlowSession

    See ``course.models.FlowSession``.

Page Interface
==============

.. autoclass:: PageContext
.. autoclass:: PageBehavior

.. autoclass:: AnswerFeedback

.. exception:: InvalidPageData

Base Classes For Pages
======================

.. autoclass:: PageBase
.. autoclass:: PageBaseWithTitle
.. autoclass:: PageBaseWithHumanTextFeedback
.. autoclass:: PageBaseWithCorrectAnswer

Automatic Feedback
==================

.. autofunction:: get_auto_feedback
"""


@dataclass
class PageContext:
    """
    .. attribute:: course
    .. attribute:: repo
    .. attribute:: commit_sha
    .. attribute:: flow_session

        May be None (e.g. for sandbox use)

    .. attribute:: page_uri
    .. attribute:: request

    Note that this is different from :class:`course.utils.FlowPageContext`,
    which is used internally by the flow views.
    """

    course: Course
    repo: Repo
    commit_sha: RevisionID_ish
    flow_session: FlowSession | None
    in_sandbox: bool = False
    page_uri: str | None = None
    request: django.http.HttpRequest | None = None


@final
class PageBehavior:
    """
    .. attribute:: show_correctness
    .. attribute:: show_answer
    .. attribute:: may_change_answer
    """

    def __init__(
            self,
            show_correctness: bool,
            show_answer: bool,
            may_change_answer: bool,
            ) -> None:

        self.show_correctness = show_correctness
        self.show_answer = show_answer
        self.may_change_answer = may_change_answer

    def __bool__(self):
        # This is for compatibility: page_behavior used to be a bool argument
        # 'answer_is_final'.
        return not self.may_change_answer

    __nonzero__ = __bool__


def markup_to_html(
        page_context: PageContext,
        text: str,
        use_jinja: bool = True,
        reverse_func: Callable[[str], str] | None = None,
        ) -> str:
    from course.content import markup_to_html as mth

    return mth(
            page_context.course,
            page_context.repo,
            page_context.commit_sha,
            text,
            use_jinja=use_jinja,
            reverse_func=reverse_func)


# {{{ answer feedback type

class InvalidFeedbackPointsError(ValueError):
    pass


def round_point_count_to_quarters(
        value: float, atol: float = 1e-5) -> float | int:
    """
    If 'value' is close to an int, a half or quarter, return the close value,
    otherwise return the original value.
    """

    if abs(value - int(value)) < atol:
        return int(value)

    import math
    actual_atol = atol * 4
    v = value * 4
    if abs(v - math.floor(v)) < actual_atol:
        v = math.floor(v)
    elif abs(v - math.ceil(v)) < actual_atol:
        v = math.ceil(v)
    else:
        return value

    return round(v / 4, 2)


def validate_point_count(
        correctness: float | None, atol: float = 1e-5
        ) -> (float | int | None):

    if correctness is None:
        return None

    if correctness < -atol or correctness > MAX_EXTRA_CREDIT_FACTOR + atol:
        raise InvalidFeedbackPointsError(
            _("'correctness' is invalid: expecting "
              "a value within [0, %(max_extra_credit_factor)s] or None, "
              "got %(invalid_value)s.")
            % {"max_extra_credit_factor": MAX_EXTRA_CREDIT_FACTOR,
               "invalid_value": correctness}
        )

    return round_point_count_to_quarters(correctness, atol)


def get_auto_feedback(correctness: float | None) -> str:

    correctness = validate_point_count(correctness)

    if correctness is None:
        return str(
            gettext_noop("No information on correctness of answer."))

    if correctness == 0:
        return str(gettext_noop("Your answer received no credit."))
    elif correctness == 1:
        return str(gettext_noop("Your answer received full credit."))
    elif correctness > 1:
        return str(
                string_concat(
                    gettext_noop(
                        "Your answer received extra credit."),
                    " (%.1f %%)")
                % (100*correctness))
    elif correctness > 0.5:
        return str(
                string_concat(
                    gettext_noop("Your answer received more than half credit."),
                    " (%.1f %%)")
                % (100*correctness))
    else:
        return str(
                string_concat(
                    gettext_noop("Your answer received some credit. "),
                    "(%.1f%%)")
                % (100*correctness))


@final
class AnswerFeedback:
    """
    .. attribute:: correctness

        A :class:`float` between 0 and 1 (inclusive),
        indicating the degree of correctness of the
        answer. May be *None*.

    .. attribute:: feedback

        Text (at least as a full sentence, or even multi-paragraph HTML)
        providing feedback to the student about the provided answer. Should not
        reveal the correct answer.

        May be None, in which case generic feedback
        is generated from :attr:`correctness`.

    .. attribute:: bulk_feedback
    """

    def __init__(self,
            correctness: float | None,
            feedback: str | None = None,
            bulk_feedback: str | None = None) -> None:
        correctness = validate_point_count(correctness)

        if feedback is None:
            feedback = get_auto_feedback(correctness)

        self.correctness = correctness
        self.feedback = feedback
        self.bulk_feedback = bulk_feedback

    def as_json(self) -> tuple[dict[str, Any], dict[str, Any]]:
        result = {
                "correctness": self.correctness,
                "feedback": self.feedback,
                }
        bulk_result = {
                "bulk_feedback": self.bulk_feedback,
                }

        return result, bulk_result

    @staticmethod
    def from_json(json: Any, bulk_json: Any) -> AnswerFeedback | None:

        if json is None:
            return json

        if bulk_json is not None:
            bulk_feedback = bulk_json.get("bulk_feedback")
        else:
            bulk_feedback = None

        return AnswerFeedback(
                correctness=json["correctness"],
                feedback=json["feedback"],
                bulk_feedback=bulk_feedback,
                )

    def percentage(self) -> float | None:

        if self.correctness is not None:
            return 100*self.correctness
        else:
            return None

# }}}


# {{{ abstract page base class

class InvalidPageData(RuntimeError):
    pass


@content_dataclass()
class PageAccessRules:
    """
    .. autoattribute:: add_permissions
    .. autoattribute:: remove_permissions
    """

    add_permissions: list[FlowPermission] = Field(default_factory=list)
    remove_permissions: Annotated[list[FlowPermission], Len(max_length=0)] = \
        Field(default_factory=list)

    @model_validator(mode="after")
    def limit_specified_rules(self) -> Self:
        if not set(self.add_permissions) <= {
                         FlowPermission.change_answer,
                         FlowPermission.see_correctness,
                         FlowPermission.send_email_about_flow_page,
                     }:
            raise ValueError(_("'add_permissions' may only contain "
                               "'change_answer', 'see_correctness', "
                               "'send_email_about_flow_page'"))

        return self


class PageBase(BaseModel, ABC):  # pyright: ignore[reportUnsafeMultipleInheritance]
    """The abstract interface of a flow page.

    .. attribute:: id

        The page identifier.

    .. automethod:: get_modified_permissions_for_page
    .. automethod:: initialize_page_data
    .. automethod:: page_title
    .. automethod:: body

    .. automethod:: expects_answer
    .. automethod:: is_answer_gradable
    .. automethod:: max_points

    .. rubric:: Student Input

    .. automethod:: answer_data
    .. automethod:: make_form
    .. automethod:: process_form_post
    .. automethod:: form_to_html

    .. rubric:: Grader Input

    .. automethod:: make_grading_form
    .. automethod:: post_grading_form
    .. automethod:: update_grade_data_from_grading_form_v2
    .. automethod:: grading_form_to_html

    .. rubric:: Grading/Feedback

    .. automethod:: grade
    .. automethod:: page_correct_answer
    .. automethod:: analytic_view_body
    .. automethod:: normalized_answer
    .. automethod:: normalized_bytes_answer
    """
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    id: DottedIdentifierStr
    type: IdentifierStr

    access_rules: PageAccessRules | None = None
    is_optional_page: bool = False

    # {{{ dispatch to subclasses

    # Source: https://github.com/pydantic/pydantic/issues/7366#issuecomment-1711827295
    _subclasses: ClassVar[dict[str, builtins.type[PageBase]]] = {}
    _discriminating_type_adapter: ClassVar[TypeAdapter[PageBase]]

    @model_validator(mode="wrap")
    @classmethod
    def dispatch_by_page_type(cls,
                value: Any,
                handler: ValidatorFunctionWrapHandler,
                info: ValidationInfo,
            ) -> PageBase:
        if cls is PageBase:
            return PageBase._discriminating_type_adapter.validate_python(
                    value, context=get_validation_context(info))
        return handler(value)

    @classmethod
    @override
    def __pydantic_init_subclass__(cls, **kwargs: object):
        if isabstract(cls):
            return

        subcls_name = cls.model_fields["type"].default
        if (not isinstance(subcls_name, str)
                or not cls.__qualname__.endswith(subcls_name)):
            raise TypeError(f"{cls.__qualname__} needs a default for 'type'")
        PageBase._subclasses[subcls_name] = cls

        # The following will create a new type adapter every time a new subclass
        # is created. Somewhat suboptimal, but there aren't very many.
        PageBase._discriminating_type_adapter = TypeAdapter(
            Annotated[Union[tuple(PageBase._subclasses.values())],    # type: ignore[arg-type]  # ruff:ignore[non-pep604-annotation-union]  # pyright: ignore[reportDeprecated, reportArgumentType, reportInvalidTypeArguments, reportInvalidTypeForm]
            Field(discriminator="type")])

        # emphasize that this should be fully defined at this point
        PageBase._discriminating_type_adapter.rebuild()

    # }}

    @model_validator(mode="after")
    def warn_about_deprecated_per_page_permissions(self, info: ValidationInfo) -> Self:
        vctx = get_validation_context(info).with_location(f"page '{self.id}'")
        if self.access_rules is not None and type(self):
            vctx.add_warning(gettext(
                    "per-page 'access_rules' are deprecated "
                    "and will stop having an effect in 2027. "
                    "Use Starlark code for rules instead."))

        return self

    def get_modified_permissions_for_page(
                self, permissions: AbstractSet[FlowPermission]
            ) -> AbstractSet[FlowPermission]:
        rw_permissions = set(permissions)

        if self.access_rules is not None:
            rw_permissions.update(self.access_rules.add_permissions)

        if self.access_rules is not None:
            rw_permissions.difference_update(self.access_rules.remove_permissions)

        return frozenset(rw_permissions)

    def make_page_data(self) -> PageData:
        return {}

    def initialize_page_data(self, page_context: PageContext) -> PageData:
        """Return (possibly randomly generated) data that is used to generate
        the content on this page. This is passed to methods below as the *page_data*
        argument. One possible use for this argument would be a random permutation
        of choices that is generated once (at flow setup) and then used whenever
        this page is shown.
        """
        data = self.make_page_data()
        if data:
            from warnings import warn
            warn(_("%s is using the make_page_data compatibility hook, which "
                 "is deprecated.") % type(self).__name__,
                 DeprecationWarning)

        return data

    @abstractmethod
    def page_title(self, page_context: PageContext, page_data: PageData) -> str:

        """Return the (non-HTML) title of this page."""

        ...

    def analytic_view_body(self, page_context: PageContext, page_data: PageData) -> str:

        """
        Return the (HTML) body of the page, which is shown in page analytic
        view."""

        return self.body(page_context, page_data)

    @abstractmethod
    def body(self, page_context: PageContext, page_data: PageData) -> str:

        """Return the (HTML) body of the page."""

        ...

    @abstractmethod
    def expects_answer(self) -> bool:

        """
        :return: a :class:`bool` indicating whether this page lets the
            user provide an answer of some type.
        """
        ...

    def is_answer_gradable(self) -> bool:
        """
        :return: a :class:`bool` indicating whether answers on this can
            have :meth:`grade` called on them.

        True by default.
        """
        return True

    @abstractmethod
    def max_points(self, page_data: Any) -> float:
        """
        :return: a :class:`int` or :class:`float` indicating how many points
            are achievable on this page.
        """
        ...

    # {{{ student input

    @abstractmethod
    def answer_data(self,
            page_context: PageContext,
            page_data: PageData,
            form: forms.Form,
            files_data: Any,
            ) -> AnswerData:
        """Return a JSON-persistable object reflecting the user's answer on the
        form. This will be passed to methods below as *answer_data*.
        """
        ...

    @abstractmethod
    def make_form(self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            page_behavior: PageBehavior,
            ) -> StyledFormBase:
        """
        :arg answer_data: value returned by :meth:`answer_data`.
             May be *None*.
        :arg page_behavior: an instance of :class:`PageBehavior`
        :return:
            a :class:`django.forms.Form` instance with *answer_data* prepopulated.
            If ``page_behavior.may_change_answer`` is *False*, the form should
            be read-only.
        """

        ...

    @abstractmethod
    def process_form_post(self,
            page_context: PageContext,
            page_data: PageData,
            post_data: Any,
            files_data: Any,
            page_behavior: PageBehavior,
            ) -> StyledFormBase:
        """Return a form with the POST response from *post_data* and *files_data*
        filled in.

        :arg page_behavior: an instance of :class:`PageBehavior`
        :return: a
            :class:`django.forms.Form` instance with *answer_data* prepopulated.
            If ``page_behavior.may_change_answer`` is *False*, the form should
            be read-only.
        """
        ...

    def form_to_html(self,
            request: django.http.HttpRequest,
            page_context: PageContext,
            form: StyledFormBase,
            answer_data: AnswerData,
            ):
        """Returns an HTML rendering of *form*."""

        from django.template import loader

        return loader.render_to_string(
                "course/crispy-form.html",
                context={"form": form},
                request=request)

    # }}}

    # {{{ grader input

    @abstractmethod
    def make_grading_form(self,
            page_context: PageContext,
            page_data: Any,
            grade_data: Any,
            ) -> StyledFormBase | None:
        """
        :arg grade_data: value returned by
            :meth:`update_grade_data_from_grading_form_v2`.  May be *None*.
        :return:
            a :class:`django.forms.Form` instance with *grade_data* prepopulated.
        """
        ...

    @abstractmethod
    def post_grading_form(self,
            page_context: PageContext,
            page_data: Any,
            grade_data: Any,
            post_data: Any,
            files_data: Any,
            ) -> StyledFormBase:
        """Return a form with the POST response from *post_data* and *files_data*
        filled in.

        :return: a
            :class:`django.forms.Form` instance with *grade_data* prepopulated.
        """
        ...

    def update_grade_data_from_grading_form_v2(self,
            request: django.http.HttpRequest,
            page_context: PageContext,
            page_data: Any,
            grade_data: Any,
            grading_form: Any,
            files_data: Any
            ):
        """Return an updated version of *grade_data*, which is a
        JSON-persistable object reflecting data on grading of this response.
        This will be passed to other methods as *grade_data*.
        """

        from warnings import warn
        warn(_("%s is using the update_grade_data_from_grading_form "
               "compatibility hook, which "
                "is deprecated.") % type(self).__name__,
                DeprecationWarning)

        return self.update_grade_data_from_grading_form(
                page_context, page_data, grade_data, grading_form, files_data)

    def update_grade_data_from_grading_form(self,
            page_context: PageContext,
            page_data: Any,
            grade_data: Any,
            grading_form: Any,
            files_data: Any
            ):

        return grade_data

    def grading_form_to_html(
            self,
            request: django.http.HttpRequest,
            page_context: PageContext,
            grading_form: Any,
            grade_data: Any
            ) -> str:
        """Returns an HTML rendering of *grading_form*."""

        # https://django-crispy-forms.readthedocs.io/en/latest/crispy_tag_forms.html#render-a-form-within-python-code
        from crispy_forms.utils import render_crispy_form
        from django.template.context_processors import csrf
        ctx: dict[str, object] = {}
        ctx.update(csrf(request))
        return render_crispy_form(grading_form, context=ctx)

    # }}}

    # {{{ grading/feedback

    @abstractmethod
    def grade(self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData | None,
            grade_data: GradeData | None,
            ) -> AnswerFeedback | None:
        """Grade the answer contained in *answer_data*.

        :arg answer_data: value returned by :meth:`answer_data`,
            or *None*, which means that no answer was supplied.
        :arg grade_data: value updated by
            :meth:`update_grade_data_from_grading_form_v2`
        :return: a :class:`AnswerFeedback` instanstance, or *None* if the
            grade is not yet available.
        """
        ...

    @abstractmethod
    def page_correct_answer(self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData | None,
            grade_data: GradeData | None,
            ) -> str | None:
        """The correct answer to this page's interaction, formatted as HTML,
        or *None*.
        """
        ...

    @abstractmethod
    def normalized_answer(self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            ) -> str | None:
        """An HTML-formatted answer to be used for summarization and
        display in analytics. By default, this is escaped when included
        in the output page, however it may use utilities such as
        :func:`~django.utils.safestring.mark_safe` to mark the output
        as safe and avoid escaping.
        """
        return None

    @abstractmethod
    def normalized_bytes_answer(self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            ) -> tuple[str, bytes] | None:
        """An answer to be used for batch download, given as a batch of bytes
        to be stuffed in a zip file.

        :returns: a tuple of ``(file_ext, data)`` where *file_ext* is a suggested
            file extension (including the leading period, if applicable).
            May also return *None*.

        One use case of this function is to work as input for a plagiarism
        checker.
        """
        return None

    # }}}

# }}}


# {{{ utility base classes

class PageBaseWithoutHumanGrading(PageBase, ABC):
    @override
    def make_grading_form(
                self,
                page_context: PageContext,
                page_data: PageData,
                grade_data: GradeData,
                ) -> StyledFormBase | None:
        return None

    @override
    def post_grading_form(
                self,
                page_context: PageContext,
                page_data: Any,
                grade_data: Any,
                post_data: Any,
                files_data: Any,
                ) -> StyledFormBase:
        raise NotImplementedError()


class PageBaseUngraded(PageBaseWithoutHumanGrading, ABC):
    @override
    def is_answer_gradable(self) -> bool:
        return False

    @override
    def max_points(self, page_data: PageData) -> float:
        """
        :return: a :class:`int` or :class:`float` indicating how many points
            are achievable on this page.
        """
        raise NotImplementedError()

    @override
    def grade(
            self,
            page_context: PageContext,
            page_data: Any,
            answer_data: Any,
            grade_data: Any,
            ) -> AnswerFeedback | None:
        return None

    @override
    def page_correct_answer(
                self,
                page_context: PageContext,
                page_data: Any,
                answer_data: Any,
                grade_data: Any,
                ) -> str | None:
        return None

    @override
    def normalized_answer(
            self,
            page_context: PageContext,
            page_data: Any,
            answer_data: Any
            ) -> str | None:
        return None

    @override
    def normalized_bytes_answer(
            self,
            page_context: PageContext,
            page_data: Any,
            answer_data: Any,
            ) -> tuple[str, bytes] | None:
        return None


class PageBaseWithTitle(PageBase, ABC):
    title: str | None = None

    @abstractmethod
    def body_attr_for_title(self) -> str:
        ...

    @model_validator(mode="after")
    def check_has_title(self) -> Self:
        title = self.title

        if title is not None:
            return self

        body_attr_name = self.body_attr_for_title()
        from course.content import extract_title_from_markup
        body = getattr(self, body_attr_name, None)
        if body is not None:
            if not isinstance(body, str):
                raise ValueError(_("attribute {attr_name} is expected "
                                   "to be a string").format(attr_name=body_attr_name))
            title = extract_title_from_markup(body)

        if title is None:
            raise ValueError(_("no title could be determined, "
                             "from either the 'title' "
                             "or the '{title_attr}'").format(
                                             title_attr=self.body_attr_for_title()))

        return self

    @model_validator(mode="after")
    def check_title_nonempty(self, info: ValidationInfo) -> Self:
        if not self._title():
            vctx = get_validation_context(info)
            vctx.add_warning(gettext("the rendered title is an empty string"))

        return self

    @memoize_method
    def _title(self):
        if self.title is not None:
            result = self.title
        else:

            body = getattr(self, self.body_attr_for_title(), None)
            assert isinstance(body, str)

            from course.content import extract_title_from_markup
            result = not_none(extract_title_from_markup(body))

        from django.utils.html import strip_tags
        from markdown import markdown
        return strip_tags(markdown(result))

    @override
    def page_title(self, page_context: PageContext, page_data: Any):
        return self._title()


class PageBaseWithValue(PageBase, ABC):
    value: Annotated[
        float,
        AllowInfNan(False),
        Ge(0)] | None = None

    @model_validator(mode="after")
    def check_optional_no_value(self) -> Self:
        if self.is_optional_page and self.value is not None:
            raise ValueError(_("may not specify value for optional pages"))
        return self

    @override
    def max_points(self, page_data: PageData) -> float:
        if self.is_optional_page:
            return 0
        if self.value is None:
            return 1
        else:
            return self.value

    @override
    def expects_answer(self) -> bool:
        return True

# }}}


# {{{ human text feedback page base

def create_default_point_scale(total_points: float) -> Sequence[float]:
    """
    Return a scale that has sensible intervals for assigning points.
    """
    if total_points <= 5:
        incr = 0.25
    elif total_points <= 10:
        incr = 0.5
    elif total_points <= 20:
        incr = 1
    else:
        incr = 5

    def as_int(x: float) -> float | int:
        return int(x) if int(x) == x else x

    points = [as_int(idx*incr) for idx in range(int(total_points/incr))]
    points.append(as_int(total_points))
    return points


class TextInputWithButtons(forms.TextInput):

    def __init__(self,
                 button_values: Sequence[float | int],
                 *args: Any,
                 **kwargs: Any
             ) -> None:
        self.button_values = button_values
        super().__init__(*args, **kwargs)

    def render(self, name, value, attrs=None, renderer=None):
        html = super().render(name, value, attrs,
                                                        renderer)
        from django.utils.html import escapejs, format_html, mark_safe
        id = attrs["id"]

        def make_feedback_func(feedback):
            return f"'$(\"#{id}\").val(\"{escapejs(feedback)}\")'"

        # Add buttons.
        buttons = [format_html(
                "<button class='btn btn-sm btn-outline-secondary me-1' "
                "type='button' onclick={func}>{val}</button>",
                func=mark_safe(make_feedback_func(button_value)),
                val=button_value) for button_value in self.button_values]

        # Add a clear button.
        buttons.append(format_html(
            "<button class='btn btn-sm btn-outline-danger' "
            "type='button' onclick={func}>Clear</button>",
            func=mark_safe(make_feedback_func(""))))

        return format_html("{html}<div class='lh-lg'>{button_row}</div>",
                           html=html, button_row=mark_safe("".join(buttons)))


class HumanTextFeedbackForm(StyledVerticalForm):
    def __init__(self,
                 point_value: float | None,
                 *args: Any,
                editor_interaction_mode: str | None = None,
                rubric: str | None = None
            ) -> None:
        super().__init__(*args)

        self.point_value = point_value

        self.fields["released"] = forms.BooleanField(
                initial=True, required=False,
                help_text=_("Whether the grade and feedback are to "
                "be shown to student."),
                label=_("Released"))

        self.fields["grade_percent"] = forms.FloatField(
                min_value=0,
                max_value=100 * MAX_EXTRA_CREDIT_FACTOR,
                help_text=_("Grade assigned, in percent"),
                required=False,

                # avoid unfortunate scroll wheel accidents reported by graders
                widget=TextInputWithButtons(
                    [0, 10, 20, 25, 30, 40, 50, 60, 70, 75, 80, 90, 100]),
                label=_("Grade percent"))

        if point_value is not None and point_value != 0:
            self.fields["grade_points"] = forms.FloatField(
                    min_value=0,
                    max_value=MAX_EXTRA_CREDIT_FACTOR*point_value,
                    help_text=_("Grade assigned, as points out of %.1f. "
                    "Fill out either this or 'grade percent'.")
                    % point_value,
                    required=False,

                    # avoid unfortunate scroll wheel accidents reported by graders
                    widget=TextInputWithButtons(
                        create_default_point_scale(point_value)),
                    label=_("Grade points"))

        from course.utils import JsLiteral, get_codemirror_widget
        cm_widget, cm_help_text = get_codemirror_widget(
                    language_mode="markdown",
                    interaction_mode=editor_interaction_mode,
                    line_wrapping=True,
                    additional_keys={
                        "Ctrl-;":
                        JsLiteral("rlUtils.goToNextPointsField"),
                        "Shift-Ctrl-;":
                        JsLiteral("rlUtils.goToPreviousPointsField"),
                        })
        self.fields["feedback_text"] = forms.CharField(
                widget=cm_widget,
                required=False,
                initial=rubric,
                help_text=mark_safe(
                    _("Feedback to be shown to student, using "
                    "<a href='http://documen.tician.de/"
                    "relate/content.html#relate-markup'>"
                    "RELATE-flavored Markdown</a>. "
                    "See RELATE documentation for automatic computation of point "
                    "count from <tt>[pts:N/N]</tt> and <tt>[pts:N]</tt>. "
                    "Use Ctrl-Semicolon/Ctrl-Shift-Semicolon "
                    "to move between <tt>[pts:]</tt> fields. ")
                    + cm_help_text),
                label=_("Feedback text (Ctrl+Shift+F)"))
        self.fields["rubric_text"] = forms.CharField(
                widget=forms.HiddenInput(attrs={"value": rubric}),
                initial=rubric,
                required=False)
        self.fields["notify"] = forms.BooleanField(
                initial=False, required=False,
                help_text=_("Checking this box and submitting the form "
                "will notify the participant "
                "with a generic message containing the feedback text"),
                label=_("Notify"))
        self.fields["may_reply"] = forms.BooleanField(
                initial=False, required=False,
                help_text=_("Allow recipient to reply to this email?"),
                label=_("May reply email to me"))
        self.fields["notes"] = forms.CharField(
                widget=forms.Textarea(),
                help_text=_("Internal notes, not shown to student"),
                required=False,
                label=_("Notes"))
        self.fields["notify_instructor"] = forms.BooleanField(
                initial=False, required=False,
                help_text=_("Checking this box and submitting the form "
                "will notify the instructor "
                "with a generic message containing the notes"),
                label=_("Notify instructor"))

    @override
    def clean(self) -> None:
        grade_percent = self.cleaned_data.get("grade_percent")
        grade_points = self.cleaned_data.get("grade_points")
        if (self.point_value is not None
                and grade_percent is not None
                and grade_points is not None):
            points_percent = 100*grade_points/self.point_value
            direct_percent = grade_percent

            if abs(points_percent - direct_percent) > 0.1:
                raise FormValidationError(
                        _("Grade (percent) and Grade (points) "
                        "disagree"))

        super().clean()

    def cleaned_percent(self) -> float | None:
        if self.point_value is None:
            return self.cleaned_data["grade_percent"]
        else:
            candidate_percentages: list[float] = []

            if self.cleaned_data["grade_percent"] is not None:
                candidate_percentages.append(self.cleaned_data["grade_percent"])

            if self.cleaned_data.get("grade_points") is not None:
                candidate_percentages.append(
                    100 * self.cleaned_data["grade_points"] / self.point_value)

            if not candidate_percentages:
                return None

            if len(candidate_percentages) == 2:
                if abs(candidate_percentages[1] - candidate_percentages[0]) > 0.1:
                    raise RuntimeError(_("Grade (percent) and Grade (points) "
                                         "disagree"))

            return max(candidate_percentages)


class HumanTextFeedbackGradeData(BaseModel):
    # Subclasses may store additional grading data alongside the human feedback.
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")

    released: bool
    grade_percent: float | None
    feedback_text: str
    notes: str


class PageBaseWithHumanTextFeedback(PageBase, ABC):
    """
    .. automethod:: human_feedback_point_value

    Supports automatic computation of point values from textual feedback.
    See :ref:`points-from-feedback`.
    """

    rubric: Markup
    grading_prompt: Markup | None = None

    def supports_ai_grading(self) -> bool:
        """Return whether this page explicitly supports AI grade suggestions."""
        return False

    def make_ai_grading_input(
            self,
            context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            grade_data: GradeData,
            *,
            previous_feedback: AnswerFeedback | None,
            ) -> AIGradingInput | None:
        """Build provider-independent evidence, or return *None* if unsupported.

        Implementations must not execute submissions or fetch external resources.
        *previous_feedback* is already available feedback, not a request to grade
        the submission again. This method does not persist anything.
        """
        return None

    def update_grade_data_from_ai_grading(
            self,
            context: PageContext,
            page_data: PageData,
            grade_data: GradeData,
            suggestion: AIGradeResult,
            ) -> GradeData:
        """Merge a suggestion into an unreleased human grade without side effects.

        Preserve page-specific data and internal notes. No grade is persisted,
        released, or emailed; the caller is responsible for review and saving.
        """
        ai_notes = _(
                "AI grading assessment\n"
                "Human review: %(human_review)s\n"
                "Confidence: %(confidence)s/100\n"
                "Confidence justification: %(justification)s") % {
                    "human_review": suggestion.human_review or _("Not requested"),
                    "confidence": f"{suggestion.confidence.score_percent:g}",
                    "justification": suggestion.confidence.justification,
                }
        existing_notes = (grade_data or {}).get("notes", "")
        return {
            **(grade_data or {}),
            "released": False,
            "grade_percent": suggestion.grade_percent,
            "feedback_text": suggestion.feedback_text,
            "notes": "\n\n".join(note for note in (existing_notes, ai_notes) if note),
        }

    @abstractmethod
    def human_feedback_point_value(self,
                page_context: PageContext,
                page_data: Any
            ) -> float | None:
        """Subclasses can override this to make the point value of the human
        feedback known, which will enable grade entry in points.
        """
        return None

    @override
    def make_grading_form(
            self,
            page_context: PageContext,
            page_data: PageData,
            grade_data: GradeData,
            ) -> StyledFormBase | None:
        human_feedback_point_value = self.human_feedback_point_value(
                page_context, page_data)

        editor_interaction_mode = get_editor_interaction_mode(page_context)
        if grade_data is not None:
            form_data = HumanTextFeedbackGradeData.model_validate(
                    grade_data).model_dump(
                        include=set(HumanTextFeedbackGradeData.model_fields))

            return HumanTextFeedbackForm(human_feedback_point_value, form_data,
                    editor_interaction_mode=editor_interaction_mode,
                    rubric=self.rubric)
        else:
            return HumanTextFeedbackForm(human_feedback_point_value,
                    editor_interaction_mode=editor_interaction_mode,
                    rubric=self.rubric)

    @override
    def post_grading_form(
            self,
            page_context: PageContext,
            page_data: PageData,
            grade_data: GradeData,
            post_data: Any,
            files_data: Any,
            ) -> StyledFormBase:
        human_feedback_point_value = self.human_feedback_point_value(
                page_context, page_data)
        editor_interaction_mode = get_editor_interaction_mode(page_context)
        return HumanTextFeedbackForm(
                human_feedback_point_value, post_data, files_data,
                editor_interaction_mode=editor_interaction_mode,
                rubric=self.rubric)

    @override
    def update_grade_data_from_grading_form_v2(
            self,
            request: django.http.HttpRequest,
            page_context: PageContext,
            page_data: PageData,
            grade_data: GradeData,
            grading_form: HumanTextFeedbackForm,
            files_data: Any
            ) -> GradeData:
        v_grade_data = HumanTextFeedbackGradeData.model_validate({
            **(grade_data or {}),
            "released": grading_form.cleaned_data["released"],
            "grade_percent": grading_form.cleaned_percent(),
            "feedback_text": grading_form.cleaned_data["feedback_text"],
            "notes": grading_form.cleaned_data["notes"],
        })

        if grading_form.cleaned_data["notify"] and page_context.flow_session:
            from course.utils import LanguageOverride
            with LanguageOverride(page_context.course):
                from course.utils import will_use_masked_profile_for_email
                from relate.utils import render_email_template

                assert is_authed(request.user)
                assert page_context.flow_session.participation is not None

                staff_email = [page_context.course.notify_email, request.user.email]
                message = render_email_template("course/grade-notify.txt", {
                    "page_title": self.page_title(page_context, page_data),
                    "course": page_context.course,
                    "participation": page_context.flow_session.participation,
                    "feedback_text": v_grade_data.feedback_text,
                    "flow_session": page_context.flow_session,
                    "review_uri": page_context.page_uri,
                    "use_masked_profile":
                        will_use_masked_profile_for_email(staff_email)
                    })

                from django.core.mail import EmailMessage
                msg = EmailMessage(
                        string_concat("[%(identifier)s:%(flow_id)s] ",
                            _("New notification"))
                        % {"identifier": page_context.course.identifier,
                            "flow_id": page_context.flow_session.flow_id},
                        message,
                        getattr(settings, "GRADER_FEEDBACK_EMAIL_FROM",
                                page_context.course.get_from_email()),
                        [page_context.flow_session.participation.user.email])
                msg.bcc = [page_context.course.notify_email]

                if grading_form.cleaned_data["may_reply"]:
                    msg.reply_to = [request.user.email]

                if hasattr(settings, "GRADER_FEEDBACK_EMAIL_FROM"):
                    from relate.utils import get_outbound_mail_connection
                    msg.connection = get_outbound_mail_connection("grader_feedback")
                msg.send()

        if (v_grade_data.notes
                and grading_form.cleaned_data["notify_instructor"]
                and page_context.flow_session):
            from course.utils import LanguageOverride
            with LanguageOverride(page_context.course):
                from course.utils import will_use_masked_profile_for_email
                from relate.utils import render_email_template

                assert is_authed(request.user)
                assert page_context.flow_session.user is not None

                staff_email = [page_context.course.notify_email, request.user.email]
                use_masked_profile = will_use_masked_profile_for_email(staff_email)
                if use_masked_profile:
                    username = (
                        page_context.flow_session.user.get_masked_profile())
                else:
                    username = (
                        page_context.flow_session.user.get_email_appellation())
                message = render_email_template(
                    "course/grade-internal-notes-notify.txt",
                    {
                        "page_title": self.page_title(page_context, page_data),
                        "username": username,
                        "course": page_context.course,
                        "participation": page_context.flow_session.participation,
                        "notes_text": v_grade_data.notes,
                        "flow_session": page_context.flow_session,
                        "review_uri": page_context.page_uri,
                        "sender": request.user,
                    })

                from django.core.mail import EmailMessage
                msg = EmailMessage(
                        string_concat("[%(identifier)s:%(flow_id)s] ",
                            _("Grading notes from %(ta)s"))
                        % {"identifier": page_context.course.identifier,
                           "flow_id": page_context.flow_session.flow_id,
                           "ta": request.user.get_full_name()
                           },
                        message,
                        getattr(settings, "GRADER_FEEDBACK_EMAIL_FROM",
                                page_context.course.get_from_email()),
                        [page_context.course.notify_email])
                msg.bcc = [request.user.email]
                msg.reply_to = [request.user.email]

                if hasattr(settings, "GRADER_FEEDBACK_EMAIL_FROM"):
                    from relate.utils import get_outbound_mail_connection
                    msg.connection = get_outbound_mail_connection("grader_feedback")
                msg.send()

        return v_grade_data.model_dump(mode="json")

    @override
    def grading_form_to_html(self, request, page_context, grading_form, grade_data):
        ctx = {
                "form": grading_form,
                "rubric": markup_to_html(page_context, self.rubric)
                }

        from django.template.loader import render_to_string
        return render_to_string(
                "course/human-feedback-form.html", ctx, request)

    @override
    def grade(
            self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            grade_data: GradeData,
            ) -> AnswerFeedback | None:
        """This method is appropriate if the grade consists *only* of the
        feedback provided by humans. If more complicated/combined feedback
        is desired, a subclass would likely override this.
        """

        if answer_data is None and grade_data is None:
            return AnswerFeedback(correctness=0,
                    feedback=gettext_noop("No answer provided."))

        if grade_data is None:
            return None

        v_grade_data = HumanTextFeedbackGradeData.model_validate(grade_data)
        if not v_grade_data.released:
            return None

        if (v_grade_data.grade_percent is not None
                or v_grade_data.feedback_text):
            if v_grade_data.grade_percent is not None:
                correctness = v_grade_data.grade_percent/100
                feedback_text = f"<p>{get_auto_feedback(correctness)}</p>"

            else:
                correctness = None
                feedback_text = ""

            if v_grade_data.feedback_text:
                feedback_text += (
                        string_concat(
                            "<p>",
                            _("The following feedback was provided"),
                            ":<p>")
                        + markup_to_html(
                            page_context, v_grade_data.feedback_text,
                            use_jinja=False))

            return AnswerFeedback(
                    correctness=correctness,
                    feedback=feedback_text)
        else:
            return None


class PageBaseWithCorrectAnswer(PageBase, ABC):
    correct_answer: Markup | None = None

    @override
    def page_correct_answer(
            self,
            page_context: PageContext,
            page_data: PageData,
            answer_data: AnswerData,
            grade_data: GradeData,
            ) -> str | None:
        if self.correct_answer is not None:
            return markup_to_html(page_context, self.correct_answer)
        else:
            return None

# }}}


def get_editor_interaction_mode(page_context: PageContext) -> str:
    if (page_context.request is not None
            and not page_context.request.user.is_anonymous):
        return page_context.request.user.editor_mode
    elif (page_context.flow_session is not None
            and page_context.flow_session.participation is not None):
        return page_context.flow_session.participation.user.editor_mode
    else:
        return "default"


# vim: foldmethod=marker
