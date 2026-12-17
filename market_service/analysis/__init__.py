"""Composable market analyses.

Pure analysis modules consumed by ``analysis_worker/*_worker.py`` and
``calculations.composition``. The legacy eager re-export
(``from .market import analyze, render``) was removed with the standalone
analyzer: importing any analysis worker no longer drags in the retired
pull-path ``analysis.market`` → ``analysis.macro`` → ``clients.cryptoquant``
chain. Import the concrete analysis module you need.
"""
