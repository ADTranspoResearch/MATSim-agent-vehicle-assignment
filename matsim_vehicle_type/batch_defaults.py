"""Dependency-free batch defaults shared by the CLI and execution engine."""

SCENARIOS = ("2020_REF", "2035_bau", "2035_acc_adopt", "2035_del_adopt", "2035_pol_align")
DEFAULT_SCENARIOS = SCENARIOS[1:]
DEFAULT_SEEDS = tuple(range(1, 11))
DEFAULT_OUTPUT = "output/batch_100_2035_10seeds_v3"
