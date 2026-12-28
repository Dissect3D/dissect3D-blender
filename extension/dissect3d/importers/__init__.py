# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python verification and format registry for Dissect3D saved result bundles."""

from .bundle import ArtifactSummary, VerifiedBundle, inspect_bundle, inspect_bundle_steps, remove_scratch
from .glb import GlbSummary, inspect_glb_steps
from .manifest import (
    PART_SET_FEATURE,
    RP_0_1_FEATURE,
    WHOLE_MESH_FEATURE,
    ImportIssue,
    IssueKind,
    Part,
    PartSet,
    decode_manifest,
)
from .obj import ObjSummary

__all__ = [
    "ArtifactSummary",
    "GlbSummary",
    "ImportIssue",
    "IssueKind",
    "ObjSummary",
    "PART_SET_FEATURE",
    "Part",
    "PartSet",
    "RP_0_1_FEATURE",
    "VerifiedBundle",
    "WHOLE_MESH_FEATURE",
    "decode_manifest",
    "inspect_bundle",
    "inspect_bundle_steps",
    "inspect_glb_steps",
    "remove_scratch",
]
