"""
The reader mixins, without the problem class around them; lacemodelica and Rumoca compared
with pymoca on the examples.

The integration tests are skipped without the tools: a CasADi whose DaeBuilder imports Base
Modelica (its lacemodelica plugin and ONNX import), or the Rumoca executable
(``RTCTOOLS_RUMOCA``, default ``rumoca``).
The Base Modelica files in ``data/base_modelica`` were flattened by OpenModelica from the examples
(``OMCallBack.exportBaseModelica`` with ``--baseModelica``).
"""

import importlib.metadata
import importlib.resources
import os
import shutil
from pathlib import Path

import casadi as ca
import numpy as np
import pytest

from rtctools.model import _pymoca_basemodelica, lacemodelica_reader_mixin, rumoca_reader_mixin

EXAMPLES = Path(__file__).parents[2] / "examples"
BASE_MODELICA = Path(__file__).parent / "data" / "base_modelica"
TOLERANCE = 1e-9


def compiler_options():
    """The defaults of ModelicaMixin.compiler_options, without the cache"""
    library_folders = [
        str(importlib.resources.files(ep.module).joinpath(ep.attr))
        for ep in importlib.metadata.entry_points(group="rtctools.libraries.modelica")
        if ep.name == "library_folder"
    ]
    return {
        "expand_vectors": True,
        "library_folders": library_folders,
        "eliminate_constant_assignments": True,
        "replace_constant_values": True,
        "replace_constant_expressions": True,
        "replace_parameter_expressions": True,
        "eliminable_variable_expression": r"(.*[.]|^)_\w+(\[[\d,]+\])?\Z",
        "expand_mx": True,
        "detect_aliases": True,
        "allow_derivative_aliases": False,
        "cache": False,
    }


def pymoca_model(folder, **options):
    import pymoca.backends.casadi.api

    options = {**compiler_options(), **options}
    return pymoca.backends.casadi.api.transfer_model(str(folder), "Example", options)


def pymoca_reads_base_modelica():
    from pymoca.backends.casadi._options import _get_default_options

    return _pymoca_basemodelica.UNQUOTE_OPTION in _get_default_options()


def stable_random(name, salt):
    """A number in (0.5, 1.5) that only depends on the name, so both models get the same"""
    h = 2166136261 + salt
    for c in name.encode():
        h = ((h ^ c) * 16777619) & 0xFFFFFFFF
    return 0.5 + h / 2**32


def _alias_group(model, name):
    """The members of the alias group of name, each with its sign relative to the group"""
    members = {
        m.lstrip("-"): -1 if m.startswith("-") else 1 for m in model.alias_relation.aliases(name)
    }
    members.setdefault(name, 1)
    return members


def input_aliases(model):
    """
    The residual rows that set an algebraic variable equal to an input, x = u or x = -u, and
    for each such variable its input and that sign. A state whose derivative no equation has
    counts as algebraic (variable_keys).

    Alias detection can merge such a variable into the input in one tool and keep it, with its
    equation, in the other: Rumoca folds the inflow of a channel into the inflow input once the
    flow array is split into its elements; pymoca keeps it, as an element of a state array.
    """
    if hasattr(model, "_input_aliases"):
        return model._input_aliases
    f = model.dae_residual_function
    rows, aliases = [], {}
    if model.inputs and f.size1_out(0):
        pattern = [ca.DM(f.sparsity_jac(i, 0), 1).full() != 0 for i in range(f.n_in())]
        used = pattern[2].any(axis=0)
        # the candidates: (argument, column) of the algebraic variables and the unused states
        candidates = {(3, c): v for c, v in enumerate(model.alg_states)}
        candidates.update({(1, c): v for c, v in enumerate(model.states) if not used[c]})
        count = sum(p.sum(axis=1) for p in pattern)
        args = [ca.DM(np.full(f.size_in(i), 0.5)) for i in range(f.n_in())]

        def value(row, place, column_u, x, u):
            point = [ca.DM(a) for a in args]
            point[place[0]][place[1]], point[4][column_u] = x, u
            return float(f(*point)[row])

        for row in np.flatnonzero(count == 2):
            places = [(i, c) for i in (1, 3) for c in np.flatnonzero(pattern[i][row])]
            columns_u = np.flatnonzero(pattern[4][row])
            if len(places) != 1 or len(columns_u) != 1 or places[0] not in candidates:
                continue
            place, column_u = places[0], columns_u[0]
            r0 = value(row, place, column_u, 0.0, 0.0)
            a = value(row, place, column_u, 1.0, 0.0) - r0
            b = value(row, place, column_u, 0.0, 1.0) - r0
            linear = all(
                abs(value(row, place, column_u, x, u) - (a * x + b * u)) < 1e-12
                for x, u in ((2.0, 3.0), (-1.0, 0.5))
            )
            if r0 == 0.0 and linear and a != 0.0 and abs(abs(b / a) - 1) < 1e-12:
                x = candidates[place].symbol.name()
                aliases[x] = (model.inputs[column_u].symbol.name(), -1 if b / a > 0 else 1)
                rows.append(row)
    model._input_aliases = (rows, aliases)
    return model._input_aliases


def alias_key(model, name):
    """
    Alias detection may keep another member of a group: the smallest name, and the sign. A group
    that an algebraic variable joins to an input (input_aliases) counts as one, from either side.
    """
    members = _alias_group(model, name)
    links = input_aliases(model)[1]
    changed = True
    while changed:
        changed = False
        for x, (u, c) in links.items():
            # x = c * u: join the group of whichever side is not in members yet
            for inside, outside, factor in ((x, u, c), (u, x, c)):
                if inside in members and outside not in members:
                    group = _alias_group(model, outside)
                    sign = members[inside] * factor * group[outside]
                    for other, t in group.items():
                        members.setdefault(other, t * sign)
                    changed = True
    key = min(members)
    return key, members[key] * members[name]


def keys(model, group):
    return sorted(alias_key(model, v.symbol.name())[0] for v in getattr(model, group))


def variable_keys(model):
    """
    The keys of the differential and of the algebraic variables.

    A state of which no equation has the derivative counts as algebraic: pymoca makes every
    element of an array a state, where OpenModelica and Rumoca only make those that are.
    """
    used = ca.DM(model.dae_residual_function.sparsity_jac(2, 0), 1).full().any(axis=0)
    differential = [v for v, u in zip(model.states, used, strict=True) if u]
    eliminated = input_aliases(model)[1]
    algebraic = [
        v
        for v in [v for v, u in zip(model.states, used, strict=True) if not u] + model.alg_states
        if v.symbol.name() not in eliminated
    ]
    return [
        sorted(alias_key(model, v.symbol.name())[0] for v in g) for g in (differential, algebraic)
    ]


def residuals(model, function, salt, drop=()):
    """The sorted absolute values of a residual at a random point, without the rows drop"""

    def point(group, prefix=""):
        values = []
        for v in getattr(model, group):
            key, sign = alias_key(model, v.symbol.name())
            values.append(sign * stable_random(prefix + key, salt))
        return ca.DM(values)

    args = [
        ca.DM(stable_random("time", salt)),
        point("states"),
        # A derivative goes by the key of its state
        point("states", "der:"),
        point("alg_states"),
        point("inputs"),
        ca.DM([float(ca.evalf(ca.MX(c.value))) for c in model.constants]),
        ca.DM([stable_random(p.symbol.name(), salt) for p in model.parameters]),
    ]
    return np.sort(np.abs(np.delete(np.array(function(*args)).ravel(), list(drop))))


def assert_same_model(reference, model):
    differential, algebraic = variable_keys(model)
    assert differential == variable_keys(reference)[0]
    assert algebraic == variable_keys(reference)[1]
    for group in ("inputs", "parameters"):
        assert keys(model, group) == keys(reference, group), group
    for function in ("dae_residual_function", "initial_residual_function"):
        f, g = getattr(reference, function), getattr(model, function)
        assert f.n_out() == g.n_out(), function
        if f.n_out() == 0:
            continue
        for salt in range(3):
            # the rows x = +-u of input_aliases are not compared: one model may have them
            drop = function == "dae_residual_function"
            x = residuals(reference, f, salt, input_aliases(reference)[0] if drop else ())
            y = residuals(model, g, salt, input_aliases(model)[0] if drop else ())
            assert x.shape == y.shape, function
            np.testing.assert_allclose(y, x, rtol=TOLERANCE, atol=TOLERANCE, err_msg=function)


# Without the tools


def _media_are_records():
    """Whether the installed rtc-tools-channel-flow declares its media as records"""
    import rtctools_channel_flow

    media = Path(rtctools_channel_flow.__file__).parent / "modelica/Deltares/ChannelFlow/Media"
    return "record FreshWater" in (media / "FreshWater.mo").read_text()


_TANK = """//! base 0.1.0
package 'Tank'
  model 'Tank'
    parameter Real 'tank.area' = 2.0;
    input Real 'q.in'(fixed = true);
    Real 'tank.h[1]'(start = 1.0, fixed = true);
    Real 'tank.h[2]';
  equation
    'tank.area' * der('tank.h[1]') = 'q.in';
    'tank.h[2]' = 2.0 * 'tank.h[1]';
  end 'Tank';
end 'Tank';
"""

requires_unquote = pytest.mark.skipif(
    not pymoca_reads_base_modelica(), reason="pymoca has no unquote_identifiers option"
)


@requires_unquote
def test_pymoca_basemodelica_names(tmp_path):
    """Quoted names become plain ones, the wrapped model is found, other files are not read"""
    (tmp_path / "Tank.bmo").write_text(_TANK)
    (tmp_path / "Other.bmo").write_text("this is not parsed")
    model = _pymoca_basemodelica._transfer_model(str(tmp_path), "Tank", {})
    assert [v.symbol.name() for v in model.states] == ["tank.h[1]"]
    assert [v.symbol.name() for v in model.alg_states] == ["tank.h[2]"]
    assert [v.symbol.name() for v in model.inputs] == ["q.in"]
    assert [p.symbol.name() for p in model.parameters] == ["tank.area"]
    assert model.parameters[0].value == 2.0


@requires_unquote
def test_pymoca_basemodelica_cache(tmp_path):
    """pymoca's cache holds the compiled model, until the .bmo file is newer than it"""
    bmo = tmp_path / "Tank.bmo"
    bmo.write_text(_TANK)
    options = {"cache": True}
    _pymoca_basemodelica._transfer_model(str(tmp_path), "Tank", options)
    cache = tmp_path / "Tank.pymoca_cache"
    assert cache.is_file()
    model = _pymoca_basemodelica._transfer_model(str(tmp_path), "Tank", options)
    assert type(model).__name__ == "CachedModel"
    assert model.parameters[0].value == 2.0

    bmo.write_text(_TANK.replace("= 2.0;", "= 3.0;"))
    os.utime(bmo, (cache.stat().st_mtime + 10,) * 2)
    model = _pymoca_basemodelica._transfer_model(str(tmp_path), "Tank", options)
    assert type(model).__name__ != "CachedModel"
    assert model.parameters[0].value == 3.0


@requires_unquote
def test_pymoca_basemodelica_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="Example.bmo"):
        _pymoca_basemodelica._transfer_model(str(tmp_path), "Example", {})


def test_lacemodelica_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="Example.bmo"):
        lacemodelica_reader_mixin._transfer_model(str(tmp_path), "Example", {})


def _lacemodelica_supported():
    try:
        lacemodelica_reader_mixin._check_casadi()
    except ImportError:
        return False
    return True


@pytest.mark.parametrize("missing", ["plugin", "onnx", "daebuilder"])
def test_lacemodelica_casadi_without_support(tmp_path, monkeypatch, missing):
    """A clear error for a CasADi without the lacemodelica plugin, ONNX import or .bmo import"""
    (tmp_path / "Example.bmo").write_text("")
    if missing == "plugin":
        monkeypatch.setattr(ca, "has_modelicaparser", lambda name: False)
    elif missing == "onnx":
        monkeypatch.setattr(ca, "has_graphmodel", lambda name: False)
    else:
        monkeypatch.delattr(ca.DaeBuilder, "delayed", raising=False)
    with pytest.raises(ImportError, match="CasADi with its lacemodelica plugin"):
        lacemodelica_reader_mixin._transfer_model(str(tmp_path), "Example", {})


def test_rumoca_missing_executable(monkeypatch, tmp_path):
    monkeypatch.setenv("RTCTOOLS_RUMOCA", str(tmp_path / "rumoca"))
    with pytest.raises(FileNotFoundError, match="set RTCTOOLS_RUMOCA"):
        rumoca_reader_mixin._transfer_model(str(EXAMPLES / "basic" / "model"), "Example", {})


def test_rumoca_missing_model(tmp_path):
    with pytest.raises(FileNotFoundError, match="No model Example"):
        rumoca_reader_mixin._transfer_model(str(tmp_path), "Example", {})


# With the tools


@pytest.mark.skipif(
    not _lacemodelica_supported(), reason="CasADi cannot import Base Modelica (lacemodelica)"
)
@pytest.mark.parametrize("example", ["basic", "channel_pulse"])
def test_lacemodelica_as_pymoca(example):
    folder = BASE_MODELICA / example
    model = lacemodelica_reader_mixin._transfer_model(str(folder), "Example", compiler_options())
    if pymoca_reads_base_modelica():
        # The same Base Modelica file, so that only the frontend differs
        reference = _pymoca_basemodelica._transfer_model(str(folder), "Example", compiler_options())
    elif example == "basic":
        reference = pymoca_model(EXAMPLES / example / "model")
    else:
        pytest.skip("OpenModelica flattens this example otherwise than pymoca does")
    assert_same_model(reference, model)


@pytest.mark.skipif(
    shutil.which(os.environ.get("RTCTOOLS_RUMOCA", "rumoca")) is None, reason="Rumoca not found"
)
@pytest.mark.parametrize(
    "example",
    [
        "basic",
        pytest.param(
            "channel_pulse",
            marks=pytest.mark.xfail(
                _media_are_records(),
                raises=RuntimeError,
                strict=True,
                reason="Rumoca rejects rtc-tools-channel-flow: a package extends a record "
                "(Deltares/rtc-tools-channel-flow#43)",
            ),
        ),
    ],
)
def test_rumoca_as_pymoca(example):
    folder = EXAMPLES / example / "model"
    model = rumoca_reader_mixin._transfer_model(str(folder), "Example", compiler_options())
    assert_same_model(pymoca_model(folder), model)
