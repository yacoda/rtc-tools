from example_local_control_fmu import ExampleLocalControl
from steady_state_initialization_mixin import SteadyStateInitializationMixin
from step_size_parameter_mixin import StepSizeParameterMixin

from rtctools.optimization.collocated_integrated_optimization_problem import (
    CollocatedIntegratedOptimizationProblem,
)
from rtctools.optimization.csv_mixin import CSVMixin
from rtctools.optimization.fmu_mixin import FMUMixin
from rtctools.optimization.goal_programming_mixin import Goal, GoalProgrammingMixin
from rtctools.optimization.homotopy_mixin import HomotopyMixin
from rtctools.util import run_optimization_problem


class TargetLevelGoal(Goal):
    """Really Simple Target Level Goal"""

    def __init__(self, state, target_level):
        self.function_range = target_level - 5.0, target_level + 5.0
        self.function_nominal = target_level
        self.target_min = target_level
        self.target_max = target_level
        self.state = state

    def function(self, optimization_problem, ensemble_member):
        return optimization_problem.state(self.state)

    priority = 1


class ExampleOptimization(
    StepSizeParameterMixin,
    SteadyStateInitializationMixin,
    HomotopyMixin,
    GoalProgrammingMixin,
    CSVMixin,
    FMUMixin,
    CollocatedIntegratedOptimizationProblem,
):
    """Goal Programming Approach"""

    model_format = "dae"

    def constraints(self, ensemble_member):
        constraints = super().constraints(ensemble_member)
        times = self.times()

        # Steady state at t0: the dams pass the inflow. The dam flows are controls here, so
        # this belongs to the optimization problem rather than to the initial equations of
        # the model.
        for dam_q in ["Q_dam_upstream", "Q_dam_middle"]:
            constraints.append(
                (self.state_at(dam_q, times[0]) - self.state_at("Inflow_Q", times[0]), 0, 0)
            )
        return constraints

    def path_goals(self):
        # Add water level goals
        return [
            TargetLevelGoal("dam_upstream.HQUp.H", 20.0),
            TargetLevelGoal("dam_middle.HQUp.H", 15.0),
        ]

    def solver_options(self):
        options = super().solver_options()
        # IPOPT's default tol stops before the model routes agree (pymoca, Base Modelica, FMU)
        options.setdefault("ipopt", {})["tol"] = 1e-11
        return options


# Run
run_optimization_problem(ExampleOptimization)
run_optimization_problem(ExampleLocalControl)
