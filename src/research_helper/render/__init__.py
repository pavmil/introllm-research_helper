"""Report rendering: resolves claim IDs into citations and the bibliography; markers of unknown
or unverified claims are dropped (ADR-0003).
"""

from research_helper.render.report import RenderedReport, render_report

__all__ = ["RenderedReport", "render_report"]
