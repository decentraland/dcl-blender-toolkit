"""The bundled wearable templates: what Create from Template lists, and that each one meets the rule book.

The rule-book checks read the exported GLBs the way the validator does for these rules (triangles per node instance,
image sizes from the PNG header, forbidden mesh names); the validator itself stays the full check.
"""

import json
import os
import struct

import pytest

from tests._helpers import SRC_DIR, load_toolkit_module

ROOT_DIR = os.path.dirname(SRC_DIR)
TEMPLATES_DIR = os.path.join(ROOT_DIR, "assets", "Templates")
URN_SHAPES = {"BaseMale", "BaseFemale"}


def load_rules():
    return load_toolkit_module("rules")


def template_dirs():
    return sorted(dirpath for dirpath, _, files in os.walk(TEMPLATES_DIR) if "asset.json" in files)


def read_glb(path):
    with open(path, "rb") as f:
        data = f.read()
    magic, _, _ = struct.unpack_from("<4sII", data, 0)
    assert magic == b"glTF", f"{path} is not a GLB"
    offset, gltf, binary = 12, None, b""
    while offset < len(data):
        length, kind = struct.unpack_from("<I4s", data, offset)
        chunk = data[offset + 8 : offset + 8 + length]
        if kind == b"JSON":
            gltf = json.loads(chunk)
        elif kind == b"BIN\x00":
            binary = chunk
        offset += 8 + length
    return gltf, binary


def triangles(gltf):
    def mesh_triangles(mesh):
        total = 0
        for primitive in mesh["primitives"]:
            if primitive.get("mode", 4) != 4:
                continue
            accessor = primitive.get("indices", primitive["attributes"]["POSITION"])
            total += gltf["accessors"][accessor]["count"] // 3
        return total

    return sum(mesh_triangles(gltf["meshes"][node["mesh"]]) for node in gltf.get("nodes", []) if "mesh" in node)


def image_sizes(gltf, binary):
    for image in gltf.get("images", []):
        view = gltf["bufferViews"][image["bufferView"]]
        start = view.get("byteOffset", 0)
        header = binary[start : start + 24]
        assert header[:8] == b"\x89PNG\r\n\x1a\n", f"image {image.get('name')} is not a PNG"
        width, height = struct.unpack(">II", header[16:24])
        yield image.get("name", "?"), width, height


@pytest.fixture(scope="module")
def templates():
    found = []
    for folder in template_dirs():
        with open(os.path.join(folder, "asset.json"), encoding="utf-8") as f:
            asset = json.load(f)
        glbs = [name for name in os.listdir(folder) if name.lower().endswith(".glb")]
        found.append((os.path.relpath(folder, TEMPLATES_DIR), folder, asset, glbs))
    assert found, "no templates bundled"
    return found


class TestTemplateFolders:
    def test_each_template_has_one_model_its_metadata_names_and_a_thumbnail(self, templates):
        for name, folder, asset, glbs in templates:
            assert len(glbs) == 1, name
            assert {entry["model"] for entry in asset["main"]} == set(glbs), name
            assert os.path.isfile(os.path.join(folder, "thumbnail.png")), name

    def test_each_template_has_a_title_cased_english_name(self, templates):
        for name, _, asset, _ in templates:
            english = asset["i18n"]["en"]
            assert all(word[0].isupper() for word in english.split()), f"{name}: {english}"

    def test_each_template_is_for_a_known_category_and_body_shape(self, templates):
        categories = set(load_rules().manifest()["triangles"]["perCategory"])
        for name, _, asset, _ in templates:
            assert asset["category"] in categories, name
            shapes = {entry["type"].rsplit("/", 1)[-1] for entry in asset["main"]}
            assert shapes and shapes <= URN_SHAPES, name


class TestTemplatesMeetTheRuleBook:
    def test_triangles_stay_within_the_accepted_budget(self, templates):
        rules = load_rules()
        margin = rules.manifest()["triangles"]["warningMarginRatio"]
        for name, folder, asset, glbs in templates:
            gltf, _ = read_glb(os.path.join(folder, glbs[0]))
            limit = rules.triangle_limit(asset["category"], asset.get("hides", []))
            assert triangles(gltf) <= limit * (1 + margin), f"{name}: {triangles(gltf)} triangles, limit {limit}"

    def test_textures_stay_within_the_maximum_size(self, templates):
        max_size = load_rules().manifest()["textures"]["maxSize"]
        for name, folder, _, glbs in templates:
            gltf, binary = read_glb(os.path.join(folder, glbs[0]))
            for image, width, height in image_sizes(gltf, binary):
                assert max(width, height) <= max_size, f"{name}: {image} is {width}x{height}"

    def test_no_mesh_uses_a_name_reserved_for_facial_features(self, templates):
        materials = load_rules().manifest()["materials"]
        for name, folder, _, glbs in templates:
            gltf, _ = read_glb(os.path.join(folder, glbs[0]))
            for mesh in gltf.get("meshes", []):
                lowered = mesh.get("name", "").lower()
                assert not any(token in lowered for token in materials["forbiddenMeshNamePatterns"]), (
                    f"{name}: {mesh.get('name')}"
                )


class TestTemplateList:
    @pytest.fixture
    def operator_module(self, monkeypatch, tmp_path):
        module = load_toolkit_module("ops.import_template_wearable")
        monkeypatch.setattr(module.dcl_rig_metadata, "get_assets_dir", lambda: str(tmp_path))
        return module, tmp_path

    def test_lists_every_bundled_template(self, templates):
        module = load_toolkit_module("ops.import_template_wearable")
        listed = module._scan_template_folders(TEMPLATES_DIR)
        assert sorted(rel for rel, _ in listed) == sorted(name for name, _, _, _ in templates)

    def test_names_each_template_by_its_category_name_and_body_shape(self, operator_module):
        module, assets = operator_module
        folder = assets / "Templates" / "Upper Body" / "Male" / "M_uBody_Jacket"
        folder.mkdir(parents=True)
        (folder / "M_uBody_Jacket.glb").write_bytes(b"")
        asset = {"i18n": {"en": "Sport Jacket"}, "main": [{"type": "BaseMale", "model": "M_uBody_Jacket.glb"}]}
        (folder / "asset.json").write_text(json.dumps(asset))
        items = module._templates_enum_items(None, None)
        assert items == [
            ("Upper Body/Male/M_uBody_Jacket", "Upper Body / Sport Jacket (Male)", "Import M_uBody_Jacket.glb")
        ]

    def test_a_template_for_both_body_shapes_names_none(self, operator_module):
        module, assets = operator_module
        folder = assets / "Templates" / "Feet" / "Crocs"
        folder.mkdir(parents=True)
        (folder / "Crocs.glb").write_bytes(b"")
        asset = {"i18n": {"en": "Crocs"}, "main": [{"type": "BaseMale"}, {"type": "dcl://base-avatars/BaseFemale"}]}
        (folder / "asset.json").write_text(json.dumps(asset))
        assert module._templates_enum_items(None, None)[0][1] == "Feet / Crocs"

    def test_a_template_without_metadata_falls_back_to_its_folder_path(self, operator_module):
        module, assets = operator_module
        folder = assets / "Templates" / "Hat" / "Cap"
        folder.mkdir(parents=True)
        (folder / "Cap.glb").write_bytes(b"")
        assert module._templates_enum_items(None, None)[0][1] == "Hat / Cap"

    def test_folders_without_a_model_are_not_listed(self, operator_module):
        module, assets = operator_module
        (assets / "Templates" / "Hat" / "Empty").mkdir(parents=True)
        assert module._templates_enum_items(None, None) == [("NONE", "(no templates found)", "")]
