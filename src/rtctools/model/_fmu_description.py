"""
The variables of an FMI 3.0 Model Exchange FMU, through CasADi's ``DaeBuilder``: attributes,
aliases, structure (states, outputs, fmi-ls-dae residuals), and the values of calculated
parameters and parameter-dependent nominals.
"""

import itertools
import os
from dataclasses import dataclass, field

import casadi as ca

_TYPES = {"Float64": float, "Float32": float, "Boolean": bool}


@dataclass
class FMUVariable:
    name: str
    type: str
    causality: str = "local"
    variability: str = "continuous"
    start: float | bool | int | None = None
    min: float = float("-inf")
    max: float = float("inf")
    nominal: float = 1.0
    aliases: list[str] = field(default_factory=list)
    #: For a state derivative: the name of the state
    derivative: str | None = None
    #: Attributes ("min", "max", "nominal", "start") whose value another FMU variable holds,
    #: a parameter, calculated parameter or constant (com.yacoda.fmi-ls-param-attr), by name
    attribute_variables: dict[str, str] = field(default_factory=dict)
    #: The FMU variable this is (an element of): an FMI 3 array variable is one variable per
    #: element here, named as pymoca names them, e.g. H[1] or A[1,2]
    variable: str = ""
    #: The row-major element of that FMU variable
    element: int = 0

    @property
    def python_type(self):
        return _TYPES.get(self.type, int)


class FMUDescription:
    """
    The variables of an FMI 3.0 FMU and its fmi-ls-dae residuals, as CasADi's ``DaeBuilder``
    reports them.
    """

    def __init__(self, fmu_path: str):
        self.fmu_path = fmu_path
        self.model_name = os.path.splitext(os.path.basename(os.path.normpath(fmu_path)))[0]
        dae = self.builder()
        self.provides_directional_derivatives = dae.provides_directional_derivatives()
        self.n_event_indicators = dae.nzero()
        #: The elements of each FMU variable: [name] for a scalar
        self.elements: dict[str, list[str]] = {n: _element_names(dae, n) for n in dae.all()}
        # The continuous states in the order of the FMU's state vector
        self.continuous_states = self.__expand(dae.x())
        derivative_of = {
            d: s for x in dae.x() for d, s in zip(self.elements[dae.der(x)], self.elements[x])
        }
        #: The algebraic variables and inputs of the DAE (for a plain ODE FMU: no algebraic ones)
        self.algebraics, self.inputs = self.__expand(dae.z()), self.__expand(dae.u())
        #: State of each state derivative
        self.derivative_of = derivative_of
        self.outputs = self.__expand(dae.y())

        self.variables: dict[str, FMUVariable] = {}
        for n in dae.all():
            type_ = dae.type(n)
            # FMI: a start value for initial="exact" or "approx", parameters, inputs, constants
            causality, variability = dae.causality(n), dae.variability(n)
            has_start = (
                dae.initial(n) in ("exact", "approx")
                or causality in ("parameter", "structuralParameter", "input")
                or variability == "constant"
            )
            start = list(dae.start(n)) if has_start else None
            attributes = {}
            if type_ in ("Float64", "Float32") and hasattr(dae, "attribute_expr"):
                for a in ("min", "max", "nominal", "start"):
                    symbols = ca.symvar(dae.attribute_expr(a, n))
                    if len(symbols) == 1:
                        attributes[a] = symbols[0].name()
            for k, element in enumerate(self.elements[n]):
                var = FMUVariable(
                    name=element,
                    type=type_,
                    causality=causality,
                    variability=variability,
                    aliases=list(dae.aliases(n)) if element == n else [],
                    derivative=derivative_of.get(element),
                    variable=n,
                    element=k,
                )
                if start is not None and k < len(start):
                    var.start = var.python_type(start[k])
                if type_ in ("Float64", "Float32"):
                    var.min, var.max, var.nominal = dae.min(n), dae.max(n), dae.nominal(n)
                    for a, holder in attributes.items():
                        # A scalar attribute variable holds the value of all elements
                        holders = self.elements[holder]
                        var.attribute_variables[a] = holders[k if len(holders) > 1 else 0]
                self.variables[element] = var

        # fmi-ls-dae residuals. Without them, the FMU is a plain ODE FMU (model_format="ode").
        self.dae_residuals = [r.name() for r in dae.outputs("alg")]
        self.initial_residuals = [r.name() for r in dae.outputs("ialg")]
        self.has_ls_dae_manifest = bool(self.dae_residuals)

    def __expand(self, names) -> list[str]:
        return [e for n in names for e in self.elements[n]]

    def fmu_variables(self, names) -> list[str]:
        """The FMU variables of elements, in order of first appearance."""
        return list(dict.fromkeys(self.variables[n].variable for n in names))

    def set(self, dae: ca.DaeBuilder, values: dict):
        """Set elements in a DaeBuilder; the other elements of an array keep their start."""
        for variable in self.fmu_variables(values):
            elements = self.elements[variable]
            if len(elements) == 1:
                dae.set(variable, self.variables[variable].python_type(values[variable]))
            else:
                vector = [values.get(e, self.variables[e].start) for e in elements]
                dae.set([variable], [float(x) for x in vector])

    def builder(self) -> ca.DaeBuilder:
        """A new CasADi ``DaeBuilder`` of the FMU."""
        return ca.DaeBuilder(self.model_name, self.fmu_path)

    def evaluate(self, names: list[str], parameters: dict | None = None) -> dict:
        """
        The values of the variables in ``names`` (e.g. calculated parameters, which have no start
        value), read by CasADi's ``DaeBuilder`` in Initialization Mode, with the given values of
        settable parameters (default: their start values).
        A variable whose value cannot be read (e.g. as the model equations fail at the start
        values), or that is an array, is left out.
        """
        dae = self.builder()
        self.set(dae, parameters or {})
        variables = self.fmu_variables(names)
        try:
            read = dict(zip(variables, dae.get(variables), strict=True)) if variables else {}
        except RuntimeError:
            # DaeBuilder.get fails as a whole if one variable cannot be read: one by one
            read = {}
            for v in variables:
                try:
                    read[v] = dae.get(v)
                except RuntimeError:
                    pass
        values = {}
        for n in names:
            var = self.variables[n]
            if var.variable in read:
                value = read[var.variable]
                value = value[var.element] if isinstance(value, list | tuple) else value
                values[n] = var.python_type(value)
        return values

    def state_nominals(self) -> dict:
        """
        The nominals of the continuous states that the FMU reports after initialization
        (fmi3GetNominalsOfContinuousStates, through CasADi's ``DaeBuilder``). Unlike the
        ``nominal`` attribute in modelDescription.xml, which must be a literal, these include
        nominals that depend on parameters (e.g. ``V(nominal = A)``, which OpenModelica leaves
        out of modelDescription.xml).
        """
        if not self.continuous_states:
            return {}
        dae = self.builder()
        nominals = dae.get_nominal(self.fmu_variables(self.continuous_states))
        return dict(zip(self.continuous_states, nominals, strict=True))


def _element_names(dae: ca.DaeBuilder, name: str) -> list[str]:
    """The names of the elements of an FMU variable, row-major, as pymoca names them."""
    if dae.numel(name) == 1:
        return [name]
    ranges = [range(1, extent + 1) for extent in dae.dimension(name)]
    return [f"{name}[{','.join(map(str, index))}]" for index in itertools.product(*ranges)]
