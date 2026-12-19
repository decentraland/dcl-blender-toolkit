import math
import re

import bpy

from ..rules import manifest
from .emote_utils import (
    action_matches_armature,
    apply_action_assignments,
    collect_armature_geometry,
    find_avatar_armature,
    find_prop_armatures,
    get_active_action,
    get_deform_pose_bones,
    keyframe_exists,
    mute_armature_nla_strips,
    pair_prop_actions,
    pose_bone_world_location,
    prepare_view_layer_for_export,
    restore_action_assignments,
    restore_nla_mutes,
    restore_view_layer_state,
    rotation_data_path,
)


def hips_marker(pose_bones, hips_pattern, deform_bones=()):
    """The bone standing for the avatar's root motion, chosen as the rule book chooses the exported node: Avatar_Hips,
    then a deform bone matching the hips pattern (only deform bones are exported), then the upper-body control.
    None when the rig has no such bone."""
    exact = pose_bones.get("Avatar_Hips")
    if exact:
        return exact
    for bone in deform_bones:
        if re.search(hips_pattern, bone.name, re.IGNORECASE):
            return bone
    return pose_bones.get("CTRL_Avatar_UpperBody")


def root_motion_findings(max_horizontal, max_vertical, root_motion, strict_mode):
    """(message, is_error) per root-motion finding, in the rule book's bands: horizontal from the area's centre axis."""
    approx = "(approximate: measured on the rig's hips bone, the Builder measures the exported hips track)"
    horizontal_warn = root_motion["horizontalWarnMeters"]
    horizontal_limit = root_motion["horizontalErrorMeters"]
    vertical_warn = root_motion["verticalWarnMeters"]
    vertical_limit = root_motion["verticalErrorMeters"]
    findings = []
    if max_horizontal > horizontal_limit:
        findings.append(
            (
                f"Hips get ~{max_horizontal:.2f}m from the centre of the animation area; emotes must stay within "
                f"{horizontal_warn:g}m of it, and up to {horizontal_limit:g}m is accepted with a warning {approx}.",
                strict_mode,
            )
        )
    elif max_horizontal > horizontal_warn:
        findings.append(
            (
                f"Hips get ~{max_horizontal:.2f}m from the centre of the animation area; emotes should stay within "
                f"{horizontal_warn:g}m of it. Up to {horizontal_limit:g}m is accepted when the motion has a reason, "
                f"a curator decides {approx}.",
                False,
            )
        )
    if max_vertical > vertical_limit:
        findings.append(
            (
                f"Vertical displacement reaches ~{max_vertical:.2f}m; the limit is {vertical_limit:g}m {approx}.",
                strict_mode,
            )
        )
    elif max_vertical > vertical_warn:
        findings.append(
            (
                f"Vertical displacement reaches ~{max_vertical:.2f}m; more than {vertical_warn:g}m reads as leaving "
                f"the ground {approx}.",
                False,
            )
        )
    return findings


def prop_area_findings(reach, height, prop_area, strict_mode):
    """(message, is_error) per prop-area finding: past a limit by up to warningMarginMeters warns, beyond it the Builder
    rejects. reach is the furthest a visible prop vertex gets from the centre along either horizontal axis."""
    approx = "(approximate: measured on the Blender scene, the Builder plays the exported clips)"
    margin = prop_area["warningMarginMeters"]
    findings = []
    for measured, limit, what, fix in (
        (reach, prop_area["widthMeters"] / 2, "gets ~{:.2f}m from the centre of", "Move it closer or scale it down."),
        (height, prop_area["heightMeters"], "reaches ~{:.2f}m high in", "Lower it or scale it down."),
    ):
        # The rule book compares to the millimetre.
        if measured is None or round(measured, 3) <= limit:
            continue
        tolerated = round(limit + margin, 3)
        within = round(measured, 3) <= tolerated
        verdict = "accepted with a warning" if within else "rejected"
        findings.append(
            (
                f"A prop {what.format(measured)} the animation area, a {prop_area['widthMeters']:g}m cube centred on "
                f"the avatar: props must stay within {limit:g}m during the whole emote, up to {tolerated:g}m is "
                f"accepted with a warning, so this is {verdict} {approx}. {fix}",
                not within and strict_mode,
            )
        )
    return findings


class PropAreaMeter:
    """The box every visible prop vertex stays in over the frames it is fed, measured on what the GLB carries: the mesh
    as saved (no other modifiers, no shape keys) skinned by its armature. A part drawn smaller than min_visible (a prop
    parked at scale 0 until it appears) is left out, as in the rule book."""

    def __init__(self, meshes, min_visible):
        import numpy

        self.np = numpy
        self.min_visible = min_visible
        self.parts = [part for part in (self._prepare(obj) for obj in meshes) if part]
        self.low = numpy.full(3, numpy.inf)
        self.high = numpy.full(3, -numpy.inf)

    def _prepare(self, obj):
        np = self.np
        mesh = obj.data
        count = len(mesh.vertices)
        if not count:
            return None
        rest = np.empty(count * 3)
        mesh.vertices.foreach_get("co", rest)
        rest = rest.reshape(count, 3)
        whole = self._extent(rest)
        # The GLB carries the skin even when the modifier is hidden in the viewport.
        rig = next(
            (
                modifier.object
                for modifier in obj.modifiers
                if modifier.type == "ARMATURE" and modifier.object and modifier.object.type == "ARMATURE"
            ),
            None,
        )
        unskinned = {"object": obj, "rest": rest, "rig": None, "bones": [], "extents": [whole], "weights": None}
        deform = [bone.name for bone in rig.data.bones if bone.use_deform] if rig else []
        if not deform:
            return unskinned
        column = {name: index for index, name in enumerate(deform)}
        groups = {index: column.get(group.name) for index, group in enumerate(obj.vertex_groups)}
        weights = np.zeros((count, len(deform)))
        for vertex in mesh.vertices:
            for element in vertex.groups:
                bone = groups.get(element.group)
                if bone is not None and element.weight > 0:
                    weights[vertex.index, bone] += element.weight
        # With no weight at all the exporter writes no skin, so the mesh stays where its object is.
        if not weights.any():
            return unskinned
        # Like the rule book, a vertex no bone holds in a skinned mesh follows the skin's first joint.
        weights[weights.sum(axis=1) == 0, 0] = 1.0
        weights /= weights.sum(axis=1, keepdims=True)
        used = np.flatnonzero(weights.any(axis=0))
        weights = weights[:, used]
        extents = []
        for index in range(len(used)):
            own = self._extent(rest[weights[:, index] > 0])
            # A bone holding a single vertex spans nothing, so its own size would always read as hidden.
            extents.append(own if own >= self.min_visible else whole)
        bones = [deform[index] for index in used]
        return {"object": obj, "rest": rest, "rig": rig, "bones": bones, "extents": extents, "weights": weights}

    def _extent(self, points):
        if len(points) == 0:
            return 0.0
        return float((points.max(axis=0) - points.min(axis=0)).max())

    def add_frame(self):
        np = self.np
        for part in self.parts:
            world = part["object"].matrix_world
            rig = part["rig"]
            if rig is None:
                matrices = [world]
            else:
                # inverted_safe: a rig scaled to 0 to hide the prop is singular.
                to_mesh = rig.matrix_world.inverted_safe() @ world
                matrices = [
                    rig.matrix_world
                    @ rig.pose.bones[name].matrix
                    @ rig.data.bones[name].matrix_local.inverted_safe()
                    @ to_mesh
                    for name in part["bones"]
                ]
            stack = np.array([np.array(matrix) for matrix in matrices])
            scales = np.linalg.norm(stack[:, :3, :3], axis=1).max(axis=1)
            visible = scales * np.array(part["extents"]) > self.min_visible
            moved = np.einsum("bij,nj->bni", stack[:, :3, :3], part["rest"]) + stack[:, None, :3, 3]
            if part["weights"] is None:
                points = moved[0] if visible[0] else moved[0][:0]
            else:
                weights = part["weights"]
                points = np.einsum("nb,bni->ni", weights, moved)[((weights > 0) & visible).any(axis=1)]
            if len(points):
                self.low = np.minimum(self.low, points.min(axis=0))
                self.high = np.maximum(self.high, points.max(axis=0))

    def bounds(self):
        """(reach, height) in metres, or None when no prop vertex was ever visible. Blender is Z-up."""
        if not self.np.isfinite(self.low[0]):
            return None
        reach = max(-self.low[0], self.high[0], -self.low[1], self.high[1])
        return float(reach), float(self.high[2])


def _missing_boundary_channels(action, pose_bones, start_frame, end_frame):
    """Return "bone:channel" entries lacking a key on the first or last emote frame."""
    missing = []
    for pose_bone in pose_bones:
        base = f'pose.bones["{pose_bone.name}"]'
        channels = [f"{base}.location", f"{base}.{rotation_data_path(pose_bone)}", f"{base}.scale"]

        for channel in channels:
            if not keyframe_exists(action, channel, start_frame) or not keyframe_exists(action, channel, end_frame):
                missing.append(f"{pose_bone.name}:{channel.split('.')[-1]}")
    return missing


def run_emote_validation(context):
    """
    Validate current emote configuration.
    Returns: dict(errors=[], warnings=[], info=[], metrics={...}, armature=obj_or_none)
    """
    props = context.scene.dcl_tools
    strict_mode = bool(props.emote_strict_validation)
    start_frame = int(props.emote_start_frame)
    end_frame = int(props.emote_end_frame)
    limits = manifest()["emote"]
    expected_fps = limits["expectedFps"]
    fps_tolerance = limits["fpsTolerance"]
    max_seconds = limits["maxDurationSeconds"]
    root_motion = limits["rootMotion"]
    prop_area = limits["propArea"]

    result = {
        "errors": [],
        "warnings": [],
        "info": [],
        "metrics": {},
        "armature": None,
        "prop_armatures": [],
    }

    def push(message, is_error=False):
        if is_error:
            result["errors"].append(message)
        else:
            result["warnings"].append(message)

    # FPS and timeline constraints. The glTF exporter converts frames with fps * fps_base, so measure the same way.
    render = context.scene.render
    fps = render.fps * render.fps_base
    result["metrics"]["fps"] = round(fps, 3)
    # The rule book infers fps from the spacing of the exported keys, and the export samples every N frames.
    sampling_rate = max(int(props.emote_sampling_rate), 1)
    exported_fps = fps / sampling_rate
    result["metrics"]["exported_fps"] = round(exported_fps, 3)
    if abs(exported_fps - expected_fps) > fps_tolerance:
        sampled = f" ({fps:g}fps scene sampled every {sampling_rate} frames)" if sampling_rate > 1 else ""
        push(
            f"Exported framerate reads as {exported_fps:g}fps{sampled}; "
            f"Decentraland emotes are expected at {expected_fps}fps (±{fps_tolerance})."
        )

    if end_frame <= start_frame:
        push("End frame must be greater than start frame.", is_error=True)
        return result

    length_frames = end_frame - start_frame + 1
    result["metrics"]["frame_length"] = length_frames
    # The rule book measures the last keyframe time; the exporter keeps absolute frame times (no slide to zero).
    duration_seconds = end_frame / max(fps, 1e-6)
    result["metrics"]["duration_s"] = round(duration_seconds, 2)
    if duration_seconds > max_seconds:
        push(
            f"Last key sits at {duration_seconds:.2f}s (frame {end_frame} at {fps:g}fps); "
            f"max is {max_seconds}s, so the end frame must be {int(max_seconds * fps)} or lower.",
            is_error=True,
        )

    # Armature/action constraints.
    armature = find_avatar_armature(context)
    result["armature"] = armature
    if not armature:
        push("No armature found. Import/select DCL rig before validating.", is_error=True)
        return result

    if not armature.animation_data or not armature.animation_data.action:
        push("Target armature has no active action.", is_error=True)
        return result

    action = armature.animation_data.action
    result["metrics"]["active_action"] = action.name

    # Multiple armature actions are fine - the export only carries the active
    # one - so their count is informational.
    arm_bone_names = {pb.name for pb in armature.pose.bones}
    armature_actions = [a for a in bpy.data.actions if action_matches_armature(a, arm_bone_names)]
    result["metrics"]["armature_action_count"] = len(armature_actions)

    # Boundary keyframes for deform bones.
    deform_bones = get_deform_pose_bones(armature)
    missing_boundary = _missing_boundary_channels(action, deform_bones, start_frame, end_frame)

    result["metrics"]["deform_bone_count"] = len(deform_bones)
    if missing_boundary:
        push(
            f"Missing first/last-frame keys on {len(missing_boundary)} bone channels. "
            "Set first and last frame keys on deform channels to prevent emote overrides.",
            is_error=strict_mode,
        )

    # Prop rigs: geometry and animation live on their own armature, so they need
    # the same checks as the avatar rig. Only rigs whose action pairs with the
    # avatar's active action ('X_Avatar' / 'X_Prop') are exported.
    all_prop_armatures = find_prop_armatures(context, armature)
    prop_armatures, action_assignments = pair_prop_actions(armature, all_prop_armatures, bpy.data.actions)
    assigned_actions = {rig.name: assigned for rig, assigned, _previous in action_assignments}
    result["prop_armatures"] = prop_armatures
    result["metrics"]["prop_armature_count"] = len(prop_armatures)
    result["metrics"]["prop_armatures_skipped"] = len(all_prop_armatures) - len(prop_armatures)

    for skipped_rig in all_prop_armatures:
        if skipped_rig not in prop_armatures:
            push(
                f"Prop rig '{skipped_rig.name}' will not be exported: no action pairs with "
                f"'{action.name}'. Name the prop action after the avatar action "
                "('X_Avatar' pairs with 'X_Prop') or assign it as the rig's active action.",
            )

    if len(prop_armatures) > 1:
        push("Multiple prop rigs pair with this emote; Decentraland emotes support a single prop rig.")

    prop_object_total = 0
    prop_meshes = []
    for prop_armature in prop_armatures:
        geometry = [obj for obj in collect_armature_geometry(context, prop_armature) if obj.type == "MESH"]
        prop_object_total += len(geometry)
        prop_meshes.extend(geometry)
        if not geometry:
            push(
                f"Prop rig '{prop_armature.name}' has no mesh geometry; the prop will be invisible in-world.",
            )

        prop_action = assigned_actions.get(prop_armature.name) or get_active_action(prop_armature)
        if not prop_action:
            push(f"Prop rig '{prop_armature.name}' has no action.", is_error=True)
            continue

        if not prop_action.name.endswith("_Prop"):
            push(
                f"Prop action '{prop_action.name}' should end in '_Prop' "
                "(avatar action should end in '_Avatar') so Decentraland can tell the two clips apart.",
            )

        prop_missing = _missing_boundary_channels(
            prop_action, get_deform_pose_bones(prop_armature), start_frame, end_frame
        )
        if prop_missing:
            push(
                f"Prop rig '{prop_armature.name}' is missing first/last-frame keys on "
                f"{len(prop_missing)} bone channels.",
                is_error=strict_mode,
            )

    result["metrics"]["prop_object_count"] = prop_object_total

    if prop_armatures and not action.name.endswith("_Avatar"):
        push(
            f"Avatar action '{action.name}' should end in '_Avatar' when the emote carries a prop.",
        )

    prop_meter = None
    prop_vertices = sum(len(obj.data.vertices) for obj in prop_meshes)
    if prop_vertices > prop_area["maxVertices"]:
        push(
            f"The props have {prop_vertices} vertices, too many for the Builder to check where they go, so it rejects "
            f"the emote. Simplify them to the limit for props, {limits['propMaxTriangles']} triangles (approximate: "
            "counted on the Blender mesh, the GLB usually has more because vertices split on UV seams and sharp edges).",
            is_error=strict_mode,
        )
    elif prop_vertices:
        prop_meter = PropAreaMeter(prop_meshes, prop_area["minVisibleMeters"])

    # Approximate root motion, measured on a hips-like bone rather than the exported hips track.
    marker = hips_marker(armature.pose.bones, root_motion["hipsPattern"], deform_bones)
    original_frame = context.scene.frame_current
    max_horizontal = 0.0
    max_vertical = 0.0

    if marker is None:
        # The armature's own origin rarely moves, so reading it would pass every emote without measuring anything.
        # The rule book skips root motion when the file has no hips track too, so this is a note, not a warning.
        result["info"].append("No hips bone found on the avatar rig, so root motion was not checked.")

    if marker is not None or prop_meter is not None:
        reference = None
        nla_mute_cache = []
        view_layer_undo = []
        hidden_props = []
        try:
            # Play what the export plays: each prop rig's paired action, with parked NLA strips muted.
            apply_action_assignments(action_assignments)
            nla_mute_cache = mute_armature_nla_strips([armature, *prop_armatures])
            if prop_meter is not None:
                # An excluded or viewport-disabled object has no up-to-date pose, and the export makes it available.
                view_layer_undo = prepare_view_layer_for_export(context.view_layer, [*prop_armatures, *prop_meshes])
                for obj in (*prop_armatures, *prop_meshes):
                    if obj.hide_viewport:
                        obj.hide_viewport = False
                        hidden_props.append(obj)
                context.view_layer.update()
            for frame in range(start_frame, end_frame + 1):
                context.scene.frame_set(frame)
                if prop_meter is not None:
                    prop_meter.add_frame()
                if marker is None:
                    continue
                position = pose_bone_world_location(armature, marker)
                if reference is None:
                    reference = position.copy()
                # Blender is Z-up: the rule book's distance from the vertical axis through the origin is hypot(x, y).
                max_horizontal = max(max_horizontal, math.hypot(position.x, position.y))
                max_vertical = max(max_vertical, abs(position.z - reference.z))
        finally:
            for obj in hidden_props:
                obj.hide_viewport = True
            restore_view_layer_state(view_layer_undo)
            restore_nla_mutes(nla_mute_cache)
            restore_action_assignments(action_assignments)
            context.scene.frame_set(original_frame)

    if marker is not None:
        result["metrics"]["max_horizontal_m"] = round(max_horizontal, 4)
        result["metrics"]["max_vertical_m"] = round(max_vertical, 4)
        for message, is_error in root_motion_findings(max_horizontal, max_vertical, root_motion, strict_mode):
            push(message, is_error=is_error)

    prop_bounds = prop_meter.bounds() if prop_meter is not None else None
    if prop_bounds is not None:
        reach, height = prop_bounds
        result["metrics"]["prop_reach_m"] = round(reach, 3)
        result["metrics"]["prop_height_m"] = round(height, 3)
        for message, is_error in prop_area_findings(reach, height, prop_area, strict_mode):
            push(message, is_error=is_error)

    if not result["errors"] and not result["warnings"]:
        result["info"].append("Validation passed. Emote is ready for export.")
    return result


class OBJECT_OT_validate_emote(bpy.types.Operator):
    bl_idname = "object.validate_emote"
    bl_label = "Validate Emote"
    bl_description = "Validate rig/action settings against Decentraland emote requirements"
    bl_options = {"REGISTER", "UNDO"}

    _last_result = None

    def execute(self, context):
        result = self._last_result or run_emote_validation(context)
        self._last_result = result

        if result["errors"]:
            self.report({"ERROR"}, f"Emote validation failed with {len(result['errors'])} error(s).")
            return {"CANCELLED"}
        if result["warnings"]:
            self.report({"WARNING"}, f"Emote validation has {len(result['warnings'])} warning(s).")
            return {"FINISHED"}

        self.report({"INFO"}, "Emote validation passed.")
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        result = self._last_result or {}
        metrics = result.get("metrics", {})

        box = layout.box()
        box.label(text="Metrics", icon="INFO")
        box.label(text=f"FPS: {metrics.get('fps', '-')}")
        box.label(text=f"Frame Length: {metrics.get('frame_length', '-')}")
        box.label(text=f"Last Key: {metrics.get('duration_s', '-')} s")
        box.label(text=f"Active Action: {metrics.get('active_action', '-')}")
        box.label(text=f"Max Distance From Centre: {metrics.get('max_horizontal_m', '-')} m")
        box.label(text=f"Max Vertical Offset: {metrics.get('max_vertical_m', '-')} m")
        if metrics.get("prop_armature_count"):
            box.label(
                text=f"Prop Rigs: {metrics.get('prop_armature_count')} "
                f"({metrics.get('prop_object_count', 0)} mesh objects)"
            )
        if "prop_reach_m" in metrics:
            box.label(text=f"Prop Reach: {metrics['prop_reach_m']} m from centre, {metrics['prop_height_m']} m high")

        if result.get("errors"):
            box = layout.box()
            box.label(text="Errors", icon="ERROR")
            for message in result["errors"][:8]:
                box.label(text=message)
            if len(result["errors"]) > 8:
                box.label(text=f"... and {len(result['errors']) - 8} more")

        if result.get("warnings"):
            box = layout.box()
            box.label(text="Warnings", icon="WARNING_LARGE")
            for message in result["warnings"][:8]:
                box.label(text=message)
            if len(result["warnings"]) > 8:
                box.label(text=f"... and {len(result['warnings']) - 8} more")

        if result.get("info"):
            box = layout.box()
            box.label(text="Status", icon="CHECKMARK")
            for message in result["info"]:
                box.label(text=message)

    def invoke(self, context, event):
        self._last_result = run_emote_validation(context)
        return context.window_manager.invoke_props_dialog(self, width=560)
