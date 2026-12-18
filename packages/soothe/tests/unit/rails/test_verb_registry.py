"""The catalog verb vocabulary and the executor's dispatch surface must agree.

`CE_RAIL_BUILTINS` (catalog validation) and the `RailBuiltinExecutor`
`_do_*` surface are two spellings of the same vocabulary; a verb accepted by
the catalog with no dispatch path would only fail at fire time
("unknown builtin"). This pins the two owners together: a verb added to one
without the other turns red here.
"""

from __future__ import annotations


def _executor_dispatch_verbs() -> frozenset[str]:
    from soothe.rails.builtins_exec import RailBuiltinExecutor

    handler_verbs = frozenset(
        name.removeprefix("_do_") for name in dir(RailBuiltinExecutor) if name.startswith("_do_")
    )
    # Step-variant handlers (`_do_<verb>_steps` / `_do_<verb>_step`) dispatch
    # the same catalog verbs in step-DAG mode.
    step_variants = frozenset(
        v.removesuffix("_steps") for v in handler_verbs if v.endswith("_steps")
    ) | frozenset(v.removesuffix("_step") for v in handler_verbs if v.endswith("_step"))
    return handler_verbs | step_variants


def test_every_catalog_builtin_has_a_dispatch_path() -> None:
    from soothe.rails.catalog import CE_RAIL_BUILTINS

    missing = CE_RAIL_BUILTINS - _executor_dispatch_verbs()
    assert not missing, f"catalog verbs without a dispatch path: {sorted(missing)}"


def test_every_executor_verb_is_catalog_known() -> None:
    """Goal-mode handlers with no catalog verb are unreachable through YAML `then:`.

    Step-variant handlers (`*_steps` / `*_step`) are dispatch implementations
    of catalog verbs in step-DAG mode, not independent vocabulary members.
    """
    from soothe.rails.catalog import CE_RAIL_BUILTINS

    verbs = {
        v for v in _executor_dispatch_verbs() if not v.endswith(("_steps", "_step"))
    }
    orphan = verbs - CE_RAIL_BUILTINS
    assert not orphan, f"handler verbs the catalog never accepts: {sorted(orphan)}"
