"""
Integration test for the emote prop-area check — runs inside Blender.

Usage:
    blender --background --python tests/test_emote_prop_area_blender.py

A ball skinned to a prop bone flies away from the avatar; Validate Emote must place it in the rule book's bands
(inside, warning margin, rejected) and leave out a ball parked outside at scale 0 until it appears.
"""

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

import build  # noqa: E402

zip_path = build.build_zip(build.read_bl_info_version())

import bpy  # noqa: E402

bpy.ops.wm.read_factory_settings(use_empty=True)
for module in ("bl_ext.blender_org.decentraland_tools", "bl_ext.user_default.decentraland_tools"):
    try:
        bpy.ops.preferences.addon_disable(module=module)
    except Exception:
        pass
bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
bpy.ops.preferences.addon_enable(module="decentraland_tools")

from decentraland_tools.ops.validate_emote import run_emote_validation  # noqa: E402
from decentraland_tools.rules import manifest  # noqa: E402

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        print(f"  FAIL: {name}" + (f" — {detail}" if detail else ""))


def make_armature(name, bones):
    data = bpy.data.armatures.new(name)
    obj = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT")
    for bone_name, height in bones:
        bone = data.edit_bones.new(bone_name)
        bone.head = (0.0, 0.0, height)
        bone.tail = (0.0, 0.1, height)
    bpy.ops.object.mode_set(mode="OBJECT")
    return obj


def key_pose(rig, bone_name, frame, location=(0, 0, 0), scale=1.0):
    pose_bone = rig.pose.bones[bone_name]
    pose_bone.location = location
    pose_bone.scale = (scale, scale, scale)
    pose_bone.keyframe_insert(data_path="location", frame=frame)
    pose_bone.keyframe_insert(data_path="rotation_quaternion", frame=frame)
    pose_bone.keyframe_insert(data_path="scale", frame=frame)


def new_action(rig, name):
    action = bpy.data.actions.new(name)
    if not rig.animation_data:
        rig.animation_data_create()
    rig.animation_data.action = action
    return action


scene = bpy.context.scene
scene.render.fps = 30
scene.dcl_tools.emote_start_frame = 1
scene.dcl_tools.emote_end_frame = 30

avatar = make_armature("Armature", [("Avatar_Hips", 1.0)])
new_action(avatar, "Throw_Avatar")
key_pose(avatar, "Avatar_Hips", 1)
key_pose(avatar, "Avatar_Hips", 30)

prop = make_armature("Armature_Prop", [("Prop_Root", 0.0), ("Prop_Ball", 1.0)])
ball_data = bpy.data.meshes.new("Ball")
half = 0.1
corners = [(x, y, 1.0 + z) for x in (-half, half) for y in (-half, half) for z in (-half, half)]
ball_data.from_pydata(corners, [], [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)])
ball = bpy.data.objects.new("Ball", ball_data)
scene.collection.objects.link(ball)
ball.parent = prop
group = ball.vertex_groups.new(name="Prop_Ball")
group.add(range(len(corners)), 1.0, "REPLACE")
modifier = ball.modifiers.new("Armature", "ARMATURE")
modifier.object = prop

bpy.context.view_layer.objects.active = avatar
area = manifest()["emote"]["propArea"]
side = area["widthMeters"] / 2


def validate(keys, strict=False, rig_scale=(), root_x=0.0):
    """keys: (frame, x, scale) for Prop_Ball; the ball's far face sits `half` past x. rig_scale: (frame, scale)."""
    if prop.animation_data and prop.animation_data.action:
        bpy.data.actions.remove(prop.animation_data.action)
    new_action(prop, "Throw_Prop")
    key_pose(prop, "Prop_Root", 1, location=(root_x, 0, 0))
    key_pose(prop, "Prop_Root", 30, location=(root_x, 0, 0))
    for frame, x, scale in keys:
        key_pose(prop, "Prop_Ball", frame, location=(x, 0, 0), scale=scale)
    for frame, scale in rig_scale:
        prop.scale = (scale, scale, scale)
        prop.keyframe_insert(data_path="scale", frame=frame)
    scene.dcl_tools.emote_strict_validation = strict
    return run_emote_validation(bpy.context)


def prop_findings(result, key):
    return [m for m in result[key] if "A prop gets" in m]


print("\nInside the area...")
result = validate([(1, 0, 1), (30, side - half - 0.1, 1)])
check("reach is measured on the ball's far face", abs(result["metrics"].get("prop_reach_m", 0) - (side - 0.1)) < 1e-3)
check("height is the ball's top", abs(result["metrics"].get("prop_height_m", 0) - (1.0 + half)) < 1e-3)
check("no prop-area finding", not prop_findings(result, "warnings") + prop_findings(result, "errors"), str(result))

print("\nWithin the warning margin...")
result = validate([(1, 0, 1), (30, side - half + area["warningMarginMeters"] / 2, 1)], strict=True)
check("warns even in strict mode", len(prop_findings(result, "warnings")) == 1 and not prop_findings(result, "errors"))

print("\nPast the margin...")
far = [(1, 0, 1), (30, side + area["warningMarginMeters"] + 0.5, 1)]
check("rejected is an error in strict mode", len(prop_findings(validate(far, strict=True), "errors")) == 1)
check("rejected is a warning otherwise", len(prop_findings(validate(far), "warnings")) == 1)

print("\nParked at scale 0 outside, appears inside...")
result = validate([(1, side * 3, 0), (2, 0, 1), (30, 0, 1)], strict=True)
check("the hidden frame is not measured", not prop_findings(result, "errors") + prop_findings(result, "warnings"))
check("the visible frames are", abs(result["metrics"].get("prop_reach_m", 0) - half) < 1e-3, str(result["metrics"]))

print("\nThe paired action is played even when it is parked...")
throw = prop.animation_data.action
validate(far)
parked = prop.animation_data.action
prop.animation_data.action = None
result = run_emote_validation(bpy.context)
check("the parked prop action is measured", len(prop_findings(result, "warnings")) == 1, str(result["warnings"]))
check("the rig's action is restored", prop.animation_data.action is None)
prop.animation_data.action = parked
del throw

inside = [(1, 0, 1), (30, 0, 1)]

print("\nOnly what the GLB carries is measured...")
displace = ball.modifiers.new("Displace", "DISPLACE")
displace.strength = side * 3
result = validate(inside, strict=True)
check("a modifier the export does not apply is ignored", not prop_findings(result, "errors"), str(result["errors"]))
ball.modifiers.remove(displace)

ball.shape_key_add(name="Basis")
far_key = ball.shape_key_add(name="Far")
for point in far_key.data:
    point.co.x += side * 3
far_key.value = 1.0
result = validate(inside, strict=True)
check("shape keys are not applied, like the rule book", not prop_findings(result, "errors"), str(result["errors"]))
ball.shape_key_clear()

modifier.show_viewport = False
result = validate(far)
check("a skin hidden in the viewport is still followed", len(prop_findings(result, "warnings")) == 1)
modifier.show_viewport = True

ball.vertex_groups.clear()
result = validate(inside, strict=True, root_x=side * 3)
check("a mesh with no weights is not skinned, like the export", not prop_findings(result, "errors"), str(result))
group = ball.vertex_groups.new(name="Prop_Ball")
group.add(range(len(corners)), 1.0, "REPLACE")

print("\nThe prop rig is scaled to 0 on a frame...")
try:
    result = validate(inside, rig_scale=[(1, 0.0), (2, 1.0)])
    check("a singular rig does not raise", abs(result["metrics"].get("prop_reach_m", 0) - half) < 1e-3)
except ValueError as error:
    check("a singular rig does not raise", False, str(error))
validate(inside)
prop.scale = (1, 1, 1)

print("\nThe prop sits in a collection excluded from the view layer...")
props = bpy.data.collections.new("Props")
scene.collection.children.link(props)
for obj in (prop, ball):
    scene.collection.objects.unlink(obj)
    props.objects.link(obj)
bpy.context.view_layer.layer_collection.children["Props"].exclude = True
result = validate(far)
check("an excluded prop is still measured", len(prop_findings(result, "warnings")) == 1, str(result["warnings"]))
check("the exclusion is restored", bpy.context.view_layer.layer_collection.children["Props"].exclude)

print("\nThe prop is disabled in viewports...")
bpy.context.view_layer.layer_collection.children["Props"].exclude = False
ball.hide_viewport = True
result = validate(far)
check("a disabled prop is still measured", len(prop_findings(result, "warnings")) == 1, str(result["warnings"]))
check("it stays disabled", ball.hide_viewport)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
