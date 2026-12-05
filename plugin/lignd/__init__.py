"""Lignd plugin: keep a voice agent inside the rules its business approved.

    from lignd import Lignd

    lignd = Lignd.from_file("acme.lignd.json")
    system_prompt += "\n\n" + lignd.instructions()
    llm.register_function("book_appointment", lignd.pipecat(book_appointment))
"""
from .bundle import LigndError, ManifestError, verify as verify_manifest
from .core import VERSION as __version__, Correction, Decision, Lignd

__all__ = ['Lignd', 'Decision', 'Correction', 'LigndError', 'ManifestError', 'verify_manifest', '__version__']
