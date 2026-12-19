"""The validators apply the vendored limits the way the rule book does: same severity, same unit."""

from types import SimpleNamespace

import pytest

from tests._helpers import load_toolkit_module

rules = load_toolkit_module("rules")
validate_emote = load_toolkit_module("ops.validate_emote")
avatar_limitations = load_toolkit_module("ops.avatar_limitations")


def emote_context(fps, start, end, strict=False, fps_base=1.0, sampling_rate=1):
    """A scene with no rig: validation stops right after the fps and duration checks."""
    scene = SimpleNamespace(
        dcl_tools=SimpleNamespace(
            emote_strict_validation=strict,
            emote_start_frame=start,
            emote_end_frame=end,
            emote_sampling_rate=sampling_rate,
        ),
        render=SimpleNamespace(fps=fps, fps_base=fps_base),
        objects=[],
    )
    return SimpleNamespace(scene=scene, active_object=None, selected_objects=[])


class TestEmoteTiming:
    @pytest.mark.parametrize(
        "fps, start, end, expect_fps_warning, expect_duration_error",
        [
            (30, 1, 300, False, False),  # last key at exactly 10 s
            (30, 1, 301, False, True),  # one frame over: the exporter keeps absolute times
            (30, 61, 360, False, True),  # 300 frames long, but the last key sits at 12 s
            (25, 1, 300, False, True),  # within the fps tolerance, but 12 s long
            (24, 1, 240, True, False),  # outside the tolerance: advisory only, 10 s is fine
            (60, 1, 600, True, False),  # far from 30 fps, still 10 s: the Builder accepts it
        ],
    )
    def test_fps_is_advisory_and_duration_is_the_last_key_time(
        self, fps, start, end, expect_fps_warning, expect_duration_error
    ):
        result = validate_emote.run_emote_validation(emote_context(fps, start, end))
        fps_warnings = [m for m in result["warnings"] if "framerate" in m]
        duration_errors = [m for m in result["errors"] if "Last key sits" in m]
        assert bool(fps_warnings) == expect_fps_warning
        assert bool(duration_errors) == expect_duration_error
        assert not [m for m in result["errors"] if "framerate" in m], "fps never blocks"
        assert result["metrics"]["duration_s"] == round(end / fps, 2)

    def test_sampling_rate_lowers_the_frame_rate_the_builder_infers(self):
        # Exported every 2 frames, a 30 fps scene has keys 1/15 s apart, which the rule book reads as ~15 fps.
        result = validate_emote.run_emote_validation(emote_context(30, 1, 300, sampling_rate=2))
        assert result["metrics"]["exported_fps"] == 15
        assert any("sampled every 2 frames" in m for m in result["warnings"])
        assert not [m for m in result["errors"] if "Last key sits" in m], "sampling never changes the last key time"

    def test_fps_base_is_part_of_the_frame_rate_like_the_exporter(self):
        # 30 fps with an NTSC base is 30.03 fps in the exporter's formula, so frame 300 sits just under 10 s.
        result = validate_emote.run_emote_validation(emote_context(30, 1, 300, fps_base=1.001))
        assert result["metrics"]["fps"] == 30.03
        assert result["metrics"]["duration_s"] == round(300 / 30.03, 2)
        assert not [m for m in result["errors"] if "Last key sits" in m]

    def test_limits_come_from_the_manifest(self):
        emote = rules.manifest()["emote"]
        fps = emote["expectedFps"] + emote["fpsTolerance"] + 1
        result = validate_emote.run_emote_validation(emote_context(fps, 1, 2))
        assert any(f"{emote['expectedFps']}fps" in m for m in result["warnings"])
        over = emote["maxDurationSeconds"] * emote["expectedFps"] + 1
        result = validate_emote.run_emote_validation(emote_context(emote["expectedFps"], 1, over))
        assert any(f"max is {emote['maxDurationSeconds']}s" in m for m in result["errors"])


class TestWearableLimits:
    @pytest.mark.parametrize(
        "identifier, triangles",
        [
            ("MASK", 500),
            ("HAND_ACCESSORY", 1000),
            ("HAT", 1500),
            ("HAND_ACCESSORY_HIDE", 1500),
            ("HELMET_HIDE_HEAD", 4000),
        ],
    )
    def test_known_budgets(self, identifier, triangles):
        # Values as of rules 0.8.x: a sync that changes them must update this table on purpose.
        assert avatar_limitations.wearable_limits(identifier)["triangles"] == triangles

    def test_every_type_has_a_category_the_rule_book_knows(self):
        per_category = rules.manifest()["triangles"]["perCategory"]
        for _label, category, _hides in avatar_limitations.WEARABLE_TYPES.values():
            assert category in per_category

    def test_helmet_hiding_the_head_shows_the_capped_budget(self):
        tris = rules.manifest()["triangles"]
        assert avatar_limitations.wearable_limits("HELMET_HIDE_HEAD")["triangles"] == tris["hiddenHeadLimit"]

    def test_hand_accessory_hiding_the_hand_gets_the_hidden_budget(self):
        tris = rules.manifest()["triangles"]
        plain = avatar_limitations.wearable_limits("HAND_ACCESSORY")["triangles"]
        hiding = avatar_limitations.wearable_limits("HAND_ACCESSORY_HIDE")["triangles"]
        assert hiding == plain + tris["hiddenHandsBudget"]

    def test_skin_gets_its_own_material_and_texture_budget(self):
        manifest = rules.manifest()
        skin = avatar_limitations.wearable_limits("SKIN")
        hat = avatar_limitations.wearable_limits("HAT")
        assert (skin["materials"], skin["textures"]) == (manifest["materials"]["skin"], manifest["textures"]["skin"])
        assert (hat["materials"], hat["textures"]) == (
            manifest["materials"]["default"],
            manifest["textures"]["default"],
        )

    def test_unknown_type_is_an_error(self):
        with pytest.raises(KeyError):
            avatar_limitations.wearable_limits("CAPE")


def socket(value, linked=False):
    return SimpleNamespace(default_value=value, is_linked=linked)


def node(node_type, inputs=None, **extra):
    return SimpleNamespace(type=node_type, inputs=inputs or {}, **extra)


def material(*nodes, use_nodes=True, leftover=()):
    """A material stub whose (type, {input: socket}) nodes all feed the active output; `leftover` nodes feed nothing."""
    connected = [node(node_type, inputs) for node_type, inputs in nodes]
    surface = SimpleNamespace(
        default_value=None, is_linked=True, links=[SimpleNamespace(from_node=n) for n in connected]
    )
    output = node("OUTPUT_MATERIAL", {"Surface": surface}, is_active_output=True)
    unused = [node(node_type, inputs) for node_type, inputs in leftover]
    return SimpleNamespace(use_nodes=use_nodes, node_tree=SimpleNamespace(nodes=[output, *connected, *unused]))


class TestRootMotion:
    @pytest.fixture
    def limits(self):
        return rules.manifest()["emote"]["rootMotion"]

    def test_inside_the_area_passes(self, limits):
        assert validate_emote.root_motion_findings(limits["horizontalWarnMeters"], 0, limits, strict_mode=True) == []

    def test_a_little_past_the_radius_warns_even_in_strict_mode(self, limits):
        between = (limits["horizontalWarnMeters"] + limits["horizontalErrorMeters"]) / 2
        [(message, is_error)] = validate_emote.root_motion_findings(between, 0, limits, strict_mode=True)
        assert not is_error and "a curator decides" in message

    def test_past_the_error_limit_fails_in_strict_mode(self, limits):
        far = limits["horizontalErrorMeters"] + 0.1
        [(_message, is_error)] = validate_emote.root_motion_findings(far, 0, limits, strict_mode=True)
        assert is_error
        [(_message, is_error)] = validate_emote.root_motion_findings(far, 0, limits, strict_mode=False)
        assert not is_error

    def test_vertical_keeps_its_warning_and_error_bands(self, limits):
        [(_m, warn)] = validate_emote.root_motion_findings(0, limits["verticalWarnMeters"] + 0.1, limits, True)
        [(_m, error)] = validate_emote.root_motion_findings(0, limits["verticalErrorMeters"] + 0.1, limits, True)
        assert (warn, error) == (False, True)


class TestPropArea:
    @pytest.fixture
    def area(self):
        return rules.manifest()["emote"]["propArea"]

    def findings(self, area, reach=0.0, height=0.0, strict=True):
        return validate_emote.prop_area_findings(reach, height, area, strict_mode=strict)

    def test_inside_the_cube_passes(self, area):
        assert self.findings(area, reach=area["widthMeters"] / 2, height=area["heightMeters"]) == []

    @pytest.mark.parametrize("axis", ["reach", "height"])
    def test_up_to_the_margin_warns_and_beyond_it_fails_in_strict_mode(self, area, axis):
        limit = area["widthMeters"] / 2 if axis == "reach" else area["heightMeters"]
        [(message, is_error)] = self.findings(area, **{axis: limit + area["warningMarginMeters"]})
        assert not is_error and "accepted with a warning, so this is accepted" in message
        [(message, is_error)] = self.findings(area, **{axis: limit + area["warningMarginMeters"] + 0.01})
        assert is_error and "rejected" in message
        [(_message, is_error)] = self.findings(area, strict=False, **{axis: limit + area["warningMarginMeters"] + 0.01})
        assert not is_error

    def test_below_a_millimetre_past_the_limit_passes_like_the_rule_book(self, area):
        assert self.findings(area, reach=area["widthMeters"] / 2 + 0.0004) == []

    def test_both_sides_report_on_their_own(self, area):
        far = area["widthMeters"] + area["heightMeters"]
        assert len(self.findings(area, reach=far, height=far)) == 2


class TestMaterialRules:
    def test_any_material_named_skin_is_left_out(self):
        assert avatar_limitations.is_skin_material("AvatarSkin_MAT")
        assert avatar_limitations.is_skin_material("AvatarSkin_MAT.001")
        assert avatar_limitations.is_skin_material("my_SKIN")
        assert not avatar_limitations.is_skin_material("Jacket")
        assert not avatar_limitations.is_skin_material("Jacket", token="")

    def test_emission_or_transparency_allows_one_more_material(self):
        materials = rules.manifest()["materials"]
        assert avatar_limitations.material_limit("HAT", False) == materials["default"]
        assert (
            avatar_limitations.material_limit("HAT", True)
            == materials["default"] + materials["extraWithEmissionOrAlpha"]
        )
        assert avatar_limitations.material_limit("SKIN", True) == materials["skin"]

    def test_emission_needs_a_lit_colour_and_strength(self):
        glowing = material(
            ("BSDF_PRINCIPLED", {"Emission Color": socket((1, 0.5, 0, 1)), "Emission Strength": socket(1.0)})
        )
        black = material(
            ("BSDF_PRINCIPLED", {"Emission Color": socket((0, 0, 0, 1)), "Emission Strength": socket(1.0)})
        )
        off = material(("BSDF_PRINCIPLED", {"Emission Color": socket((1, 1, 1, 1)), "Emission Strength": socket(0.0)}))
        textured = material(("BSDF_PRINCIPLED", {"Emission Color": socket((0, 0, 0, 1), linked=True)}))
        shader = material(("EMISSION", {"Color": socket((1, 1, 1, 1)), "Strength": socket(2.0)}))
        assert [avatar_limitations.is_emissive(m) for m in (glowing, black, off, textured, shader)] == [
            True,
            False,
            False,
            True,
            True,
        ]
        assert not avatar_limitations.is_emissive(material(use_nodes=False))

    def test_only_nodes_feeding_the_output_count(self):
        glowing = ("BSDF_PRINCIPLED", {"Emission Color": socket((1, 1, 1, 1)), "Emission Strength": socket(1.0)})
        assert not avatar_limitations.is_emissive(material(leftover=[glowing]))
        assert not avatar_limitations.is_transparent(material(leftover=[("BSDF_PRINCIPLED", {"Alpha": socket(0.2)})]))

    def test_an_emission_node_overrides_principled_emission(self):
        glowing = ("BSDF_PRINCIPLED", {"Emission Color": socket((1, 1, 1, 1)), "Emission Strength": socket(1.0)})
        black = ("EMISSION", {"Color": socket((0, 0, 0, 1)), "Strength": socket(1.0)})
        assert not avatar_limitations.is_emissive(material(black, glowing))

    def test_emission_inside_a_node_group_counts(self):
        emission = node("EMISSION", {"Color": socket((1, 1, 1, 1)), "Strength": socket(1.0)})
        out = node("GROUP_OUTPUT", {"Shader": SimpleNamespace(links=[SimpleNamespace(from_node=emission)])})
        group = ("GROUP", {})
        mat = material(group)
        mat.node_tree.nodes[1].node_tree = SimpleNamespace(nodes=[out, emission])
        assert avatar_limitations.is_emissive(mat)

    def test_transparency_reads_the_principled_alpha(self):
        assert avatar_limitations.is_transparent(material(("BSDF_PRINCIPLED", {"Alpha": socket(0.5)})))
        assert avatar_limitations.is_transparent(material(("BSDF_PRINCIPLED", {"Alpha": socket(1.0, linked=True)})))
        assert not avatar_limitations.is_transparent(material(("BSDF_PRINCIPLED", {"Alpha": socket(1.0)})))


class TestTransparencyBeforeBlender42:
    def test_the_blend_mode_decides_before_4_2(self, monkeypatch):
        monkeypatch.setattr(avatar_limitations.bpy, "app", SimpleNamespace(version=(4, 1, 0)), raising=False)
        opaque_alpha = material(("BSDF_PRINCIPLED", {"Alpha": socket(1.0)}))
        opaque_alpha.blend_method = "BLEND"
        assert avatar_limitations.is_transparent(opaque_alpha)
        faded = material(("BSDF_PRINCIPLED", {"Alpha": socket(0.2)}))
        faded.blend_method = "OPAQUE"
        assert not avatar_limitations.is_transparent(faded)

    def test_the_alpha_decides_from_4_2(self, monkeypatch):
        monkeypatch.setattr(avatar_limitations.bpy, "app", SimpleNamespace(version=(4, 2, 0)), raising=False)
        blended = material(("BSDF_PRINCIPLED", {"Alpha": socket(1.0)}))
        blended.blend_method = "BLEND"
        assert not avatar_limitations.is_transparent(blended)


class TestMaterialHint:
    def test_hints_only_when_emission_or_transparency_would_allow_the_count(self):
        materials = rules.manifest()["materials"]
        base = materials["default"]
        with_extra = base + materials["extraWithEmissionOrAlpha"]
        assert "emissive or transparent" in avatar_limitations.material_hint("HAT", with_extra, base)
        assert avatar_limitations.material_hint("HAT", with_extra + 1, base) == ""
        assert avatar_limitations.material_hint("HAT", with_extra + 1, with_extra) == ""
        assert avatar_limitations.material_hint("SKIN", materials["skin"] + 1, materials["skin"]) == ""


class TestHipsMarker:
    def pick(self, names, deform=()):
        class Bones(list):
            def get(self, name):
                return next((b for b in self if b.name == name), None)

        pose = Bones(SimpleNamespace(name=name) for name in names)
        hips = rules.manifest()["emote"]["rootMotion"]["hipsPattern"]
        marker = validate_emote.hips_marker(pose, hips, [b for b in pose if b.name in deform])
        return marker.name if marker else None

    def test_prefers_avatar_hips(self):
        assert self.pick(["CTRL_Avatar_UpperBody", "mixamorig:Hips", "Avatar_Hips"]) == "Avatar_Hips"

    def test_matches_the_hips_pattern_on_exported_deform_bones_only(self):
        assert self.pick(["CTRL_Hips_Pivot", "mixamorig:Hips"], deform=["mixamorig:Hips"]) == "mixamorig:Hips"
        assert self.pick(["IK_Hips_target", "Spine"], deform=["Spine"]) is None

    def test_falls_back_to_the_upper_body_control_then_none(self):
        assert self.pick(["CTRL_Avatar_UpperBody", "Spine"]) == "CTRL_Avatar_UpperBody"
        assert self.pick(["Spine", "Head"]) is None


class TestUsageIcon:
    def test_the_warning_band_is_not_an_error(self):
        assert avatar_limitations.usage_icon(1500, 1500, 150) == "WARNING_LARGE"
        assert avatar_limitations.usage_icon(1650, 1500, 150) == "WARNING_LARGE"
        assert avatar_limitations.usage_icon(1651, 1500, 150) == "ERROR"
        assert avatar_limitations.usage_icon(3, 2) == "ERROR"
        assert avatar_limitations.usage_icon(1, 2) == "CHECKMARK"
        assert avatar_limitations.usage_icon(1, 0) == "INFO"


class TestTriangleMargin:
    def test_margin_is_the_ratio_of_the_budget_rounded_down(self):
        ratio = rules.manifest()["triangles"]["warningMarginRatio"]
        assert avatar_limitations.triangle_margin(1500) == int(1500 * ratio)
        assert avatar_limitations.triangle_margin(505) == int(505 * ratio)
