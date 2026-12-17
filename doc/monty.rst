.. _monty:

Controlling flow access with code
=================================

RELATE supports writing flow start, session-access, and page-access rules using
`Pydantic Monty <https://github.com/pydantic/monty/>`__, a sandboxed subset of
Python. The list-based YAML rules remain available and do not need to be migrated.

Each code block must define one top-level function named ``rule`` with an
annotated argument and return type. Import the types and helpers from
``relate_rules``. RELATE checks the code against this typed API during content
validation and checks the result again when a rule runs. The function body does
not run during validation; module-level initialization does, without access to
live course or participant data. Put contextual logic inside ``rule``.

For example, this start rule lists existing sessions and allows students to start
another one:

.. code-block:: yaml

    rules:
        start:
            code: |
                from relate_rules import FlowSessionStartMode, FlowSessionStartRuleArgs

                def rule(args: FlowSessionStartRuleArgs) -> FlowSessionStartMode:
                    participant = args.participation
                    return FlowSessionStartMode(
                        may_start_new_session=(
                            participant is not None and "student" in participant.roles
                        ),
                        session_list_ids=[session.id for session in args.sessions],
                    )

For coded access rules, put separate blocks under ``rules.access.session`` and
``rules.access.page``. The former takes ``FlowSessionAccessRuleArgs`` and returns
``FlowSessionAccessMode``; the latter takes ``FlowPageAccessRuleArgs`` and returns
``FlowPageAccessMode``.

A rule runs in a fresh Monty session with resource limits and without access to
the host filesystem or network. Monty does not implement all of Python or its
standard library. There is no compiled-rule cache.

Sharing code between rules
--------------------------

Put shared Python code in the course repository. For example, a rule in
``flows/quiz.yml`` can use ``from exam_policy import can_start`` if
``exam_policy.py`` is at the course root. For a package, include an
``__init__.py`` and use an absolute import such as
``from policies.exam import can_start`` for ``policies/exam.py``. Use absolute
imports inside the modules too: Monty does not yet support relative imports from
repository packages. If a package re-exports a helper, use an explicit alias
such as ``from policies.exam import can_start as can_start`` so the type checker
sees it as public. Name modules distinctly from ``relate_rules`` and the Python
standard library.

RELATE reads modules from the same course revision as the rule, including when
previewing a revision. It type-checks imported module bodies during content
validation and uses their annotations to check calls from rules. Modules run
only inside Monty. The sandbox can import the referenced Python source files,
but cannot open them as ordinary files or read other repository files. Each
rule can import up to 32 repository modules totaling at most 512 KiB of UTF-8
source, including transitive imports.

Rule API (``relate_rules``)
---------------------------

The Python module paths below are for documentation only. In a rule, import
these names from ``relate_rules``. Only the result type for the current rule is
available as a constructor. Input records contain data, not Django model objects;
there is no course handle. Times supplied by RELATE are UTC datetimes. Expiration
modes use the strings ``"end"`` and ``"roll_over"``.

.. autoclass:: course.monty.data.Participation

.. autoclass:: course.monty.data.FlowSession

.. autoclass:: course.monty.data.FlowPageId

.. autoclass:: course.monty.data.FlowPageAttempt

.. autoclass:: course.monty.data.FlowSessionStartRuleArgs

.. autoclass:: course.content.FlowSessionStartMode

.. autoclass:: course.monty.data.FlowSessionAccessRuleArgs

.. autoclass:: course.utils.FlowSessionAccessMode

.. autoclass:: course.monty.data.FlowPageAccessRuleArgs

.. autoclass:: course.utils.FlowPageAccessMode

.. function:: parse_date_spec(datespec: str) -> datetime | None

    Parse a :ref:`date specification <datespec>` in the current course and return
    its time in UTC, or ``None`` if no date can be determined.

.. function:: has_prairietest_access(exam_uuid: str) -> bool

    Check PrairieTest access to the given exam for the current course and
    participant, at the time and IP address of the current request. Return
    ``False`` when the participant or IP address is unavailable.
