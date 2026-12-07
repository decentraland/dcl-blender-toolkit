import math

import bpy

from ..rules import manifest, rules_version, triangle_limit

# Toolkit wearable types mapped to the rule book's category and hidden slots.
WEARABLE_TYPES = {
    "HAT": ("Hat", "hat", ()),
    "HELMET": ("Helmet", "helmet", ()),
    "HELMET_HIDE_HEAD": ("Helmet (Hide Head)", "helmet", ("head",)),
    "UPPER_BODY": ("Upper Body", "upper_body", ()),
    "LOWER_BODY": ("Lower Body", "lower_body", ()),
    "FEET": ("Feet", "feet", ()),
    "HAIR": ("Hair", "hair", ()),
    "MASK": ("Mask", "mask", ()),
    "EYEWEAR": ("Eyewear", "eyewear", ()),
    "EARRING": ("Earring", "earring", ()),
    "TIARA": ("Tiara", "tiara", ()),
    "TOP_HEAD": ("Top Head", "top_head", ()),
    "FACIAL_HAIR": ("Facial Hair", "facial_hair", ()),
    "HAND_ACCESSORY": ("Hand Accessory", "hands_wear", ()),
    "HAND_ACCESSORY_HIDE": ("Hand Accessory (Hide Hand)", "hands_wear", ("hands",)),
    "SKIN": ("Skin", "skin", ()),
}


def _format_count(value):
    return f"{value / 1000:g}K" if value >= 1000 else str(value)


def wearable_limits(wearable_type):
    """Triangle, material and texture limits for a toolkit wearable type, from the vendored rule book."""
    rules = manifest()
    _label, category, hides = WEARABLE_TYPES[wearable_type]
    bucket = "skin" if category == "skin" else "default"
    max_size = rules["textures"]["maxSize"]
    return {
        "triangles": triangle_limit(category, hides),
        "textures": rules["textures"][bucket],
        "materials": rules["materials"][bucket],
        "skin_material": rules["materials"]["avatarSkinMat"],
        "texture_resolution": f"{max_size}x{max_size}px or lower",
        "texture_requirements": "Square textures at 72 pixel/inch resolution",
    }


def is_skin_material(name, token=None):
    """The engine tints any material whose name contains the token ("skin", any case), so none of them count."""
    token = manifest()["materials"]["skinNameToken"] if token is None else token
    # an empty token would match every name and exempt the whole model
    return bool(token) and token.lower() in name.lower()


def _socket(node, *names):
    for name in names:
        socket = node.inputs.get(name)
        if socket is not None:
            return socket
    return None


def _lit(socket):
    """A colour or strength socket that contributes: linked, or a non-zero default."""
    if socket is None:
        return False
    if socket.is_linked:
        return True
    value = socket.default_value
    return any(channel > 0 for channel in list(value)[:3]) if hasattr(value, "__len__") else value > 0


def _exported_nodes(material):
    """Shader nodes feeding the active Material Output, node groups included: what the glTF exporter reads."""
    if not material.use_nodes or not material.node_tree:
        return []
    tree = material.node_tree
    outputs = [node for node in tree.nodes if node.type == "OUTPUT_MATERIAL"]
    output = next((node for node in outputs if getattr(node, "is_active_output", True)), None)
    if output is None:
        return []
    found, seen, stack = [], set(), [output]
    while stack:
        node = stack.pop(0)
        if id(node) in seen:
            continue
        seen.add(id(node))
        found.append(node)
        if node.type == "GROUP" and getattr(node, "node_tree", None):
            stack.extend(inner for inner in node.node_tree.nodes if inner.type == "GROUP_OUTPUT")
        for socket in node.inputs.values():
            stack.extend(link.from_node for link in getattr(socket, "links", ()))
    return found


def is_emissive(material):
    """Approximates the rule book's non-black emissive factor: the exporter takes the first Emission node over
    Principled emission."""
    nodes = _exported_nodes(material)
    emission = next((node for node in nodes if node.type == "EMISSION"), None)
    if emission is not None:
        return _lit(_socket(emission, "Color")) and _lit(_socket(emission, "Strength"))
    for node in nodes:
        if node.type == "BSDF_PRINCIPLED":
            strength = _socket(node, "Emission Strength")
            if _lit(_socket(node, "Emission Color", "Emission")) and (strength is None or _lit(strength)):
                return True
    return False


def is_transparent(material):
    """Approximates the alpha mode the glTF exporter writes: before Blender 4.2 it follows the blend mode alone; from
    4.2 on, where the blend mode mirrors the render method, it follows the Principled BSDF alpha. Hashed counts as blend
    as in the 3.x-4.1 exporter; the earliest 2.8x exporters may have differed."""
    if tuple(getattr(getattr(bpy, "app", None), "version", (4, 2, 0))) < (4, 2, 0):
        return getattr(material, "blend_method", "OPAQUE") in {"BLEND", "CLIP", "HASHED"}
    for node in _exported_nodes(material):
        if node.type == "BSDF_PRINCIPLED":
            alpha = _socket(node, "Alpha")
            if alpha is not None and (alpha.is_linked or alpha.default_value < 1):
                return True
    return False


def material_limit(wearable_type, emission_or_alpha):
    """Skins keep their own limit; any other item gets one more material when it uses emission or transparency."""
    materials = manifest()["materials"]
    if WEARABLE_TYPES[wearable_type][1] == "skin":
        return materials["skin"]
    return materials["default"] + (materials["extraWithEmissionOrAlpha"] if emission_or_alpha else 0)


def usage_icon(current, limit, margin=0):
    """Over the limit plus the warning margin is rejected; within the margin the rule book only warns."""
    if limit == 0:
        return "INFO"
    if current > limit + margin:
        return "ERROR"
    if current > limit or current >= 0.8 * limit:
        return "WARNING_LARGE"
    return "CHECKMARK"


def material_hint(wearable_type, count, limit):
    """Says that emission or transparency would allow this count, when it would."""
    with_extra = material_limit(wearable_type, True)
    if limit < with_extra and count <= with_extra:
        return f". Up to {with_extra} are accepted only when one of them is emissive or transparent"
    return ""


def triangle_margin(limit):
    """Triangles over the budget the rule book accepts with a warning (rounded down)."""
    return math.floor(limit * manifest()["triangles"]["warningMarginRatio"])


def _enum_items():
    items = []
    for identifier, (label, category, _hides) in WEARABLE_TYPES.items():
        limits = wearable_limits(identifier)
        extra = f", {limits['textures']} textures max" if category == "skin" else ""
        items.append(
            (identifier, label, f"{label} wearable ({_format_count(limits['triangles'])} triangles max{extra})")
        )
    return items


class OBJECT_OT_avatar_limitations(bpy.types.Operator):
    bl_idname = "object.avatar_limitations"
    bl_label = "Avatar Limitations Calculator"
    bl_description = "Calculate wearable limitations based on selected wearable type"
    bl_options = {"REGISTER", "UNDO"}

    wearable_type: bpy.props.EnumProperty(
        name="Wearable Type",
        description="Select the type of wearable to calculate limitations for",
        items=_enum_items(),
        default="HAT",
    )

    def calculate_limitations(self, wearable_type):
        return wearable_limits(wearable_type)

    def count_current_usage(self):
        """Count current wearable usage"""

        # Count triangles in selected objects
        triangle_count = 0
        for obj in bpy.context.selected_objects:
            if obj.type == "MESH" and obj.data:
                obj.data.calc_loop_triangles()
                triangle_count += len(obj.data.loop_triangles)

        # Count materials used by selected objects
        materials_used = set()
        emission_or_alpha = False
        for obj in bpy.context.selected_objects:
            if obj.type == "MESH" and obj.data:
                # the exporter drops materials no face uses
                used = {polygon.material_index for polygon in obj.data.polygons}
                for index, slot in enumerate(obj.material_slots):
                    if index in used and slot.material and not is_skin_material(slot.material.name):
                        materials_used.add(slot.material.name)
                        emission_or_alpha = (
                            emission_or_alpha or is_emissive(slot.material) or is_transparent(slot.material)
                        )

        material_count = len(materials_used)

        # Count textures used by materials
        textures_used = set()
        for material in bpy.data.materials:
            if material.name in materials_used:
                if material.use_nodes:
                    for node in material.node_tree.nodes:
                        if node.type == "TEX_IMAGE" and node.image:
                            textures_used.add(node.image.name)

        texture_count = len(textures_used)

        return {
            "triangles": triangle_count,
            "materials": material_count,
            "textures": texture_count,
            "emission_or_alpha": emission_or_alpha,
        }

    def calculate_limits_for_usage(self, wearable_type, usage):
        limits = dict(self.calculate_limitations(wearable_type))
        limits["materials"] = material_limit(wearable_type, usage["emission_or_alpha"])
        return limits

    def execute(self, context):
        if not bpy.context.selected_objects:
            self.report({"WARNING"}, "No objects selected. Please select your wearable objects first.")
            return {"CANCELLED"}

        current_usage = self.count_current_usage()
        limitations = self.calculate_limits_for_usage(self.wearable_type, current_usage)

        # Create a detailed report
        report_lines = [
            "=== AVATAR WEARABLE LIMITATIONS ===",
            f"Wearable Type: {self.wearable_type.replace('_', ' ').title()}",
            f"Selected Objects: {len(bpy.context.selected_objects)}",
            "",
            "LIMITATIONS (Current / Limit):",
            f"• Triangles: {current_usage['triangles']:,} / {limitations['triangles']:,} ({self._get_percentage(current_usage['triangles'], limitations['triangles'])}%)",
            f"• Materials: {current_usage['materials']} / {limitations['materials']} ({self._get_percentage(current_usage['materials'], limitations['materials'])}%)",
            f"• Textures: {current_usage['textures']} / {limitations['textures']} ({self._get_percentage(current_usage['textures'], limitations['textures'])}%)",
            "",
            "TEXTURE REQUIREMENTS:",
            f"• Resolution: {limitations['texture_resolution']}",
            f"• Format: {limitations['texture_requirements']}",
            "",
            "IMPORTANT NOTES:",
            "• Only selected objects are counted",
            f"• {limitations['skin_material']} (any material with '{manifest()['materials']['skinNameToken']}' in its "
            "name) is not counted toward the material limit",
            "• One more material is allowed when the item uses emission or transparency (not for skins)",
            "• All textures must be square and 72 pixel/inch resolution",
            f"• Limits follow the Decentraland rule book v{rules_version()}",
        ]

        # Check for warnings
        warnings = []
        over = current_usage["triangles"] - limitations["triangles"]
        margin = triangle_margin(limitations["triangles"])
        if 0 < over <= margin:
            warnings.append(
                f"⚠️  TRIANGLES: Over the limit by {over:,}, within the {margin:,} accepted with a curation warning"
            )
        elif over > margin:
            warnings.append(f"⚠️  TRIANGLES: Exceeding limit by {over:,} (more than {margin:,} over is rejected)")
        if current_usage["materials"] > limitations["materials"]:
            warnings.append(
                f"⚠️  MATERIALS: Exceeding limit by {current_usage['materials'] - limitations['materials']}"
                f"{material_hint(self.wearable_type, current_usage['materials'], limitations['materials'])}"
            )
        if current_usage["textures"] > limitations["textures"]:
            warnings.append(f"⚠️  TEXTURES: Exceeding limit by {current_usage['textures'] - limitations['textures']}")

        if warnings:
            report_lines.extend(["", "⚠️  WARNINGS:"] + warnings)

        # Show in Blender
        if warnings:
            self.report(
                {"WARNING"}, f"Wearable analysis complete - {len(warnings)} warnings found. Check console for details."
            )
        else:
            self.report({"INFO"}, "Wearable analysis complete - All limits within bounds. Check console for details.")

        return {"FINISHED"}

    def _get_percentage(self, current, limit):
        """Calculate percentage usage"""
        if limit == 0:
            return "N/A"
        percentage = (current / limit) * 100
        return f"{percentage:.1f}"

    def draw(self, context):
        layout = self.layout

        # Wearable type selection
        col = layout.column(align=True)
        col.label(text="Select Wearable Type:")
        col.prop(self, "wearable_type", text="")

        # Show current selection info
        if bpy.context.selected_objects:
            layout.separator()
            layout.label(text=f"Selected Objects: {len(bpy.context.selected_objects)}", icon="INFO")
        else:
            layout.separator()
            box = layout.box()
            box.label(text="⚠️ No objects selected", icon="ERROR")
            box.label(text="Please select your wearable objects first")

        # Calculate and show preview
        if bpy.context.selected_objects:
            current_usage = self.count_current_usage()
            limitations = self.calculate_limits_for_usage(self.wearable_type, current_usage)

            layout.separator()
            layout.label(text="Current Usage vs Limits:", icon="INFO")

            box = layout.box()
            col = box.column(align=True)

            # Show current usage vs limits
            triangles_pct = self._get_percentage(current_usage["triangles"], limitations["triangles"])
            materials_pct = self._get_percentage(current_usage["materials"], limitations["materials"])
            textures_pct = self._get_percentage(current_usage["textures"], limitations["textures"])

            col.label(
                text=f"Triangles: {current_usage['triangles']:,} / {limitations['triangles']:,} ({triangles_pct}%)",
                icon=usage_icon(
                    current_usage["triangles"], limitations["triangles"], triangle_margin(limitations["triangles"])
                ),
            )
            col.label(
                text=f"Materials: {current_usage['materials']} / {limitations['materials']} ({materials_pct}%)",
                icon=usage_icon(current_usage["materials"], limitations["materials"]),
            )
            col.label(
                text=f"Textures: {current_usage['textures']} / {limitations['textures']} ({textures_pct}%)",
                icon=usage_icon(current_usage["textures"], limitations["textures"]),
            )

            layout.separator()
            layout.label(text="Texture Requirements:", icon="IMAGE_DATA")
            box2 = layout.box()
            col2 = box2.column(align=True)
            col2.label(text=f"Resolution: {limitations['texture_resolution']}")
            col2.label(text="Format: Square, 72 pixel/inch")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)
