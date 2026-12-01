"""The station's jobs: the journal, the planner, the child-process compiler and test grids.

Station only; the fetcher never imports this package. The contract is
``docs/superpowers/specs/contracts/jobs.md``. Import the submodules directly
(``laserstation.jobs.store`` and the others); this file imports none of them, so that the
journal can be used without the geometry and laser packages the others need.
"""
