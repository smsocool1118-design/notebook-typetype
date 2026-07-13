"""Surreal-commands package.

Command modules are imported explicitly by the worker and API entry points.
Keeping package import side-effect free avoids loading the full AI stack when a
single lightweight module is needed.
"""
