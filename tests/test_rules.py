"""The vendored rule book: its provenance, its loader and the validators that must read from it."""

import hashlib
import importlib.util
import json
import os
import re
import sys

import pytest

from tests._helpers import SRC_DIR, read_source

ROOT_DIR = os.path.dirname(SRC_DIR)
RULES_DIR = os.path.join(SRC_DIR, "rules")

sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))
import sync_rules  # noqa: E402


def load_rules():
    spec = importlib.util.spec_from_file_location("rules", os.path.join(RULES_DIR, "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rules():
    return load_rules()


class TestProvenance:
    def test_lock_matches_the_vendored_manifest(self):
        with open(os.path.join(RULES_DIR, "manifest.lock"), encoding="utf-8") as f:
            lock = json.load(f)
        with open(os.path.join(RULES_DIR, "manifest.json"), "rb") as f:
            raw = f.read()
        assert lock["repository"] == sync_rules.REPOSITORY and lock["path"] == sync_rules.MANIFEST_IN_REPO
        assert sync_rules.COMMIT.fullmatch(lock["commit"])
        assert lock["rulesVersion"] == json.loads(raw)["version"]
        assert lock["sha256"] == hashlib.sha256(raw).hexdigest(), (
            "manifest.json was edited by hand; run make sync-rules"
        )

    def test_manifest_has_the_blocks_the_validators_read(self, rules):
        manifest = rules.manifest()
        assert {
            "default",
            "perCategory",
            "hiddenHandsBudget",
            "headSlots",
            "hiddenHeadLimit",
            "warningMarginRatio",
        } <= set(manifest["triangles"])
        assert {"default", "skin", "maxSize"} <= set(manifest["textures"])
        assert {"default", "skin", "avatarSkinMat", "skinNameToken", "extraWithEmissionOrAlpha"} <= set(
            manifest["materials"]
        )
        assert {"expectedFps", "fpsTolerance", "maxDurationSeconds", "rootMotion"} <= set(manifest["emote"])
        assert {"horizontalWarnMeters", "horizontalErrorMeters", "verticalWarnMeters", "verticalErrorMeters"} <= set(
            manifest["emote"]["rootMotion"]
        )
        assert {"emoteBytes", "emoteModelHeadroomBytes"} <= set(manifest["fileSize"])
        assert re.fullmatch(r"\d+\.\d+\.\d+", rules.rules_version())


class TestTriangleLimit:
    def test_plain_category(self, rules):
        tris = rules.manifest()["triangles"]
        assert rules.triangle_limit("hat") == tris["perCategory"]["hat"]
        assert rules.triangle_limit("unknown") == tris["default"]

    def test_hiding_the_hands_adds_their_budget(self, rules):
        tris = rules.manifest()["triangles"]
        assert (
            rules.triangle_limit("hands_wear", ("hands",))
            == tris["perCategory"]["hands_wear"] + tris["hiddenHandsBudget"]
        )

    def test_a_skin_keeps_its_own_budget_whatever_it_hides(self, rules):
        skin = rules.manifest()["triangles"]["perCategory"]["skin"]
        assert rules.triangle_limit("skin", ("mask", "eyewear", "hat", "helmet")) == skin
        assert rules.triangle_limit("skin", ("head", "hands")) == skin

    def test_hiding_the_head_caps_at_the_helmet_limit(self, rules):
        tris = rules.manifest()["triangles"]
        assert rules.triangle_limit("hat", ("head",)) == tris["hiddenHeadLimit"]
        assert rules.triangle_limit("helmet") <= tris["hiddenHeadLimit"]


class TestValidatorsReadTheManifest:
    """A limit typed into a validator drifts from the Builder; every number must come from src/rules."""

    CONSUMERS = ["validate_emote.py", "avatar_limitations.py", "validate_textures.py", "export_emote_glb.py"]
    # Unit conversions (1000, 1024 * 1024) are allowed; the limits themselves are not.
    KNOWN_LIMITS = re.compile(r"(?<![\w.])(500|1500|3000|4000|5000|300|25|35)(?![\w.])")

    @pytest.mark.parametrize("filename", CONSUMERS)
    def test_imports_the_rules(self, filename):
        source = read_source(os.path.join(SRC_DIR, "ops", filename))
        assert "from ..rules import" in source

    @pytest.mark.parametrize("filename", CONSUMERS)
    def test_no_rule_book_literals(self, filename):
        source = read_source(os.path.join(SRC_DIR, "ops", filename))
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        hits = [m.group(0) for m in self.KNOWN_LIMITS.finditer(code)]
        assert not hits, f"{filename} hard-codes {hits}; read them from the manifest instead"

    def test_export_size_limit_comes_from_the_manifest(self):
        source = read_source(os.path.join(SRC_DIR, "ops", "export_emote_glb.py"))
        assert 'manifest()["fileSize"]' in source and 'sizes["emoteBytes"] - sizes["emoteModelHeadroomBytes"]' in source
        assert "file_size > 1024 * 1024" not in source

    def test_fps_is_compared_with_the_tolerance(self):
        source = read_source(os.path.join(SRC_DIR, "ops", "validate_emote.py"))
        assert "fps_tolerance" in source and "fps != 30" not in source

    def test_frame_range_properties_are_not_clamped_to_a_limit(self):
        source = read_source(os.path.join(SRC_DIR, "__init__.py"))
        for prop in ("emote_start_frame", "emote_end_frame"):
            block = source[source.index(prop) : source.index(")", source.index(prop))]
            assert "max=" not in block, f"{prop} is clamped; the duration check decides the frame budget"


class TestSyncScript:
    COMMIT = "a" * 40

    def test_writes_the_manifest_verbatim_and_its_lock(self, tmp_path):
        raw = b'{ "version": "1.2.3", "x": [1, 2] }\n'
        lock = sync_rules.write_vendored(raw, self.COMMIT, rules_dir=str(tmp_path))
        assert (tmp_path / "manifest.json").read_bytes() == raw
        assert lock["rulesVersion"] == "1.2.3"
        assert lock["commit"] == self.COMMIT
        assert lock["sha256"] == hashlib.sha256(raw).hexdigest()
        assert lock["source"].endswith(f"/{self.COMMIT}/{sync_rules.MANIFEST_IN_REPO}")
        assert json.loads((tmp_path / "manifest.lock").read_text()) == lock

    def test_rejects_a_manifest_without_a_version_before_writing(self, tmp_path):
        with pytest.raises(RuntimeError, match="string version"):
            sync_rules.write_vendored(b'{"x": 1}', self.COMMIT, rules_dir=str(tmp_path))
        assert not (tmp_path / "manifest.json").exists() and not (tmp_path / "manifest.lock").exists()

    def test_a_commit_is_pinned_as_given(self, monkeypatch):
        monkeypatch.setattr(sync_rules, "fetch", lambda url, accept=None: pytest.fail("no lookup for a commit"))
        assert sync_rules.resolve_commit(self.COMMIT) == self.COMMIT

    def test_a_tag_is_resolved_to_its_commit(self, monkeypatch):
        monkeypatch.setattr(sync_rules, "fetch", lambda url, accept=None: (self.COMMIT + "\n").encode())
        assert sync_rules.resolve_commit("v1.0.0") == self.COMMIT

    def test_rejects_a_ref_that_does_not_resolve_to_a_commit(self, monkeypatch):
        monkeypatch.setattr(sync_rules, "fetch", lambda url, accept=None: b"<html>")
        with pytest.raises(RuntimeError, match="did not resolve"):
            sync_rules.resolve_commit("main")

    def _published(self, monkeypatch, manifest):
        monkeypatch.setattr(sync_rules, "read_lock", lambda: {"commit": self.COMMIT, "rulesVersion": "0.1.0"})
        monkeypatch.setattr(sync_rules, "fetch", lambda url, accept=None: json.dumps(manifest).encode())

    def test_check_warns_when_the_numbers_changed_but_never_fails(self, monkeypatch, capsys):
        with open(os.path.join(RULES_DIR, "manifest.json"), encoding="utf-8") as f:
            changed = json.load(f)
        changed["textures"] = dict(changed["textures"], maxSize=changed["textures"]["maxSize"] + 1)
        changed["version"] = "9.9.9"
        self._published(monkeypatch, changed)
        assert sync_rules.check() == 0
        out = capsys.readouterr().out
        assert "::warning::" in out and "textures, version" in out and "make sync-rules" in out

    def test_check_is_quiet_when_the_numbers_match(self, monkeypatch, capsys):
        with open(os.path.join(RULES_DIR, "manifest.json"), encoding="utf-8") as f:
            self._published(monkeypatch, json.load(f))
        assert sync_rules.check() == 0
        assert "::warning::" not in capsys.readouterr().out

    def test_check_tolerates_being_offline(self, monkeypatch, capsys):
        def offline(url, accept=None):
            raise OSError("no network")

        monkeypatch.setattr(sync_rules, "fetch", offline)
        assert sync_rules.check() == 0
        assert "WARNING" in capsys.readouterr().out

    def test_check_surfaces_http_errors_as_warnings(self, monkeypatch, capsys):
        from urllib.error import HTTPError

        def missing(url, accept=None):
            raise HTTPError(url, 404, "Not Found", {}, None)

        monkeypatch.setattr(sync_rules, "fetch", missing)
        assert sync_rules.check() == 0
        assert "::warning::" in capsys.readouterr().out


class TestVerify:
    def _vendored(self, monkeypatch, tmp_path, raw, lock_sha=None, upstream=None):
        commit = "b" * 40
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_bytes(raw)
        lock = {
            "repository": sync_rules.REPOSITORY,
            "path": sync_rules.MANIFEST_IN_REPO,
            "commit": commit,
            "rulesVersion": json.loads(raw)["version"],
            "sha256": lock_sha or hashlib.sha256(raw).hexdigest(),
        }
        monkeypatch.setattr(sync_rules, "MANIFEST_PATH", str(manifest_path))
        monkeypatch.setattr(sync_rules, "read_lock", lambda: lock)
        monkeypatch.setattr(sync_rules, "fetch", lambda url, accept=None: raw if upstream is None else upstream)

    def test_passes_when_copy_lock_and_upstream_agree(self, monkeypatch, tmp_path):
        self._vendored(monkeypatch, tmp_path, b'{"version": "1.0.0"}')
        sync_rules.verify()

    def test_fails_closed_when_upstream_differs(self, monkeypatch, tmp_path):
        self._vendored(monkeypatch, tmp_path, b'{"version": "1.0.0"}', upstream=b'{"version": "1.0.1"}')
        with pytest.raises(RuntimeError, match="does not match the lock"):
            sync_rules.verify()

    def test_fails_closed_when_the_copy_was_edited(self, monkeypatch, tmp_path):
        self._vendored(monkeypatch, tmp_path, b'{"version": "1.0.0"}', lock_sha="0" * 64)
        with pytest.raises(RuntimeError, match="edited by hand"):
            sync_rules.verify()

    def test_main_exits_non_zero_on_a_mismatch(self, monkeypatch, tmp_path):
        self._vendored(monkeypatch, tmp_path, b'{"version": "1.0.0"}', upstream=b"{}")
        monkeypatch.setattr(sys, "argv", ["sync_rules.py", "--verify"])
        with pytest.raises(SystemExit) as exit_info:
            sync_rules.main()
        assert exit_info.value.code == 1
